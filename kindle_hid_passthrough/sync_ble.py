#!/usr/bin/env python3
"""BLE L2CAP CoC sync channel (Phase 1 proof) over Bumble.

Inverse direction approved for Kindle <-> S24:
  - Kindle advertises legacy connectable ADV_IND carrying manufacturer data
    (company 0xFFFF):
        56 52 | ver 01 | tipo 20 | counter(4B BE) | HMAC[0:8] | psm(2B BE) | flags(1B)
    where HMAC = HMAC-SHA256(key, ver|tipo|counter|psm|flags)[:8].
  - Kindle serves an L2CAP LE credit-based channel (CoC) on the advertised PSM
    (default 0x0080).
  - S24 wakes via its existing hardware PendingIntent ScanFilter, starts a short
    connectedDevice foreground service, connects via createL2capChannel(psm)
    (mode 'secure', flag 0x00) or createInsecureL2capChannel(psm) (mode
    'insecure', flag 0x01), exchanges an authenticated HELLO + 100 KB each way,
    sends ACK 0x06, and disconnects.

Standalone mode (--sync-once) opens /dev/stpbt only for the window, aborts
immediately on powerd readyToSuspend, and releases the radio on exit.
"""

import asyncio
import errno
import hashlib
import hmac
import json
import logging
import os
import signal
import struct
import subprocess
import threading
import time
from typing import Callable, Optional

from bumble.core import BT_LE_TRANSPORT
from bumble.device import AdvertisingType
from bumble.hci import (
    HCI_AclDataPacket,
    HCI_LE_READ_MAXIMUM_DATA_LENGTH_COMMAND,
    HCI_LE_READ_SUGGESTED_DEFAULT_DATA_LENGTH_COMMAND,
    HCI_LE_SET_DATA_LENGTH_COMMAND,
    HCI_LE_WRITE_SUGGESTED_DEFAULT_DATA_LENGTH_COMMAND,
    HCI_LE_Read_Maximum_Data_Length_Command,
    HCI_LE_Read_Suggested_Default_Data_Length_Command,
    OwnAddressType,
    Phy,
    Role,
)
from bumble.keys import JsonKeyStore
from bumble.l2cap import LeCreditBasedChannelSpec
from bumble.pairing import PairingConfig, PairingDelegate

from bt_setup import chip, prepare_bt
from config import config
from logging_utils import errstr, log
from transport import create_bumble_device

COMPANY_ID = 0xFFFF
MAGIC_MFG = b'\x56\x52'
PROTO_VERSION = 0x01
TYPE_SYNC = 0x20
DEFAULT_PSM = 0x0080
FLAG_SECURE = 0x00
FLAG_INSECURE = 0x01
FLAG_MAILBOX = 0x02

ADV_IND = 0x00
OWN_ADDRESS_PUBLIC = 0x00
ALL_CHANNELS = 0x07

HELLO_MAGIC = b'VRSY'
HELLO_LEN = 32
FRAME_TYPE_TEST = 0x01
FRAME_TYPE_MAILBOX = 0x02
FRAME_HEADER_LEN = 5
FRAME_MAC_LEN = 16
ACK_BYTE = b'\x06'

DEFAULT_KEY_PATH = '/mnt/us/koreader/plugins/achar.koplugin/chave.hex'
DEFAULT_KEYS_FILE = '/mnt/us/koreader/settings/caixa-postal/ble_sync_keys.json'
DEFAULT_COUNTER_FILE = '/mnt/us/koreader/settings/caixa-postal/ble_sync_counter'
DEFAULT_MAILBOX_DIR = '/mnt/us/koreader/settings/caixa-postal'
ACHAR_PAUSA_PATH = '/tmp/achar_pausa'
ACHAR_SH_PATH = '/mnt/us/koreader/plugins/achar.koplugin/achar.sh'
MAX_FRAME_BYTES = 16 * 1024 * 1024
# Below this a frame is gone before the link finishes speeding up.
LINK_WAIT_MIN_BYTES = 1024
EXIT_ARM_EXPIRED = 3


def next_sync_counter(
    counter_file: str = DEFAULT_COUNTER_FILE,
    now: Optional[float] = None,
) -> int:
    """Return a monotonically increasing 32-bit unsigned counter persisted on disk.

    If the file is missing or unreadable, seed from int(time.time()) so a wiped
    counter file never regresses below the peer's persisted sync_ultimo_cnt.
    The clock is only used as a seed, never for validation.
    """
    current = 0
    seeded = False
    try:
        with open(counter_file, 'r', encoding='utf-8') as f:
            raw = f.read().strip()
        if raw:
            val = int(raw)
            if val > 0:
                current = val
            else:
                seeded = True
        else:
            seeded = True
    except (OSError, ValueError):
        seeded = True

    if seeded:
        seed = max(1, int(time.time() if now is None else now)) & 0xFFFFFFFF
        nxt = max(current + 1, seed) & 0xFFFFFFFF
    else:
        nxt = (current + 1) & 0xFFFFFFFF
    if nxt == 0:
        nxt = 1
    parent = os.path.dirname(counter_file)
    if parent:
        os.makedirs(parent, exist_ok=True)
    tmp = f'{counter_file}.tmp'
    with open(tmp, 'w', encoding='utf-8') as f:
        f.write(f'{nxt}\n')
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, counter_file)
    return nxt


def acquire_achar_pause(
    pausa_path: str = ACHAR_PAUSA_PATH,
    achar_sh: str = ACHAR_SH_PATH,
    wait_s: float = 6.0,
    device_path: str = '/dev/stpbt',
) -> tuple[bool, bool]:
    """Pause achar.sh cooperatively via /tmp/achar_pausa and wait until radio is free.

    Returns (acquired, created_pausa). Never sends signals to achar.sh.
    """
    created_pausa = False
    if not os.path.exists(pausa_path):
        try:
            with open(pausa_path, 'w', encoding='utf-8'):
                pass
            created_pausa = True
        except OSError as e:
            log.warning(f'[SyncBLE] Could not create {pausa_path}: {e}')
            return False, False

    deadline = time.monotonic() + wait_s
    while True:
        if os.path.exists(achar_sh):
            try:
                r = subprocess.run(['sh', achar_sh, 'vazio'], capture_output=True, timeout=3)
                is_free = (r.returncode == 0)
            except (OSError, subprocess.TimeoutExpired):
                is_free = False
        else:
            import bt_mtk
            is_free = not bt_mtk._find_holders(device_path)

        if is_free:
            return True, created_pausa
        if time.monotonic() >= deadline:
            break
        time.sleep(0.5)

    release_achar_pause(created_pausa, pausa_path=pausa_path)
    return False, False


def release_achar_pause(created_pausa: bool, pausa_path: str = ACHAR_PAUSA_PATH) -> None:
    if not created_pausa:
        return
    try:
        os.unlink(pausa_path)
    except FileNotFoundError:
        pass
    except OSError as e:
        log.warning(f'[SyncBLE] Could not remove {pausa_path}: {e}')


