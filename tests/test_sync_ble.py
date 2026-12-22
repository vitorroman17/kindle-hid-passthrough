import hashlib
import hmac
import os
import struct
import sys
import types
import tempfile
from pathlib import Path
from unittest import mock

import pytest

PKG_DIR = Path(__file__).parent.parent / 'kindle_hid_passthrough'
sys.path.insert(0, str(PKG_DIR))


def _ensure_bumble_stubs():
    """Allow unit tests to run without bumble installed on the host."""
    if 'bumble' in sys.modules:
        return
    bumble = types.ModuleType('bumble')
    core = types.ModuleType('bumble.core')
    hci = types.ModuleType('bumble.hci')
    keys = types.ModuleType('bumble.keys')
    l2cap = types.ModuleType('bumble.l2cap')
    pairing = types.ModuleType('bumble.pairing')
    transport_mod = types.ModuleType('bumble.transport')
    transport_common = types.ModuleType('bumble.transport.common')
    device_mod = types.ModuleType('bumble.device')

    class _Dummy:
        ANY = b'\x00' * 6
        NO_OUTPUT_NO_INPUT = 3
        PUBLIC = 0
        UNDIRECTED_CONNECTABLE_SCANNABLE = 0
        def __init__(self, *a, **kw):
            self.args = a
            self.kwargs = kw

    core.BT_LE_TRANSPORT = 1
    hci.Address = _Dummy
    hci.OwnAddressType = _Dummy
    hci.Phy = types.SimpleNamespace(LE_1M=1, LE_2M=2, LE_CODED=3)
    hci.Role = types.SimpleNamespace(CENTRAL=0, PERIPHERAL=1)
    hci.HCI_AclDataPacket = _Dummy
    hci.HCI_LE_READ_MAXIMUM_DATA_LENGTH_COMMAND = 0x202F
    hci.HCI_LE_READ_SUGGESTED_DEFAULT_DATA_LENGTH_COMMAND = 0x2023
    hci.HCI_LE_SET_DATA_LENGTH_COMMAND = 0x2022
    hci.HCI_LE_WRITE_SUGGESTED_DEFAULT_DATA_LENGTH_COMMAND = 0x2024
    hci.HCI_LE_Read_Maximum_Data_Length_Command = _Dummy
    hci.HCI_LE_Read_Suggested_Default_Data_Length_Command = _Dummy
    hci.HCI_LE_ADD_DEVICE_TO_RESOLVING_LIST_COMMAND = 0
    hci.HCI_Read_BD_ADDR_Command = _Dummy
    hci.LeFeatureMask = types.SimpleNamespace(LL_PRIVACY=0)
    keys.JsonKeyStore = _Dummy
    l2cap.LeCreditBasedChannelSpec = _Dummy
    pairing.PairingConfig = _Dummy
    pairing.PairingDelegate = _Dummy
    transport_mod.__path__ = []
    transport_mod.open_transport = None
    transport_common.StreamPacketSink = _Dummy
    transport_common.StreamPacketSource = _Dummy
    transport_common.Transport = _Dummy
    device_mod.Device = _Dummy
    device_mod.AdvertisingType = _Dummy

    sys.modules['bumble'] = bumble
    sys.modules['bumble.core'] = core
    sys.modules['bumble.hci'] = hci
    sys.modules['bumble.keys'] = keys
    sys.modules['bumble.l2cap'] = l2cap
    sys.modules['bumble.pairing'] = pairing
    sys.modules['bumble.transport'] = transport_mod
    sys.modules['bumble.transport.common'] = transport_common
    sys.modules['bumble.device'] = device_mod


_ensure_bumble_stubs()

import bt_mtk
import config as daemon_config
import sync_ble

TEST_KEY = bytes.fromhex('00112233445566778899aabbccddeeff00112233445566778899aabbccddeeff')


def test_build_sync_adv_data_format_and_hmac():
    ad = sync_ble.build_sync_adv_data(TEST_KEY, psm=0x0080, flags=0x01, counter=1700000000)
    assert len(ad) == 26
    assert len(ad) <= 31
    assert ad[:3] == b'\x02\x01\x06'
    assert ad[3:7] == b'\x16\xff\xff\xff'
    mfg = ad[7:]
    assert len(mfg) == 19
    assert mfg[:4] == b'\x56\x52\x01\x20'
    cnt = mfg[4:8]
    mac = mfg[8:16]
    psm = mfg[16:18]
    flags = mfg[18:19]
    assert struct.unpack('>I', cnt)[0] == 1700000000
    assert struct.unpack('>H', psm)[0] == 0x0080
    assert flags == b'\x01'
    expected_mac = hmac.new(TEST_KEY, b'\x01\x20' + cnt + psm + flags, hashlib.sha256).digest()[:8]
    assert mac == expected_mac


