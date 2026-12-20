import hashlib
import hmac
import os
import struct
import sys
import types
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
        def __init__(self, *a, **kw):
            self.args = a
            self.kwargs = kw

    hci.Address = _Dummy
    hci.HCI_LE_Set_Advertising_Data_Command = _Dummy
    hci.HCI_LE_Set_Advertising_Enable_Command = _Dummy
    hci.HCI_LE_Set_Advertising_Parameters_Command = _Dummy
    hci.HCI_LE_ADD_DEVICE_TO_RESOLVING_LIST_COMMAND = 0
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

    sys.modules['bumble'] = bumble
    sys.modules['bumble.hci'] = hci
    sys.modules['bumble.keys'] = keys
    sys.modules['bumble.l2cap'] = l2cap
    sys.modules['bumble.pairing'] = pairing
    sys.modules['bumble.transport'] = transport_mod
    sys.modules['bumble.transport.common'] = transport_common
    sys.modules['bumble.device'] = device_mod


_ensure_bumble_stubs()

import bt_mtk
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

    # Replay must fail
    with pytest.raises(ValueError, match='replay'):
        sync_ble.parse_hello(raw, TEST_KEY, seen_nonces=seen, now=1700000010)

    # Out of window must fail
    with pytest.raises(ValueError, match='window'):
        sync_ble.parse_hello(raw, TEST_KEY, seen_nonces=set(), now=1700001000)

    # Bad MAC must fail
    tampered = bytearray(raw)
    tampered[-1] ^= 0xFF
    with pytest.raises(ValueError, match='HMAC'):
        sync_ble.parse_hello(bytes(tampered), TEST_KEY, seen_nonces=set(), now=1700000010)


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