def load_key(path: str) -> bytes:
    with open(path, 'r', encoding='utf-8') as f:
        hex_str = f.read().strip()
    key = bytes.fromhex(hex_str)
    if not key:
        raise ValueError(f'Empty key in {path}')
    return key


def build_sync_adv_data(
    key: bytes,
    psm: int = DEFAULT_PSM,
    flags: int = FLAG_INSECURE,
    counter: Optional[int] = None,
    kind: int = TYPE_SYNC,
) -> bytes:
    """Build legacy AD payload (26 bytes <= 31) with HMAC-signed sync beacon."""
    if counter is None:
        counter = int(time.time())
    cnt_bytes = struct.pack('>I', int(counter) & 0xFFFFFFFF)
    psm_bytes = struct.pack('>H', int(psm) & 0xFFFF)
    flags_byte = bytes([int(flags) & 0xFF])
    signed = bytes([PROTO_VERSION, kind]) + cnt_bytes + psm_bytes + flags_byte
    mac = hmac.new(key, signed, hashlib.sha256).digest()[:8]
    mfg_payload = MAGIC_MFG + bytes([PROTO_VERSION, kind]) + cnt_bytes + mac + psm_bytes + flags_byte
    # Flags AD (0x06 = LE General Discoverable | BR/EDR Not Supported) + Mfg AD (0xFF)
    flags_ad = b'\x02\x01\x06'
    mfg_ad = bytes([1 + 2 + len(mfg_payload), 0xFF]) + struct.pack('<H', COMPANY_ID) + mfg_payload
    ad = flags_ad + mfg_ad
    if len(ad) > 31:
        raise ValueError(f'AD payload too large: {len(ad)} bytes')
    return ad


def build_hello(
    key: bytes,
    flags: int,
    nonce: bytes,
    timestamp: Optional[int] = None,
) -> bytes:
    """Build 32-byte authenticated HELLO message."""
    if len(nonce) != 8:
        raise ValueError('nonce must be 8 bytes')
    if timestamp is None:
        timestamp = int(time.time())
    body = HELLO_MAGIC + bytes([PROTO_VERSION, flags & 0xFF]) + nonce + struct.pack('>I', int(timestamp) & 0xFFFFFFFF)
    mac = hmac.new(key, body, hashlib.sha256).digest()[:14]
    return body + mac


def parse_hello(
    data: bytes,
    key: bytes,
    seen_nonces: Optional[set] = None,
    now: Optional[float] = None,
) -> dict:
    """Validate 32-byte HELLO message (HMAC + nonce anti-replay, no clock cutoff)."""
    if len(data) != HELLO_LEN:
        raise ValueError(f'invalid HELLO length: {len(data)}')
    body, recv_mac = data[:18], data[18:]
    if body[:4] != HELLO_MAGIC:
        raise ValueError('invalid HELLO magic')
    if body[4] != PROTO_VERSION:
        raise ValueError(f'unsupported HELLO version: {body[4]}')
    expected_mac = hmac.new(key, body, hashlib.sha256).digest()[:14]
    if not hmac.compare_digest(recv_mac, expected_mac):
        raise ValueError('invalid HELLO HMAC')
    flags = body[5]
    nonce = body[6:14]
    ts = struct.unpack('>I', body[14:18])[0]
    ref_now = time.time() if now is None else now
    clock_diff_s = ts - int(ref_now)
    if seen_nonces is not None:
        if nonce in seen_nonces:
            raise ValueError('HELLO nonce replay detected')
        seen_nonces.add(nonce)
    return {
        'version': body[4],
        'flags': flags,
        'nonce': nonce,
        'timestamp': ts,
        'clock_diff_s': clock_diff_s,
    }


def encode_frame(key: bytes, peer_nonce: bytes, frame_type: int, payload: bytes) -> bytes:
    """Encode type(1B) | len(4B BE) | payload | HMAC(16B)."""
    header = struct.pack('>BI', frame_type & 0xFF, len(payload))
    h = hmac.new(key, peer_nonce, hashlib.sha256)
    h.update(header)
    h.update(payload)
    return header + payload + h.digest()[:FRAME_MAC_LEN]


def verify_frame(key: bytes, my_nonce: bytes, frame_type: int, payload: bytes, recv_mac: bytes) -> None:
    """Verify frame HMAC; raises ValueError on mismatch."""
    header = struct.pack('>BI', frame_type & 0xFF, len(payload))
    h = hmac.new(key, my_nonce, hashlib.sha256)
    h.update(header)
    h.update(payload)
    expected = h.digest()[:FRAME_MAC_LEN]
    if not hmac.compare_digest(recv_mac, expected):
        raise ValueError('invalid frame HMAC')


def read_memory_kb() -> dict:
    """Read current VmRSS and peak VmHWM from /proc/self/status."""
    rss_kb = None
    peak_rss_kb = None
    try:
        with open('/proc/self/status', 'r', encoding='utf-8') as f:
            for line in f:
                if line.startswith('VmRSS:'):
                    rss_kb = int(line.split()[1])
                elif line.startswith('VmHWM:'):
                    peak_rss_kb = int(line.split()[1])
    except (OSError, ValueError, IndexError):
        pass
    return {'rss_kb': rss_kb, 'peak_rss_kb': peak_rss_kb}


class _JustWorksDelegate(PairingDelegate):
    """Auto-accept Just Works pairing for the dedicated sync keystore."""

    def __init__(self):
        super().__init__(io_capability=PairingDelegate.NO_OUTPUT_NO_INPUT)

    async def accept(self):
        return True

    async def compare_numbers(self, number, digits):
        return True

    async def get_number(self):
        return 0

    async def display_number(self, number, digits):
        log.info(f'[SyncBLE] Display PIN: {number:0{digits}}')


def _is_safe_mailbox_name(name: str) -> bool:
    if not isinstance(name, str) or not name or not name.endswith('.json'):
        return False
    if name != os.path.basename(name):
        return False
    if '/' in name or '\\' in name or '..' in name or name.startswith('.'):
        return False
    return True


def collect_mailbox_outbox(mailbox_dir: str = DEFAULT_MAILBOX_DIR) -> tuple[bytes, list[str]]:
    """Collect *.json files from <mailbox_dir>/saida into a single UTF-8 JSON envelope."""
    outbox = os.path.join(mailbox_dir, 'saida')
    files_payload = []
    sent_paths = []
    if os.path.isdir(outbox):
        for name in sorted(os.listdir(outbox)):
            if not _is_safe_mailbox_name(name):
                continue
            path = os.path.join(outbox, name)
            if not os.path.isfile(path):
                continue
            with open(path, 'r', encoding='utf-8') as f:
                content = f.read()
            files_payload.append({'name': name, 'content': content})
            sent_paths.append(path)
    envelope = json.dumps({'v': 1, 'files': files_payload}, ensure_ascii=False).encode('utf-8')
    return envelope, sent_paths