def test_hello_roundtrip_and_rejections():
    seen = set()
    nonce = os.urandom(8)
    raw = sync_ble.build_hello(TEST_KEY, flags=0x01, nonce=nonce, timestamp=1700000000)
    assert len(raw) == 32
    parsed = sync_ble.parse_hello(raw, TEST_KEY, seen_nonces=seen, now=1700000010)
    assert parsed['nonce'] == nonce
    assert parsed['flags'] == 0x01
    assert parsed['timestamp'] == 1700000000
    assert parsed['clock_diff_s'] == -10

    # Replay must fail
    with pytest.raises(ValueError, match='replay'):
        sync_ble.parse_hello(raw, TEST_KEY, seen_nonces=seen, now=1700000010)

    # Large clock drift (> 10 min) MUST be accepted and diff reported
    drifted = sync_ble.parse_hello(raw, TEST_KEY, seen_nonces=set(), now=1700000000 - 7200)
    assert drifted['clock_diff_s'] == 7200

    # Bad MAC must fail
    tampered = bytearray(raw)
    tampered[-1] ^= 0xFF
    with pytest.raises(ValueError, match='HMAC'):
        sync_ble.parse_hello(bytes(tampered), TEST_KEY, seen_nonces=set(), now=1700000010)


def test_next_sync_counter_monotonic_and_persisted():
    with tempfile.TemporaryDirectory() as td:
        cf = os.path.join(td, 'ble_sync_counter')
        # Missing file seeds from now
        assert sync_ble.next_sync_counter(cf, now=1797796515) == 1797796515
        assert sync_ble.next_sync_counter(cf, now=1797796515) == 1797796516
        assert sync_ble.next_sync_counter(cf, now=1000) == 1797796517
        with open(cf, 'r', encoding='utf-8') as f:
            assert f.read().strip() == '1797796517'

        # Corrupt / unreadable file re-seeds from now
        with open(cf, 'w', encoding='utf-8') as f:
            f.write('lixo\n')
        assert sync_ble.next_sync_counter(cf, now=1797797000) == 1797797000

        # Empty file re-seeds from now
        with open(cf, 'w', encoding='utf-8') as f:
            f.write('')
        assert sync_ble.next_sync_counter(cf, now=1797797050) == 1797797050


def test_acquire_and_release_achar_pause():
    with tempfile.TemporaryDirectory() as td:
        pausa = os.path.join(td, 'achar_pausa')
        achar_sh = os.path.join(td, 'achar.sh')
        with open(achar_sh, 'w', encoding='utf-8') as f:
            f.write('#!/bin/sh\n')

        # (i) creates pausa, waits until vazio == 0, removes on release
        checks = iter([1, 0])
        def fake_run(_cmd, **_kw):
            assert os.path.exists(pausa)
            return types.SimpleNamespace(returncode=next(checks))

        with mock.patch.object(sync_ble.subprocess, 'run', side_effect=fake_run), \
                mock.patch.object(sync_ble.time, 'sleep'):
            acquired, created = sync_ble.acquire_achar_pause(pausa, achar_sh, wait_s=3.0)
        assert acquired is True and created is True
        assert os.path.exists(pausa)
        sync_ble.release_achar_pause(created, pausa)
        assert not os.path.exists(pausa)

        # (ii) radio stays busy -> returns False, cleans up pausa
        def always_busy(_cmd, **_kw):
            return types.SimpleNamespace(returncode=2)

        with mock.patch.object(sync_ble.subprocess, 'run', side_effect=always_busy), \
                mock.patch.object(sync_ble.time, 'sleep'):
            acquired, created = sync_ble.acquire_achar_pause(pausa, achar_sh, wait_s=0.0)
        assert acquired is False and created is False
        assert not os.path.exists(pausa)

        # (iii) pre-existing pausa is NOT removed on release
        with open(pausa, 'w', encoding='utf-8'):
            pass
        def free_now(_cmd, **_kw):
            return types.SimpleNamespace(returncode=0)

        with mock.patch.object(sync_ble.subprocess, 'run', side_effect=free_now):
            acquired, created = sync_ble.acquire_achar_pause(pausa, achar_sh, wait_s=1.0)
        assert acquired is True and created is False
        sync_ble.release_achar_pause(created, pausa)
        assert os.path.exists(pausa)


