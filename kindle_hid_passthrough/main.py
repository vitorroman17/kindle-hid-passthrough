#!/usr/bin/env python3
"""
Kindle HID Passthrough

Userspace Bluetooth HID host with UHID passthrough.
Supports both BLE and Classic Bluetooth HID devices.
Forwards all HID reports to Linux via UHID.

Usage:
    main.py                    # Run normally (connect to configured device)
    main.py --pair             # Interactive pairing mode (scans BLE + Classic)
    main.py --daemon           # Run as daemon with auto-reconnect + API server
    main.py --address XX:XX:XX:XX:XX:XX  # Connect to specific address
"""

import argparse
import asyncio
import os
import sys
import threading
import time

_PROCESS_START_T = time.monotonic()

# Add current directory to path for imports
sys.path.insert(0, '/mnt/us/kindle_hid_passthrough')

from config import Protocol, config, get_version
from daemon import main as daemon_main
from bt_setup import prepare_bt
from host import HIDHost
from logging_utils import log
from scanner import Scanner


async def pair_mode(protocol_filter: Protocol = None, sequential: bool = False):
    """Interactive pairing mode - scan and pair with HID device.

    Args:
        protocol_filter: If set, only show devices of this protocol
        sequential: If True, scan BLE then Classic sequentially
    """
    mode = "sequentially" if sequential else "concurrently"
    if protocol_filter:
        log.info(f"Pairing mode (scanning {protocol_filter.value} {mode})")
    else:
        log.info(f"Pairing mode (scanning BLE + Classic {mode})")

    scanner = Scanner()

    try:
        prepare_bt()
        await scanner.start()

        # Only a tty can send that Enter. A pipe or redirect (ssh without -t,
        # nohup, upstart) is readable at EOF, so the reader fires immediately
        # and every scan returns in ~0s with 0 devices (issue #179).
        try:
            interactive = sys.stdin.isatty()
        except (AttributeError, ValueError):
            interactive = False

        selected = None
        while selected is None:
            log.info("Put your device in pairing mode...")
            if interactive:
                print("Press Enter to stop scanning early.")
            devices = []
            while not devices:
                stop_event = asyncio.Event()
                loop = asyncio.get_event_loop()
                stdin_watched = False
                if interactive:
                    try:
                        loop.add_reader(sys.stdin.fileno(), stop_event.set)
                        stdin_watched = True
                    except (OSError, ValueError):
                        pass  # stdin not pollable (headless/service): just scan
                try:
                    all_devices = await scanner.scan(
                        duration=10.0, concurrent=not sequential,
                        stop_event=stop_event
                    )
                finally:
                    if stdin_watched:
                        loop.remove_reader(sys.stdin.fileno())
                        if stop_event.is_set():
                            sys.stdin.readline()  # consume the Enter
                if protocol_filter:
                    devices = [d for d in all_devices if d.protocol == protocol_filter]
                else:
                    devices = all_devices
                if not devices:
                    log.warning("No HID devices found. Scanning again...")
                    await asyncio.sleep(2)

            print("\nFound devices:")
            for i, dev in enumerate(devices):
                proto_tag = "[BLE]" if dev.protocol == Protocol.BLE else "[Classic]"
                print(f"  {i+1}. {proto_tag} {dev.name} ({dev.address})")

            while True:
                try:
                    choice = input("\nSelect device (number, or 'r' to rescan): ").strip()
                    if choice.lower() == 'r':
                        print("Restarting search...")
                        break
                    idx = int(choice) - 1
                    if 0 <= idx < len(devices):
                        selected = devices[idx]
                        break
                    print("Invalid selection")
                except ValueError:
                    print("Enter a number or 'r' to rescan")
                except (EOFError, KeyboardInterrupt):
                    print("\nCancelled")
                    return

        log.info(f"Selected: {selected.name} ({selected.address}) [{selected.protocol.value}]")

    finally:
        await scanner.cleanup()

    host = HIDHost()

    try:
        success = await host.pair_device(selected.address, selected.protocol, selected.name)

        if success:
            log.success(f"Paired with {selected.name}")
            config.add_device(selected.address, selected.protocol, selected.name)

            # Continue into run mode if host supports it
            if hasattr(host, 'continue_after_pairing'):
                log.info("Continuing with paired device...")
                await host.continue_after_pairing()
            else:
                log.success("Saved to devices.conf. Run without --pair to connect.")
        else:
            log.error("Pairing failed")

    finally:
        await host.cleanup()