def deliver_mailbox_inbox(mailbox_dir: str, payload_bytes: bytes) -> list[str]:
    """Validate mailbox envelope JSON and atomically write each *.json into <mailbox_dir>/entrada."""
    inbox = os.path.join(mailbox_dir, 'entrada')
    os.makedirs(inbox, exist_ok=True)
    data = json.loads(payload_bytes.decode('utf-8'))
    if not isinstance(data, dict) or data.get('v') != 1 or not isinstance(data.get('files'), list):
        raise ValueError('invalid mailbox envelope')
    written = []
    for entry in data['files']:
        if not isinstance(entry, dict):
            raise ValueError('invalid mailbox file entry')
        name = entry.get('name', '')
        content = entry.get('content')
        if not _is_safe_mailbox_name(name) or not isinstance(content, str):
            raise ValueError(f'unsafe or invalid mailbox entry: {name!r}')
        tmp_path = os.path.join(inbox, f'.{name}.tmp')
        dst_path = os.path.join(inbox, name)
        with open(tmp_path, 'w', encoding='utf-8') as f:
            f.write(content)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp_path, dst_path)
        written.append(name)
    return written


def clear_sent_outbox(sent_paths: list[str]) -> int:
    """Remove outbox files only after remote ACK has been verified."""
    removed = 0
    for path in sent_paths:
        try:
            os.unlink(path)
            removed += 1
        except FileNotFoundError:
            pass
    return removed


def create_sync_pairing_config(_conn=None, bonding: bool = True) -> PairingConfig:
    return PairingConfig(
        sc=True,
        mitm=False,
        bonding=bonding,
        delegate=_JustWorksDelegate(),
    )


class _ChannelReader:
    """Async stream wrapper over Bumble LeCreditBasedChannel SDU callbacks."""

    def __init__(self, channel):
        self._channel = channel
        self._buf = bytearray()
        self._event = asyncio.Event()
        self._closed = False
        channel.sink = self._on_sdu
        channel.on('close', self._on_close)

    def _on_sdu(self, sdu: bytes):
        if sdu:
            self._buf.extend(sdu)
            self._event.set()

    def _on_close(self):
        self._closed = True
        self._event.set()

    async def read_exact(self, n: int, timeout: float = 15.0) -> bytes:
        deadline = time.monotonic() + timeout
        while len(self._buf) < n:
            if self._closed:
                raise ConnectionError(f'channel closed with {len(self._buf)}/{n} bytes')
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise asyncio.TimeoutError(f'timed out reading {n} bytes (got {len(self._buf)})')
            self._event.clear()
            if len(self._buf) >= n or self._closed:
                continue
            await asyncio.wait_for(self._event.wait(), timeout=remaining)
        out = bytes(self._buf[:n])
        del self._buf[:n]
        return out


def _get_host(conn):
    """Return the Bumble Host for a device.Connection or mock."""
    device = getattr(conn, 'device', None)
    host = getattr(device, 'host', None) if device is not None else None
    if host is not None:
        return host
    return getattr(conn, 'host', None)


def _get_acl_queue(conn):
    """Return Bumble's DataPacketQueue for a device.Connection or mock.

    In Bumble 0.0.226 the queue lives on host.Connection (reachable via
    device.host.get_data_packet_queue(handle)), not on device.Connection.
    """
    handle = getattr(conn, 'handle', None)
    host = _get_host(conn)
    if host is not None and handle is not None:
        getter = getattr(host, 'get_data_packet_queue', None)
        if callable(getter):
            q = getter(handle)
            if q is not None:
                return q
        conns = getattr(host, 'connections', None)
        if isinstance(conns, dict):
            hconn = conns.get(handle)
            if hconn is not None:
                q = getattr(hconn, 'acl_packet_queue', None)
                if q is not None:
                    return q
    return getattr(conn, 'acl_packet_queue', None)


def _acl_queue_snapshot(conn) -> Optional[dict]:
    """Defensive snapshot of Bumble's DataPacketQueue for a connection."""
    q = _get_acl_queue(conn)
    if q is None:
        return None
    handle = getattr(conn, 'handle', None)
    conn_states = getattr(q, '_connection_state', None)
    state = conn_states.get(handle) if isinstance(conn_states, dict) else None
    packets = getattr(q, '_packets', None)
    pending = 0
    if packets is not None and handle is not None:
        try:
            pending = sum(1 for item in packets if len(item) >= 2 and item[1] == handle)
        except Exception:
            pending = -1
    host = _get_host(conn)
    shared_with_classic = (
        (q is getattr(host, 'acl_packet_queue', None))
        if host is not None
        else None
    )
    return {
        'handle': handle,
        'max_packet_size': getattr(q, 'max_packet_size', None),
        'max_in_flight': getattr(q, 'max_in_flight', None),
        'global_in_flight': getattr(q, '_in_flight', None),
        'in_flight': getattr(state, 'in_flight', 0) if state is not None else 0,
        'queued': getattr(q, 'queued', None),
        'completed': getattr(q, 'completed', None),
        'pending': pending,
        'shared_with_classic': shared_with_classic,
    }


async def _drain_acl_queue(conn, timeout: float = 20.0) -> None:
    """Wait until both in_flight and pending ACL packets for conn reach zero.

    Avoids Bumble DataPacketQueue.drain()'s Event.set()/clear() race and
    exits promptly if the connection disconnects.
    """
    q = _get_acl_queue(conn)
    handle = getattr(conn, 'handle', None)
    if q is None or handle is None or not hasattr(q, 'drain'):
        return
    deadline = time.monotonic() + timeout
    while True:
        if getattr(conn, 'is_disconnected', False):
            return
        snap = _acl_queue_snapshot(conn)
        if snap is None or (snap['in_flight'] == 0 and snap['pending'] == 0):
            return
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise asyncio.TimeoutError(
                f'ACL queue drain timeout (in_flight={snap["in_flight"]}, pending={snap["pending"]})'
            )
        conn_states = getattr(q, '_connection_state', None)
        if not isinstance(conn_states, dict) or handle not in conn_states:
            return
        step = min(0.25, remaining)
        try:
            await asyncio.wait_for(q.drain(handle), timeout=step)
        except asyncio.TimeoutError:
            continue
        except ValueError:
            return
        snap_after = _acl_queue_snapshot(conn)
        if snap_after is not None and (snap_after['in_flight'] > 0 or snap_after['pending'] > 0):
            await asyncio.sleep(min(0.02, max(0.0, deadline - time.monotonic())))