def test_config_sync_ble_enabled_flag():
    with tempfile.TemporaryDirectory() as td:
        cfg = daemon_config.Config()
        try:
            with mock.patch.dict(os.environ, {'KINDLE_HID_BASE': td}, clear=False):
                os.environ.pop('KINDLE_HID_SYNC_BLE', None)
                cfg._load()
                assert cfg.sync_ble_enabled is False

            with mock.patch.dict(os.environ, {'KINDLE_HID_BASE': td, 'KINDLE_HID_SYNC_BLE': '1'}, clear=False):
                cfg._load()
                assert cfg.sync_ble_enabled is True
        finally:
            cfg._load()


def test_frame_100kb_roundtrip_and_tamper():
    peer_nonce = os.urandom(8)
    payload = os.urandom(100 * 1024)
    frame = sync_ble.encode_frame(TEST_KEY, peer_nonce, sync_ble.FRAME_TYPE_TEST, payload)
    ftype, length = struct.unpack('>BI', frame[:5])
    assert ftype == sync_ble.FRAME_TYPE_TEST
    assert length == len(payload)
    body = frame[5:5 + length]
    mac = frame[5 + length:]
    assert len(mac) == 16
    sync_ble.verify_frame(TEST_KEY, peer_nonce, ftype, body, mac)

    with pytest.raises(ValueError, match='HMAC'):
        sync_ble.verify_frame(TEST_KEY, os.urandom(8), ftype, body, mac)


def test_mtk_chip_wmt_enable_disable_when_off():
    calls = []

    def fake_run(cmd, **kwargs):
        calls.append(cmd)
        if cmd == [bt_mtk.WMT_CLI, 'status']:
            return types.SimpleNamespace(returncode=0, stdout='Bluetooth: off\nWi-Fi: on\n')
        return types.SimpleNamespace(returncode=0, stdout='')

    chip = bt_mtk.MtkChip(None)
    with mock.patch.object(bt_mtk.os.path, 'exists', return_value=True), \
            mock.patch.object(bt_mtk.subprocess, 'run', side_effect=fake_run):
        chip.pre_open()
        chip.on_transport_close()
        chip.power_off()  # idempotent second call must not disable again

    assert calls == [
        [bt_mtk.WMT_CLI, 'status'],
        [bt_mtk.WMT_CLI, 'bluetooth', 'enable'],
        [bt_mtk.WMT_CLI, 'bluetooth', 'disable'],
    ]


def test_mtk_chip_does_not_disable_if_already_on():
    calls = []

    def fake_run(cmd, **kwargs):
        calls.append(cmd)
        if cmd == [bt_mtk.WMT_CLI, 'status']:
            return types.SimpleNamespace(returncode=0, stdout='Bluetooth: on\nWi-Fi: on\n')
        return types.SimpleNamespace(returncode=0, stdout='')

    chip = bt_mtk.MtkChip(None)
    with mock.patch.object(bt_mtk.os.path, 'exists', return_value=True), \
            mock.patch.object(bt_mtk.subprocess, 'run', side_effect=fake_run):
        chip.pre_open()
        chip.on_transport_close()

    assert calls == [[bt_mtk.WMT_CLI, 'status']]


def test_acl_queue_snapshot_and_drain():
    import asyncio

    class FakeState:
        def __init__(self, in_flight=0):
            self.in_flight = in_flight
            self.drained = asyncio.Event()
            if in_flight == 0:
                self.drained.set()

    class FakeQueue:
        def __init__(self):
            self.max_packet_size = 251
            self.max_in_flight = 8
            self._in_flight = 2
            self.queued = 3
            self.completed = 1
            self._packets = [('p1', 10), ('p2', 99)]
            self._connection_state = {10: FakeState(in_flight=1)}

        async def drain(self, handle):
            state = self._connection_state.get(handle)
            if state is None:
                raise ValueError('no such connection')
            await state.drained.wait()

    class FakeHost:
        def __init__(self, q):
            self.acl_packet_queue = q

        def get_data_packet_queue(self, handle):
            return self.acl_packet_queue if handle == 10 else None

    q = FakeQueue()
    # Mirror Bumble 0.0.226: device.Connection exposes .device.host, NOT .acl_packet_queue
    conn = types.SimpleNamespace(
        handle=10,
        device=types.SimpleNamespace(host=FakeHost(q)),
        is_disconnected=False,
    )
    snap = sync_ble._acl_queue_snapshot(conn)
    assert snap == {
        'handle': 10,
        'max_packet_size': 251,
        'max_in_flight': 8,
        'global_in_flight': 2,
        'in_flight': 1,
        'queued': 3,
        'completed': 1,
        'pending': 1,
        'shared_with_classic': True,
    }

    # Simulate Event.set()/clear() race: first drain wakes while pending is still 1
    async def run():
        async def completer():
            await asyncio.sleep(0.01)
            q._connection_state[10].in_flight = 0
            q._connection_state[10].drained.set()
            await asyncio.sleep(0.03)
            q._packets = [('p2', 99)]
            q.completed = 3

        task = asyncio.create_task(completer())
        await sync_ble._drain_acl_queue(conn, timeout=2.0)
        await task

    asyncio.run(run())
    snap2 = sync_ble._acl_queue_snapshot(conn)
    assert snap2['in_flight'] == 0 and snap2['pending'] == 0