async def run_mode():
    """Normal run mode - connect and forward reports."""
    host = HIDHost()

    try:
        await host.run()
    except KeyboardInterrupt:
        log.warning("\nInterrupted")
    except Exception as e:
        log.error(f"Error: {e}")
        raise
    finally:
        await host.cleanup()


def _close_inherited_sockets():
    """Close socket fds inherited from the spawning process, e.g. KOReader's
    HTTP Inspector listener when spawned from the koplugin (#86)."""
    for entry in os.listdir('/proc/self/fd'):
        fd = int(entry)
        if fd <= 2:
            continue
        try:
            if os.readlink(f'/proc/self/fd/{entry}').startswith('socket:'):
                os.close(fd)
        except OSError:
            pass


def _clear_boot_attempts():
    try:
        os.unlink(os.path.join(config.base_path, 'boot_attempts'))
    except OSError:
        pass


def main():
    _close_inherited_sockets()

    parser = argparse.ArgumentParser(
        description='Kindle HID Passthrough - Userspace Bluetooth HID host'
    )
    parser.add_argument('--pair', action='store_true',
                        help='Interactive pairing mode (scans BLE + Classic)')
    parser.add_argument('--daemon', action='store_true',
                        help='Run as daemon with auto-reconnect + API server')
    parser.add_argument('--address', type=str,
                        help='Device address (overrides devices.conf)')
    parser.add_argument('--protocol', type=str,
                        choices=['ble', 'classic', 'classic_audio'],
                        help='Filter by protocol (pairing) or override (run)')
    parser.add_argument('--sequential', action='store_true',
                        help='Scan BLE and Classic sequentially')
    parser.add_argument('--diagnostics', action='store_true',
                        help='Print a read-only diagnostics dump for bug reports')
    parser.add_argument('--sync-once', action='store_true',
                        help='Run one BLE L2CAP CoC sync window and exit')
    parser.add_argument('--sync-mode', type=str, choices=['secure', 'insecure'],
                        default='insecure',
                        help='L2CAP mode: secure (bonded) or insecure (HMAC)')
    parser.add_argument('--sync-timeout', type=float, default=20.0,
                        help='Advertising window timeout in seconds')
    parser.add_argument('--sync-key', type=str,
                        default='/mnt/us/koreader/plugins/achar.koplugin/chave.hex',
                        help='Path to shared HMAC key (chave.hex)')
    parser.add_argument('--sync-keys-file', type=str,
                        default='/mnt/us/koreader/settings/caixa-postal/ble_sync_keys.json',
                        help='Path to dedicated BLE sync JsonKeyStore')
    parser.add_argument('--sync-counter-file', type=str,
                        default='/mnt/us/koreader/settings/caixa-postal/ble_sync_counter',
                        help='Path to persistent monotonic BLE sync counter')
    parser.add_argument('--sync-test-kb', type=int, default=100,
                        help='Payload size in KB for Phase 1 bidirectional test')
    parser.add_argument('--sync-stats-json', type=str, default=None,
                        help='Optional path to write JSON metrics')
    parser.add_argument('--sync-tx-chunk', type=int, default=4096,
                        help='TX write chunk size in bytes for sync session')
    parser.add_argument('--sync-tx-mps-cap', type=int, default=0,
                        help='Optional cap on outbound L2CAP peer_mps (0 = no cap)')
    parser.add_argument('--sync-tx-drain-each', action='store_true',
                        help='Drain L2CAP and ACL queues after each TX chunk')
    parser.add_argument('--sync-tx-max-inflight', type=int, default=0,
                        help='Optional cap on ACL max_in_flight during sync TX (0 = no cap)')
    parser.add_argument('--sync-optimize-link', action='store_true',
                        help='Opt-in DLE 251/2120us, LE 2M PHY, short interval and MPS alignment')
    parser.add_argument('--sync-conn-interval-max', type=float, default=7.5,
                        help='Max LE connection interval (ms) requested when --sync-optimize-link is enabled')
    parser.add_argument('--sync-mailbox', action='store_true',
                        help='Exchange mailbox JSON files in saida/entrada instead of random test payload')
    parser.add_argument('--sync-mailbox-dir', type=str,
                        default='/mnt/us/koreader/settings/caixa-postal',
                        help='Base mailbox directory containing saida/ and entrada/')
    parser.add_argument('--sync-arm', type=str, default=None, metavar='FIFO',
                        help='Open the radio and wait for a write on this FIFO before the window')
    parser.add_argument('--sync-arm-timeout', type=float, default=60.0,
                        help='Leave after this many seconds armed without a trigger')
    parser.add_argument('--bridge', action='store_true',
                        help='Serve an HTTP proxy on 127.0.0.1 through the phone, over BLE')
    parser.add_argument('--bridge-idle', type=float, default=30.0,
                        help='Leave after this many seconds without a connection')
    parser.add_argument('--bridge-state', type=str, default=None, metavar='FILE',
                        help='File that holds our pid while the phone is linked')
    parser.add_argument('--sync-debug-log', type=str, default=None,
                        help='Optional path to write bumble.host DEBUG log during sync-once')

    args = parser.parse_args()

    if args.daemon:
        timer = threading.Timer(120, _clear_boot_attempts)
        timer.daemon = True
        timer.start()

    if args.diagnostics:
        from diagnostics import run_diagnostics
        run_diagnostics()
        return

    log.info(f"Kindle HID Passthrough v{get_version()}")
    log.info(f"Config base path: {config.base_path}")

    if not config.transport:
        log.error("No HCI transport available - unsupported Kindle model or "
                  "missing BT device node (see errors above)")
        sys.exit(1)

    protocol_override = None
    if args.protocol:
        try:
            protocol_override = Protocol(args.protocol)
        except ValueError:
            protocol_override = Protocol.CLASSIC if args.protocol == 'classic' else Protocol.BLE

    if args.pair:
        asyncio.run(pair_mode(protocol_override, sequential=args.sequential))
        return

    if args.bridge:
        from bridge import run_bridge
        sys.exit(asyncio.run(run_bridge(
            args.sync_key,
            os.path.join(os.path.dirname(args.sync_counter_file), 'ble_bridge_counter'),
            idle=args.bridge_idle,
            state_file=args.bridge_state)))

    if args.sync_once:
        from sync_ble import run_sync_once
        rc = asyncio.run(run_sync_once(
            mode=args.sync_mode,
            timeout=args.sync_timeout,
            key_path=args.sync_key,
            keys_file=args.sync_keys_file,
            counter_file=args.sync_counter_file,
            test_kb=args.sync_test_kb,
            stats_json_path=args.sync_stats_json,
            process_start_t=_PROCESS_START_T,
            tx_chunk=args.sync_tx_chunk,
            tx_mps_cap=args.sync_tx_mps_cap,
            tx_drain_each=args.sync_tx_drain_each,
            tx_max_inflight=args.sync_tx_max_inflight,
            optimize_link=args.sync_optimize_link,
            debug_log_path=args.sync_debug_log,
            conn_interval_max=args.sync_conn_interval_max,
            mailbox=args.sync_mailbox,
            mailbox_dir=args.sync_mailbox_dir,
            arm_path=args.sync_arm,
            arm_timeout=args.sync_arm_timeout,
        ))
        sys.exit(rc)

    address = args.address

    if not address:
        all_devices = config.get_all_devices()
        if all_devices:
            # Show all configured devices (the host reads them from config)
            if len(all_devices) == 1:
                addr, protocol, name = all_devices[0]
                display = f"{name} ({addr})" if name else addr
                log.info(f"Using device from {config.devices_config_file}: {display}")
            else:
                log.info(f"Using {len(all_devices)} devices from {config.devices_config_file}:")
                for addr, protocol, name in all_devices:
                    display = f"{name} ({addr})" if name else addr
                    log.info(f"  - [{protocol.value}] {display}")
            address = all_devices[0][0]
        else:
            if args.daemon:
                log.info("No devices configured. Starting API server for pairing.")
            else:
                log.error("No device address specified. Use --address or create devices.conf")
                log.info("Run with --pair to set up a new device")
                sys.exit(1)

    if args.daemon:
        # Use daemon module for proper reconnect handling
        asyncio.run(daemon_main())
    else:
        asyncio.run(run_mode())


if __name__ == '__main__':
    main()