async def _collect_host_caps(device) -> dict:
    """Collect LE ACL flow control and Data Length capabilities after reset."""
    host = getattr(device, 'host', None)
    if host is None:
        return {}
    supports = getattr(host, 'supports_command', lambda _cmd: None)
    le_q = getattr(host, 'le_acl_packet_queue', None)
    classic_q = getattr(host, 'acl_packet_queue', None)
    caps = {
        'supports_le_read_suggested_dl': bool(supports(HCI_LE_READ_SUGGESTED_DEFAULT_DATA_LENGTH_COMMAND)),
        'supports_le_write_suggested_dl': bool(supports(HCI_LE_WRITE_SUGGESTED_DEFAULT_DATA_LENGTH_COMMAND)),
        'supports_le_set_data_length': bool(supports(HCI_LE_SET_DATA_LENGTH_COMMAND)),
        'supports_le_read_max_dl': bool(supports(HCI_LE_READ_MAXIMUM_DATA_LENGTH_COMMAND)),
        'le_acl_max_packet_size': getattr(le_q, 'max_packet_size', None) if le_q is not None else None,
        'le_acl_max_in_flight': getattr(le_q, 'max_in_flight', None) if le_q is not None else None,
        'le_acl_shared_with_classic': (le_q is classic_q) if (le_q is not None and classic_q is not None) else None,
        'suggested_max_tx_octets_attr': getattr(host, 'suggested_max_tx_octets', None),
        'suggested_max_tx_time_attr': getattr(host, 'suggested_max_tx_time', None),
        'suggested_dl_now': None,
        'max_dl_now': None,
    }
    send_sync = getattr(host, 'send_sync_command', None)
    if callable(send_sync) and caps['supports_le_read_suggested_dl']:
        try:
            resp = await asyncio.wait_for(
                send_sync(HCI_LE_Read_Suggested_Default_Data_Length_Command()), timeout=1.5
            )
            caps['suggested_dl_now'] = {
                'tx_octets': getattr(resp, 'suggested_max_tx_octets', None),
                'tx_time': getattr(resp, 'suggested_max_tx_time', None),
            }
        except Exception as e:
            caps['suggested_dl_now'] = {'error': errstr(e)}
    if callable(send_sync) and caps['supports_le_read_max_dl']:
        try:
            resp = await asyncio.wait_for(
                send_sync(HCI_LE_Read_Maximum_Data_Length_Command()), timeout=1.5
            )
            caps['max_dl_now'] = {
                'max_tx_octets': getattr(resp, 'supported_max_tx_octets', None),
                'max_tx_time': getattr(resp, 'supported_max_tx_time', None),
                'max_rx_octets': getattr(resp, 'supported_max_rx_octets', None),
                'max_rx_time': getattr(resp, 'supported_max_rx_time', None),
            }
        except Exception as e:
            caps['max_dl_now'] = {'error': errstr(e)}
    return caps


async def _optimize_le_link(conn, stats: dict, conn_interval_max: float = 7.5) -> None:
    """Best-effort DLE (tx_time=2120 us), LE 2M PHY, and short conn interval.

    The interval goes last: asked for first, the PHY update never completes on
    the PW6 and the link stays at 1M, halving the peer->Kindle rate.

    On Kindle PW6 (MediaTek Bellatrix4), max_tx_time otherwise stays stuck at
    328 us (27-octet LL PDUs), throttling Kindle->peer TX to ~0.8 KB/s.
    """
    set_dl = getattr(conn, 'set_data_length', None)
    if callable(set_dl):
        try:
            await asyncio.wait_for(set_dl(251, 2120), timeout=1.5)
            stats['dle_set'] = 'ok'
        except Exception as e:
            stats['dle_set'] = errstr(e)

    set_phy = getattr(conn, 'set_phy', None)
    if callable(set_phy):
        try:
            await asyncio.wait_for(
                set_phy(tx_phys=[Phy.LE_2M], rx_phys=[Phy.LE_2M]), timeout=1.5
            )
            stats['phy_set'] = 'ok'
        except Exception as e:
            stats['phy_set'] = errstr(e)

    upd = getattr(conn, 'update_parameters', None)
    if callable(upd):
        try:
            iv_max = max(7.5, float(conn_interval_max))
            stats['conn_interval_req'] = [7.5, iv_max]
            await asyncio.wait_for(
                upd(7.5, iv_max, 0, 5000.0, use_l2cap=True), timeout=1.5
            )
            stats['conn_param_req'] = 'ok'
        except Exception as e:
            stats['conn_param_req'] = errstr(e)


async def _write_chunked(
    channel,
    data: bytes,
    chunk_size: int = 4096,
    conn=None,
    drain_each: bool = False,
    drain_timeout: float = 20.0,
):
    step = max(1, int(chunk_size))
    for offset in range(0, len(data), step):
        channel.write(data[offset:offset + step])
        if drain_each:
            await channel.drain()
            if conn is not None:
                await _drain_acl_queue(conn, timeout=drain_timeout)
    await channel.drain()
    if conn is not None:
        await _drain_acl_queue(conn, timeout=drain_timeout)