def test_write_chunked_drain_each():
    import asyncio

    events = []

    class FakeChannel:
        def write(self, data):
            events.append(('w', len(data)))

        async def drain(self):
            events.append(('cd', 0))

    class FakeQueue:
        def __init__(self):
            self._packets = []
            self._connection_state = {}

        async def drain(self, handle):
            events.append(('ad', handle))

    conn = types.SimpleNamespace(handle=1, acl_packet_queue=FakeQueue(), is_disconnected=False)
    asyncio.run(sync_ble._write_chunked(FakeChannel(), b'x' * 2500, chunk_size=1024, conn=conn, drain_each=True))
    assert events == [
        ('w', 1024), ('cd', 0),
        ('w', 1024), ('cd', 0),
        ('w', 452), ('cd', 0),
        ('cd', 0),
    ]


def test_optimize_le_link_best_effort():
    import asyncio

    calls = []

    class FakeConn:
        async def set_data_length(self, octets, tx_time):
            calls.append(('dle', octets, tx_time))

        async def set_phy(self, tx_phys=None, rx_phys=None):
            calls.append(('phy', tx_phys, rx_phys))
            raise RuntimeError('unsupported')

        async def update_parameters(self, cmin, cmax, lat, timeout, use_l2cap=False):
            calls.append(('upd', cmin, cmax, lat, timeout, use_l2cap))
            raise RuntimeError('rejected')

    stats = {}
    asyncio.run(sync_ble._optimize_le_link(FakeConn(), stats))
    assert calls == [
        ('dle', 251, 2120),
        ('phy', [2], [2]),
        ('upd', 7.5, 7.5, 0, 5000.0, True),
    ]
    assert stats['dle_set'] == 'ok'
    assert 'unsupported' in stats['phy_set']
    assert 'rejected' in stats['conn_param_req']


def test_session_attaches_reader_before_optimize_link():
    import asyncio

    order = []

    class FakeConn:
        peer_address = 'AA:BB:CC:DD:EE:FF'
        is_encrypted = False
        is_disconnected = False
        handle = 1

    class FakeChannel:
        def __init__(self):
            self.connection = FakeConn()
            self.peer_mtu = 65535
            self.peer_mps = 251
            self.credits = 65535
            self.sink = None
            self.out_queue = []
            self.out_sdu = None

        def on(self, _evt, _cb):
            pass

        def write(self, _data):
            pass

        async def drain(self):
            pass

    ch = FakeChannel()
    peer_nonce = os.urandom(8)
    peer_hello = sync_ble.build_hello(TEST_KEY, 0x01, peer_nonce, timestamp=1700000000)

    async def fake_optimize(_conn, _stats, **_kwargs):
        # Sink must already be attached before _optimize_le_link runs!
        assert ch.sink is not None
        order.append('optimize_with_sink')
        ch.sink(peer_hello)

    stats = {}

    # Full run with 0-byte test frame + ACK injected right after HELLO
    async def run_full():
        orig_write = ch.write

        def fake_write(data):
            orig_write(data)
            # After Kindle sends HELLO (32B), peer sends 0-byte frame header+mac
            if len(data) == 32:
                frame = sync_ble.encode_frame(TEST_KEY, b'\x00' * 8, sync_ble.FRAME_TYPE_TEST, b'')
                ch.sink(frame)

        ch.write = fake_write
        # Patch os.urandom to deterministic nonce and intercept read_exact for ACK
        with mock.patch.object(sync_ble, '_optimize_le_link', side_effect=fake_optimize), \
                mock.patch.object(sync_ble.os, 'urandom', return_value=b'\x00' * 8):
            orig_read = sync_ble._ChannelReader.read_exact

            async def fake_read(self, n, timeout=15.0):
                if n == 1:
                    return sync_ble.ACK_BYTE
                return await orig_read(self, n, timeout=timeout)

            with mock.patch.object(sync_ble._ChannelReader, 'read_exact', fake_read):
                await sync_ble._handle_sync_session(
                    ch, TEST_KEY, 'insecure', 0x01, 0, set(), 0.0, 0.0, stats, optimize_link=True
                )

    asyncio.run(run_full())
    assert order == ['optimize_with_sink']
    assert stats['ok'] is True