async def _handle_sync_session(
    channel,
    key: bytes,
    mode: str,
    flags: int,
    test_kb: int,
    seen_nonces: set,
    t_adv_start: float,
    t_conn: Optional[float],
    stats: dict,
    tx_chunk: int = 4096,
    tx_mps_cap: int = 0,
    tx_drain_each: bool = False,
    tx_max_inflight: int = 0,
    optimize_link: bool = False,
    conn_interval_max: float = 7.5,
    mailbox: bool = False,
    mailbox_dir: str = DEFAULT_MAILBOX_DIR,
):
    t_chan_open = time.monotonic()
    conn = channel.connection
    stats['peer_address'] = str(conn.peer_address)
    stats['connect_ms'] = round(((t_conn or t_chan_open) - t_adv_start) * 1000, 1)
    stats['l2cap_open_ms'] = round((t_chan_open - t_adv_start) * 1000, 1)
    stats['mtu'] = channel.peer_mtu
    stats['mps'] = channel.peer_mps
    stats['tx_chunk'] = int(tx_chunk)
    stats['tx_mps_cap'] = int(tx_mps_cap)
    stats['tx_drain_each'] = bool(tx_drain_each)
    stats['tx_max_inflight'] = int(tx_max_inflight)

    orig_peer_mps = channel.peer_mps
    host = _get_host(conn)
    q = _get_acl_queue(conn)
    orig_max_in_flight = getattr(q, 'max_in_flight', None) if q is not None else None
    orig_nocp = None
    orig_send_hci = None
    nocp_state = {'t0': None, 'events': 0, 'packets': 0, 'first_15': [], 'last_ms': None}
    tx_hci_state = {'dlen_hist': {}, 'max_in_flight_seen': 0}
    link_events = [{
        't_ms': 0.0,
        'event': 'init',
        'parameters': str(getattr(conn, 'parameters', None)),
        'data_length': str(getattr(conn, 'data_length', None)),
        'phy': str(getattr(conn, 'phy', None)),
    }]
    link_listeners = []

    def _add_link_listener(evt_name):
        def _cb(*_args):
            phy_val = str(_args[0]) if _args else str(getattr(conn, 'phy', None))
            link_events.append({
                't_ms': round((time.monotonic() - t_chan_open) * 1000, 1),
                'event': evt_name,
                'parameters': str(getattr(conn, 'parameters', None)),
                'data_length': str(getattr(conn, 'data_length', None)),
                'phy': phy_val,
            })
        if hasattr(conn, 'on') and hasattr(conn, 'remove_listener'):
            conn.on(evt_name, _cb)
            link_listeners.append((evt_name, _cb))

    for _evt in ('connection_parameters_update', 'connection_data_length_change', 'connection_phy_update'):
        _add_link_listener(_evt)

    if host is not None and hasattr(host, 'on_hci_number_of_completed_packets_event'):
        orig_nocp = host.on_hci_number_of_completed_packets_event
        my_handle = getattr(conn, 'handle', None)

        def _wrapped_nocp(event):
            t_start = nocp_state['t0']
            if t_start is not None and my_handle is not None:
                handles = getattr(event, 'connection_handles', ()) or ()
                counts = getattr(event, 'num_completed_packets', ()) or ()
                for h, c in zip(handles, counts):
                    if h == my_handle:
                        dt_ms = round((time.monotonic() - t_start) * 1000, 1)
                        nocp_state['events'] += 1
                        nocp_state['packets'] += int(c)
                        nocp_state['last_ms'] = dt_ms
                        if len(nocp_state['first_15']) < 15:
                            nocp_state['first_15'].append([dt_ms, int(c)])
            return orig_nocp(event)

        host.on_hci_number_of_completed_packets_event = _wrapped_nocp
    if host is not None and hasattr(host, 'send_hci_packet'):
        orig_send_hci = host.send_hci_packet
        my_handle = getattr(conn, 'handle', None)

        def _wrapped_send_hci(packet):
            if nocp_state['t0'] is not None and my_handle is not None:
                if isinstance(packet, HCI_AclDataPacket) and getattr(packet, 'connection_handle', None) == my_handle:
                    dlen_key = str(len(getattr(packet, 'data', b'') or b''))
                    tx_hci_state['dlen_hist'][dlen_key] = tx_hci_state['dlen_hist'].get(dlen_key, 0) + 1
                    cur_q = _get_acl_queue(conn)
                    if cur_q is not None:
                        in_fl = getattr(cur_q, '_in_flight', 0) or 0
                        if in_fl > tx_hci_state['max_in_flight_seen']:
                            tx_hci_state['max_in_flight_seen'] = int(in_fl)
            ret = orig_send_hci(packet)
            if nocp_state['t0'] is not None and my_handle is not None:
                cur_q = _get_acl_queue(conn)
                if cur_q is not None:
                    in_fl = getattr(cur_q, '_in_flight', 0) or 0
                    if in_fl > tx_hci_state['max_in_flight_seen']:
                        tx_hci_state['max_in_flight_seen'] = int(in_fl)
            return ret

        host.send_hci_packet = _wrapped_send_hci
    link_task = None
    try:
        # Attach sink immediately so early peer SDUs (e.g. HELLO) arriving
        # during encryption or DLE/PHY/interval negotiation are buffered.
        reader = _ChannelReader(channel)

        if mode == 'secure':
            wait_end = time.monotonic() + 8.0
            while not getattr(conn, 'is_encrypted', False) and time.monotonic() < wait_end:
                await asyncio.sleep(0.05)
            if not getattr(conn, 'is_encrypted', False):
                stats['encrypted'] = False
                raise PermissionError('secure mode requires encrypted LE link')

        stats['encrypted'] = bool(getattr(conn, 'is_encrypted', False))
        stats['optimize_link'] = bool(optimize_link)
        if optimize_link:
            # The small frames go ahead meanwhile, only a large one waits for it.
            link_task = asyncio.create_task(
                _optimize_le_link(conn, stats, conn_interval_max=conn_interval_max))

        # 1. Authenticated HELLO exchange
        t_hs0 = time.monotonic()
        my_nonce = os.urandom(8)
        peer_hello_raw = await reader.read_exact(HELLO_LEN, timeout=10.0)
        peer_hello = parse_hello(peer_hello_raw, key, seen_nonces=seen_nonces)
        peer_nonce = peer_hello['nonce']
        stats['peer_timestamp'] = peer_hello['timestamp']
        stats['local_timestamp'] = int(time.time())
        stats['clock_diff_s'] = peer_hello['clock_diff_s']
        await _write_chunked(channel, build_hello(key, flags, my_nonce), conn=conn, drain_timeout=10.0)
        t_hs1 = time.monotonic()
        stats['handshake_ms'] = round((t_hs1 - t_hs0) * 1000, 1)

        # 2. Receive frame from S24
        t_rx0 = time.monotonic()
        header = await reader.read_exact(FRAME_HEADER_LEN, timeout=15.0)
        frame_type, payload_len = struct.unpack('>BI', header)
        expected_type = FRAME_TYPE_MAILBOX if mailbox else FRAME_TYPE_TEST
        if frame_type != expected_type:
            raise ValueError(f'unexpected frame type: {frame_type} (expected {expected_type})')
        if payload_len > MAX_FRAME_BYTES:
            raise ValueError(f'frame too large: {payload_len}')
        rx_payload = await reader.read_exact(payload_len, timeout=30.0)
        rx_mac = await reader.read_exact(FRAME_MAC_LEN, timeout=10.0)
        verify_frame(key, my_nonce, frame_type, rx_payload, rx_mac)
        if mailbox:
            rx_files = deliver_mailbox_inbox(mailbox_dir, rx_payload)
            stats['rx_files'] = len(rx_files)
            stats['rx_file_names'] = rx_files
            await _write_chunked(channel, ACK_BYTE, conn=conn, drain_timeout=10.0)
        t_rx1 = time.monotonic()
        rx_ms = max((t_rx1 - t_rx0) * 1000, 0.1)
        stats['rx_bytes'] = payload_len
        stats['rx_ms'] = round(rx_ms, 1)
        stats['rx_kbps'] = round((payload_len / 1024.0) / (rx_ms / 1000.0), 2)
        stats['rx_sha256'] = hashlib.sha256(rx_payload).hexdigest()

        # 3. Send frame back to S24
        if tx_mps_cap > 0:
            channel.peer_mps = min(channel.peer_mps, int(tx_mps_cap))
        elif optimize_link and q is not None:
            max_pkt = getattr(q, 'max_packet_size', 0) or 0
            if max_pkt > 4:
                # Keep 4-byte L2CAP header + K-frame payload inside one ACL packet
                channel.peer_mps = min(channel.peer_mps, max_pkt - 4)
        stats['tx_mps_effective'] = channel.peer_mps
        if tx_max_inflight > 0 and q is not None and orig_max_in_flight is not None:
            q.max_in_flight = min(orig_max_in_flight, int(tx_max_inflight))
        stats['acl_before'] = _acl_queue_snapshot(conn)
        stats['tx_credits_before'] = getattr(channel, 'credits', None)

        sent_paths: list[str] = []
        if mailbox:
            tx_payload, sent_paths = collect_mailbox_outbox(mailbox_dir)
            stats['tx_files'] = len(sent_paths)
            stats['tx_file_names'] = [os.path.basename(p) for p in sent_paths]
            tx_frame = encode_frame(key, peer_nonce, FRAME_TYPE_MAILBOX, tx_payload)
        else:
            tx_payload = os.urandom(max(0, int(test_kb)) * 1024)
            tx_frame = encode_frame(key, peer_nonce, FRAME_TYPE_TEST, tx_payload)
        if link_task is not None and len(tx_payload) >= LINK_WAIT_MIN_BYTES:
            await asyncio.wait([link_task], timeout=1.0)
        stats['tx_bytes'] = len(tx_payload)
        stats['tx_sha256'] = hashlib.sha256(tx_payload).hexdigest()

        t_tx0 = time.monotonic()
        nocp_state['t0'] = t_tx0
        if tx_drain_each:
            await _write_chunked(
                channel,
                tx_frame,
                chunk_size=tx_chunk,
                conn=conn,
                drain_each=True,
                drain_timeout=30.0,
            )
            stats['acl_after_write'] = _acl_queue_snapshot(conn)
            stats['tx_queue_ms'] = None
            stats['tx_drain_ms'] = round((time.monotonic() - t_tx0) * 1000, 1)
        else:
            step = max(1, int(tx_chunk))
            for offset in range(0, len(tx_frame), step):
                channel.write(tx_frame[offset:offset + step])
            await channel.drain()
            t_q1 = time.monotonic()
            stats['acl_after_write'] = _acl_queue_snapshot(conn)
            stats['tx_queue_ms'] = round((t_q1 - t_tx0) * 1000, 1)
            await _drain_acl_queue(conn, timeout=30.0)
            stats['tx_drain_ms'] = round((time.monotonic() - t_q1) * 1000, 1)
        t_tx1 = time.monotonic()
        tx_ms = max((t_tx1 - t_tx0) * 1000, 0.1)
        stats['tx_ms'] = round(tx_ms, 1)
        stats['tx_kbps'] = round((len(tx_payload) / 1024.0) / (tx_ms / 1000.0), 2)

        # 4. Wait for ACK
        ack = await reader.read_exact(1, timeout=10.0)
        if ack != ACK_BYTE:
            raise ValueError(f'unexpected ACK: {ack.hex()}')
        if mailbox and sent_paths:
            stats['tx_cleared'] = clear_sent_outbox(sent_paths)
        t_end = time.monotonic()
        stats['total_transfer_ms'] = round((t_end - t_hs0) * 1000, 1)
        stats['ok'] = True
    finally:
        if link_task is not None:
            link_task.cancel()
        if host is not None and orig_send_hci is not None:
            host.send_hci_packet = orig_send_hci
        if host is not None and orig_nocp is not None:
            host.on_hci_number_of_completed_packets_event = orig_nocp
        for _evt, _cb in link_listeners:
            try:
                conn.remove_listener(_evt, _cb)
            except Exception:
                pass
        stats['acl_final'] = _acl_queue_snapshot(conn)
        stats['acl_tx_dlen_hist'] = tx_hci_state['dlen_hist']
        stats['max_in_flight_seen'] = tx_hci_state['max_in_flight_seen']
        stats['nocp_events'] = nocp_state['events']
        stats['nocp_packets'] = nocp_state['packets']
        stats['nocp_first_15'] = nocp_state['first_15']
        stats['nocp_last_ms'] = nocp_state['last_ms']
        stats['link_events'] = link_events
        stats['tx_credits_final'] = getattr(channel, 'credits', None)
        out_q = getattr(channel, 'out_queue', None)
        stats['tx_out_queue_final'] = len(out_q) if out_q is not None else None
        out_sdu = getattr(channel, 'out_sdu', None)
        stats['tx_out_sdu_final'] = len(out_sdu) if out_sdu else 0
        channel.peer_mps = orig_peer_mps
        if q is not None and orig_max_in_flight is not None:
            q.max_in_flight = orig_max_in_flight


async def run_on_device(
    device,
    key_path: str = DEFAULT_KEY_PATH,
    mode: str = 'insecure',
    timeout: float = 20.0,
    test_kb: int = 100,
    psm: int = DEFAULT_PSM,
    stop_event: Optional[asyncio.Event] = None,
    process_start_t: Optional[float] = None,
    counter_file: str = DEFAULT_COUNTER_FILE,
    tx_chunk: int = 4096,
    tx_mps_cap: int = 0,
    tx_drain_each: bool = False,
    tx_max_inflight: int = 0,
    optimize_link: bool = False,
    conn_interval_max: float = 7.5,
    mailbox: bool = False,
    mailbox_dir: str = DEFAULT_MAILBOX_DIR,
    on_exchanged: Optional[Callable[[dict], None]] = None,
) -> dict:
    """Advertise sync beacon, accept one L2CAP CoC session, exchange test_kb or mailbox.

    on_exchanged gets the stats of a good exchange before the link is torn down,
    which can take seconds when the peer is already gone.
    """
    if mode not in ('secure', 'insecure'):
        raise ValueError(f'invalid sync mode: {mode}')
    key = load_key(key_path)
    flags = (FLAG_SECURE if mode == 'secure' else FLAG_INSECURE) | (FLAG_MAILBOX if mailbox else 0)
    adv_counter = next_sync_counter(counter_file)
    ad_data = build_sync_adv_data(key, psm=psm, flags=flags, counter=adv_counter)
    seen_nonces: set = set()

    stats = {
        'ok': False,
        'mode': mode,
        'psm': psm,
        'test_kb': int(test_kb),
        'adv_counter': adv_counter,
        'adv_start_epoch_ms': None,
        'aborted_by_suspend': False,
        'encrypted': None,
        'peer_address': None,
        'peer_timestamp': None,
        'local_timestamp': None,
        'clock_diff_s': None,
        'cold_start_ms': None,
        'connect_ms': None,
        'l2cap_open_ms': None,
        'handshake_ms': None,
        'rx_bytes': 0,
        'rx_ms': None,
        'rx_kbps': None,
        'rx_sha256': None,
        'tx_bytes': 0,
        'tx_ms': None,
        'tx_kbps': None,
        'tx_sha256': None,
        'total_transfer_ms': None,
        'error': None,
        'timestamp': int(time.time()),
    }
    stats['host_caps'] = await _collect_host_caps(device)

    done = asyncio.Event()
    link_lost = asyncio.Event()
    active_conn = None
    active_channel = None
    t_conn = None
    t_adv_start = time.monotonic()

    def on_le_conn(conn):
        nonlocal active_conn, t_conn
        # Links we initiated are HID devices, not a peer answering the window.
        if (getattr(conn, 'transport', None) != BT_LE_TRANSPORT
                or getattr(conn, 'role', None) != Role.PERIPHERAL):
            return
        active_conn = conn
        t_conn = time.monotonic()
        conn.on('disconnection', on_le_disconn)
        log.info(f'[SyncBLE] LE connection from {conn.peer_address}')

    def on_le_disconn(_reason):
        nonlocal active_conn
        active_conn = None
        if active_channel is None:
            link_lost.set()

    async def session_runner(channel):
        nonlocal active_channel
        active_channel = channel
        try:
            await _handle_sync_session(
                channel, key, mode, flags, test_kb, seen_nonces, t_adv_start, t_conn, stats,
                tx_chunk=tx_chunk,
                tx_mps_cap=tx_mps_cap,
                tx_drain_each=tx_drain_each,
                tx_max_inflight=tx_max_inflight,
                optimize_link=optimize_link,
                conn_interval_max=conn_interval_max,
                mailbox=mailbox,
                mailbox_dir=mailbox_dir,
            )
            log.success(
                f'[SyncBLE] Exchange OK ({mode}): rx={stats["rx_bytes"]}B '
                f'({stats["rx_kbps"]} KB/s) tx={stats["tx_bytes"]}B '
                f'({stats["tx_kbps"]} KB/s) encrypted={stats["encrypted"]}'
            )
            if on_exchanged is not None:
                on_exchanged(stats)
        except asyncio.CancelledError:
            stats['error'] = 'cancelled'
            raise
        except Exception as e:
            stats['error'] = errstr(e)
            log.warning(f'[SyncBLE] Session error: {stats["error"]}')
        finally:
            try:
                await asyncio.wait_for(channel.disconnect(), timeout=2.0)
            except Exception:
                pass
            done.set()

    def on_coc_channel(channel):
        asyncio.create_task(session_runner(channel))

    spec = LeCreditBasedChannelSpec(psm=psm, mtu=4096, mps=247, max_credits=32)
    server = device.create_l2cap_server(spec=spec, handler=on_coc_channel)
    device.on('connection', on_le_conn)
    advertising = False

    async def advertise():
        await device.start_advertising(
            advertising_type=AdvertisingType.UNDIRECTED_CONNECTABLE_SCANNABLE,
            own_address_type=OwnAddressType.PUBLIC,
            auto_restart=False,
            advertising_data=ad_data,
            advertising_interval_min=100,
            advertising_interval_max=100,
        )

    async def wait_exchange():
        """Return once an exchange ends, listening again after a link that
        dropped before opening its channel."""
        while True:
            waiters = [asyncio.create_task(done.wait()),
                       asyncio.create_task(link_lost.wait())]
            try:
                await asyncio.wait(waiters, return_when=asyncio.FIRST_COMPLETED)
            finally:
                for w in waiters:
                    w.cancel()
            if done.is_set():
                return
            link_lost.clear()
            log.info('[SyncBLE] Link lost before the exchange, advertising again')
            await advertise()

    try:
        await advertise()
        advertising = True
        t_adv_start = time.monotonic()
        stats['adv_start_epoch_ms'] = int(time.time() * 1000)
        if process_start_t is not None:
            stats['cold_start_ms'] = round((t_adv_start - process_start_t) * 1000, 1)
        log.info(
            f'[SyncBLE] Advertising ADV_IND mode={mode} psm=0x{psm:04X} '
            f'len={len(ad_data)}B timeout={timeout:.1f}s'
        )

        exchange_task = asyncio.create_task(wait_exchange())
        wait_tasks = [exchange_task]
        stop_task = None
        if stop_event is not None:
            stop_task = asyncio.create_task(stop_event.wait())
            wait_tasks.append(stop_task)

        try:
            finished, pending = await asyncio.wait(
                wait_tasks, timeout=timeout, return_when=asyncio.FIRST_COMPLETED
            )
            for t in pending:
                t.cancel()
            await asyncio.gather(*pending, return_exceptions=True)
            if stop_task is not None and stop_task in finished:
                stats['aborted_by_suspend'] = True
                stats['error'] = 'aborted_by_suspend'
                log.warning('[SyncBLE] Aborting window (readyToSuspend/SIGTERM)')
            elif not finished:
                stats['error'] = 'timeout'
                log.warning(f'[SyncBLE] Timed out after {timeout:.1f}s')
            else:
                exchange_task.result()
        except asyncio.CancelledError:
            for t in wait_tasks:
                t.cancel()
            stats['aborted_by_suspend'] = True
            stats['error'] = 'cancelled'
            raise
    finally:
        device.remove_listener('connection', on_le_conn)
        if advertising:
            try:
                await asyncio.wait_for(device.stop_advertising(), timeout=2.0)
            except Exception as e:
                log.warning(f'[SyncBLE] Could not disable advertising: {errstr(e)}')
        try:
            server.close()
        except Exception:
            pass
        if active_channel is not None:
            try:
                await asyncio.wait_for(active_channel.disconnect(), timeout=1.0)
            except Exception:
                pass
        if active_conn is not None and not getattr(active_conn, 'is_disconnected', False):
            try:
                await asyncio.wait_for(active_conn.disconnect(), timeout=2.0)
            except Exception:
                pass
        stats.update(read_memory_kb())
    return stats