def test_mailbox_collect_deliver_and_safety():
    import json
    with tempfile.TemporaryDirectory() as tmp:
        outbox = Path(tmp) / 'saida'
        outbox.mkdir()
        (outbox / 'pos_kindle.json').write_text('{"v":1,"items":[{"md5":"abc"}]}', encoding='utf-8')
        (outbox / '.ignored.tmp').write_text('partial', encoding='utf-8')
        (outbox / 'notes.txt').write_text('skip', encoding='utf-8')

        envelope, paths = sync_ble.collect_mailbox_outbox(tmp)
        assert [Path(p).name for p in paths] == ['pos_kindle.json']
        decoded = json.loads(envelope.decode('utf-8'))
        assert decoded == {'v': 1, 'files': [{'name': 'pos_kindle.json', 'content': '{"v":1,"items":[{"md5":"abc"}]}'}]}

        written = sync_ble.deliver_mailbox_inbox(tmp, envelope)
        assert written == ['pos_kindle.json']
        assert (Path(tmp) / 'entrada' / 'pos_kindle.json').read_text(encoding='utf-8') == '{"v":1,"items":[{"md5":"abc"}]}'

        bad_env = json.dumps({'v': 1, 'files': [{'name': '../evil.json', 'content': '{}'}]}).encode('utf-8')
        with pytest.raises(ValueError, match='unsafe'):
            sync_ble.deliver_mailbox_inbox(tmp, bad_env)

        assert sync_ble.clear_sent_outbox(paths) == 1
        assert not (outbox / 'pos_kindle.json').exists()
        assert (outbox / '.ignored.tmp').exists()


def test_mailbox_session_roundtrip_and_no_clear_without_ack():
    import asyncio
    import json

    class FakeConn:
        peer_address = 'AA:BB:CC:DD:EE:FF'
        is_encrypted = False
        parameters = None
        data_length = None
        phy = None
        handle = 1

        def on(self, _evt, _cb):
            pass

        def remove_listener(self, _evt, _cb):
            pass

    class FakeChannel:
        peer_mtu = 4096
        peer_mps = 247
        credits = 32
        out_queue = []
        out_sdu = b''
        connection = FakeConn()

        def __init__(self):
            self.sink = None
            self.written = []

        def on(self, _evt, _cb):
            pass

        def write(self, data):
            self.written.append(bytes(data))

        async def drain(self):
            pass

    with tempfile.TemporaryDirectory() as tmp:
        outbox = Path(tmp) / 'saida'
        outbox.mkdir()
        (outbox / 'pos_kindle.json').write_text('{"v":1,"src":"kindle"}', encoding='utf-8')

        peer_env = json.dumps({'v': 1, 'files': [{'name': 'pos_s24.json', 'content': '{"v":1,"src":"s24"}'}]}).encode('utf-8')
        peer_nonce = b'\x11' * 8
        my_nonce = b'\x22' * 8
        flags = sync_ble.FLAG_INSECURE | sync_ble.FLAG_MAILBOX
        peer_hello = sync_ble.build_hello(TEST_KEY, flags, peer_nonce, timestamp=1700000000)
        peer_frame = sync_ble.encode_frame(TEST_KEY, my_nonce, sync_ble.FRAME_TYPE_MAILBOX, peer_env)

        async def run_case(ack_byte):
            ch = FakeChannel()
            stats = {}
            orig_write = ch.write

            def fake_write(data):
                orig_write(data)
                if len(data) == sync_ble.HELLO_LEN:
                    ch.sink(peer_frame)

            ch.write = fake_write

            async def fake_read(self, n, timeout=15.0):
                if n == 1:
                    return ack_byte
                return await orig_read(self, n, timeout=timeout)

            orig_read = sync_ble._ChannelReader.read_exact
            with mock.patch.object(sync_ble, '_optimize_le_link', return_value=None), \
                    mock.patch.object(sync_ble.os, 'urandom', return_value=my_nonce), \
                    mock.patch.object(sync_ble._ChannelReader, 'read_exact', fake_read):
                # Seed HELLO as soon as sink attaches
                orig_init = sync_ble._ChannelReader.__init__

                def seeded_init(self, channel):
                    orig_init(self, channel)
                    channel.sink(peer_hello)

                with mock.patch.object(sync_ble._ChannelReader, '__init__', seeded_init):
                    await sync_ble._handle_sync_session(
                        ch, TEST_KEY, 'insecure', flags, 0, set(), 0.0, 0.0, stats,
                        mailbox=True, mailbox_dir=tmp,
                    )
            return ch, stats

        # Without valid ACK, outbox MUST remain intact
        with pytest.raises(ValueError, match='unexpected ACK'):
            asyncio.run(run_case(b'\x15'))
        assert (outbox / 'pos_kindle.json').exists()

        # With valid ACK, inbox delivered AND outbox cleared
        ch, stats = asyncio.run(run_case(sync_ble.ACK_BYTE))
        assert stats['ok'] is True
        assert stats['rx_file_names'] == ['pos_s24.json']
        assert stats['tx_file_names'] == ['pos_kindle.json']
        assert stats['tx_cleared'] == 1
        assert (Path(tmp) / 'entrada' / 'pos_s24.json').read_text(encoding='utf-8') == '{"v":1,"src":"s24"}'
        assert not (outbox / 'pos_kindle.json').exists()


def test_real_daemon_imports():
    # Ensure daemon modules import cleanly when run without stubs (catches missing stdlib imports like `os`)
    import subprocess
    code = (
        f"import sys; sys.path.insert(0, {str(PKG_DIR)!r}); "
        "import api_server, controller, daemon, host, main, sync_ble, transport"
    )
    res = subprocess.run([sys.executable, '-c', code], capture_output=True, text=True)
    assert res.returncode == 0, res.stderr



def _armed(tmp_path, act, timeout=2.0):
    """Run wait_trigger while act(fifo, stop) plays the other side."""
    import asyncio

    fifo = str(tmp_path / 'arm')

    async def run():
        stop = asyncio.Event()
        task = asyncio.create_task(sync_ble.wait_trigger(fifo, timeout, stop))
        await asyncio.sleep(0.05)
        assert os.path.exists(fifo)
        act(fifo, stop)
        return await task

    fired = asyncio.run(run())
    assert not os.path.exists(fifo)
    return fired


def test_trigger_fires_on_a_write(tmp_path):
    def write(fifo, _stop):
        with open(fifo, 'w', encoding='utf-8') as f:
            f.write('go\n')
    assert _armed(tmp_path, write) is True


def test_trigger_gives_up_on_timeout_and_on_suspend(tmp_path):
    assert _armed(tmp_path, lambda *_: None, timeout=0.2) is False
    assert _armed(tmp_path, lambda _fifo, stop: stop.set()) is False


def test_trigger_replaces_a_stale_fifo(tmp_path):
    os.mkfifo(tmp_path / 'arm')
    test_trigger_fires_on_a_write(tmp_path)


def test_open_radio_waits_only_for_a_busy_device():
    import asyncio
    import errno

    tries = []

    async def busy_twice(_spec, configure=None):
        tries.append(configure)
        if len(tries) < 3:
            raise OSError(errno.EBUSY, 'busy')
        return 'transport', 'device'

    async def missing(_spec, configure=None):
        raise OSError(errno.ENOENT, 'missing')

    async def no_wait(_s):
        pass

    with mock.patch.object(sync_ble.asyncio, 'sleep', no_wait):
        with mock.patch.object(sync_ble, 'create_bumble_device', busy_twice):
            assert asyncio.run(sync_ble.open_radio(None)) == ('transport', 'device')
        assert len(tries) == 3
        with mock.patch.object(sync_ble, 'create_bumble_device', missing), \
                pytest.raises(OSError):
            asyncio.run(sync_ble.open_radio(None))
        with mock.patch.object(sync_ble, 'create_bumble_device', side_effect=OSError(errno.EBUSY, 'busy')), \
                pytest.raises(OSError):
            asyncio.run(sync_ble.open_radio(None, wait_s=0))