async def wait_trigger(path: str, timeout: float, stop_event: asyncio.Event) -> bool:
    """Wait for a write on the FIFO at path. False on timeout or stop.

    The FIFO only exists while someone is listening, so a caller can test for it
    before writing. O_RDWR keeps a writer from blocking and from sending EOF.
    """
    try:
        os.unlink(path)
    except FileNotFoundError:
        pass
    os.mkfifo(path, 0o600)
    fd = os.open(path, os.O_RDWR | os.O_NONBLOCK)
    loop = asyncio.get_running_loop()
    fired = asyncio.Event()
    loop.add_reader(fd, fired.set)
    waiters = [asyncio.create_task(fired.wait()), asyncio.create_task(stop_event.wait())]
    try:
        await asyncio.wait(waiters, timeout=timeout, return_when=asyncio.FIRST_COMPLETED)
        return fired.is_set() and not stop_event.is_set()
    finally:
        for w in waiters:
            w.cancel()
        loop.remove_reader(fd)
        os.close(fd)
        try:
            os.unlink(path)
        except FileNotFoundError:
            pass


async def open_radio(configure, wait_s: float = 6.0):
    """create_bumble_device, retrying while achar.sh lets go of the radio.

    One that was already starting when the pause appeared still opens the device
    once, notices the pause within 2 s and leaves. It switches the chip's
    Bluetooth off right after closing, hence the settle time.
    """
    import bt_mtk
    deadline = time.monotonic() + wait_s
    while True:
        try:
            return await create_bumble_device(config.transport, configure=configure)
        except OSError as e:
            if e.errno != errno.EBUSY or time.monotonic() >= deadline:
                raise
            log.info('[SyncBLE] Radio taken in the meantime, waiting for it')
            while bt_mtk._find_holders('/dev/stpbt') and time.monotonic() < deadline:
                await asyncio.sleep(0.2)
            await asyncio.sleep(0.5)


def write_stats(path: str, stats: dict) -> None:
    """Publish the result in one step: readers poll for the file."""
    try:
        os.makedirs(os.path.dirname(path) or '.', exist_ok=True)
        tmp = f'{path}.tmp'
        with open(tmp, 'w', encoding='utf-8') as f:
            f.write(json.dumps(stats, sort_keys=True) + '\n')
        os.replace(tmp, path)
    except OSError as e:
        log.warning(f'[SyncBLE] Could not write stats JSON: {e}')


def _start_suspend_watcher(loop: asyncio.AbstractEventLoop, stop_event: asyncio.Event):
    """Watch powerd readyToSuspend so /dev/stpbt is never held across sleep."""
    holder = {'proc': None, 'stopped': False}

    def watch():
        cmd = [
            'lipc-wait-event', '-m', '-s', '0',
            'com.lab126.powerd', 'readyToSuspend',
        ]
        try:
            proc = subprocess.Popen(
                cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True
            )
            holder['proc'] = proc
        except FileNotFoundError:
            return
        for line in proc.stdout:
            if holder['stopped']:
                break
            if 'readyToSuspend' in line:
                log.warning('[SyncBLE] powerd readyToSuspend received')
                loop.call_soon_threadsafe(stop_event.set)
                break
        try:
            proc.wait(timeout=2)
        except Exception:
            pass

    thread = threading.Thread(target=watch, name='sync_suspend_watch', daemon=True)
    thread.start()

    def stop():
        holder['stopped'] = True
        proc = holder.get('proc')
        if proc and proc.poll() is None:
            try:
                proc.terminate()
            except Exception:
                pass

    return stop


async def run_sync_once(
    mode: str = 'insecure',
    timeout: float = 20.0,
    key_path: str = DEFAULT_KEY_PATH,
    keys_file: str = DEFAULT_KEYS_FILE,
    counter_file: str = DEFAULT_COUNTER_FILE,
    test_kb: int = 100,
    psm: int = DEFAULT_PSM,
    stats_json_path: Optional[str] = None,
    process_start_t: Optional[float] = None,
    tx_chunk: int = 4096,
    tx_mps_cap: int = 0,
    tx_drain_each: bool = False,
    tx_max_inflight: int = 0,
    optimize_link: bool = False,
    debug_log_path: Optional[str] = None,
    conn_interval_max: float = 7.5,
    mailbox: bool = False,
    mailbox_dir: str = DEFAULT_MAILBOX_DIR,
    arm_path: Optional[str] = None,
    arm_timeout: float = 60.0,
) -> int:
    """Standalone one-shot mode: cooperatively pause achar.sh, open /dev/stpbt, run one sync window, release radio.

    With arm_path, stop short of advertising until something writes to that
    FIFO, and leave quietly after arm_timeout if nothing does.
    """
    if process_start_t is None:
        process_start_t = time.monotonic()

    debug_handler = None
    bumble_host_logger = None
    orig_host_level = None
    orig_host_propagate = None
    if debug_log_path or os.environ.get('KINDLE_HID_DEBUG') == 'hci':
        target_log = debug_log_path or '/tmp/kindle_sync_bumble_debug.log'
        try:
            os.makedirs(os.path.dirname(target_log) or '.', exist_ok=True)
            bumble_host_logger = logging.getLogger('bumble.host')
            orig_host_level = bumble_host_logger.level
            orig_host_propagate = bumble_host_logger.propagate
            debug_handler = logging.FileHandler(target_log, mode='w', encoding='utf-8')
            debug_handler.setLevel(logging.DEBUG)
            debug_handler.setFormatter(logging.Formatter('%(asctime)s.%(msecs)03d %(levelname)s %(name)s: %(message)s', datefmt='%H:%M:%S'))
            bumble_host_logger.setLevel(logging.DEBUG)
            bumble_host_logger.addHandler(debug_handler)
            bumble_host_logger.propagate = False
        except OSError as e:
            log.warning(f'[SyncBLE] Could not open debug log {target_log}: {e}')
            debug_handler = None

    loop = asyncio.get_running_loop()
    stop_event = asyncio.Event()

    def on_sig():
        stop_event.set()

    for sig in (signal.SIGTERM, signal.SIGINT):
        try:
            loop.add_signal_handler(sig, on_sig)
        except NotImplementedError:
            pass

    stop_watcher = _start_suspend_watcher(loop, stop_event)
    transport = None
    created_pausa = False
    published = False
    triggered = arm_path is None
    stats = {'ok': False, 'error': 'init_failed', 'mode': mode, 'timestamp': int(time.time())}
    try:
        acquired, created_pausa = acquire_achar_pause()
        if not acquired:
            stats['error'] = 'radio_busy'
            stats.update(read_memory_kb())
            log.warning('[SyncBLE] Radio busy after cooperative pause; aborting without signaling holders')
        else:
            if mode == 'secure':
                os.makedirs(os.path.dirname(keys_file), exist_ok=True)
                keystore = JsonKeyStore(namespace=None, filename=keys_file)
            else:
                # 7B (insecure): never persist LE keys or load peer IRKs into MediaTek resolving list.
                keystore = None

            def configure(device):
                device.classic_enabled = False
                device.le_enabled = True
                device.discoverable = False
                device.connectable = True
                device.keystore = keystore
                device.pairing_config_factory = lambda _c=None: create_sync_pairing_config(
                    _c, bonding=(mode == 'secure')
                )
                if mode == 'insecure':
                    device.disable_address_resolution_offload = True

            prepare_bt()
            transport, device = await open_radio(configure)
            if arm_path:
                log.info(f'[SyncBLE] Armed on {arm_path} for {arm_timeout:.0f}s')
                triggered = await wait_trigger(arm_path, arm_timeout, stop_event)
                if not triggered:
                    return EXIT_ARM_EXPIRED
                process_start_t = time.monotonic()

            def publish(result):
                nonlocal published
                result['window_ms'] = round((time.monotonic() - process_start_t) * 1000, 1)
                if stats_json_path:
                    write_stats(stats_json_path, result)
                    published = True

            stats = await run_on_device(
                device,
                key_path=key_path,
                mode=mode,
                timeout=timeout,
                test_kb=test_kb,
                psm=psm,
                stop_event=stop_event,
                process_start_t=process_start_t,
                counter_file=counter_file,
                tx_chunk=tx_chunk,
                tx_mps_cap=tx_mps_cap,
                tx_drain_each=tx_drain_each,
                tx_max_inflight=tx_max_inflight,
                optimize_link=optimize_link,
                conn_interval_max=conn_interval_max,
                mailbox=mailbox,
                mailbox_dir=mailbox_dir,
                on_exchanged=publish,
            )
    except Exception as e:
        stats['error'] = errstr(e)
        stats.update(read_memory_kb())
        log.error(f'[SyncBLE] Fatal: {stats["error"]}')
    finally:
        stop_watcher()
        if transport is not None:
            try:
                await asyncio.wait_for(transport.close(), timeout=3.0)
            except Exception as e:
                log.warning(f'[SyncBLE] Transport close error: {errstr(e)}')
            chip().on_transport_close()
        release_achar_pause(created_pausa)
        if debug_handler is not None and bumble_host_logger is not None:
            try:
                bumble_host_logger.removeHandler(debug_handler)
                debug_handler.close()
                if orig_host_level is not None:
                    bumble_host_logger.setLevel(orig_host_level)
                if orig_host_propagate is not None:
                    bumble_host_logger.propagate = orig_host_propagate
            except Exception:
                pass

    # Nobody is reading a result before the trigger.
    if stats_json_path and triggered and not published:
        write_stats(stats_json_path, stats)
    print(json.dumps(stats, sort_keys=True), flush=True)
    return 0 if stats.get('ok') else 1
