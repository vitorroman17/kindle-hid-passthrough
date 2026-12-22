"""The sync window against everything else that wants the same radio."""

import asyncio
import sys
import types
from pathlib import Path

import pytest

pytest.importorskip('bumble')
sys.path.insert(0, str(Path(__file__).parent.parent / 'kindle_hid_passthrough'))

import beacon
import ble
import controller as controller_module
import daemon as daemon_module
import host as host_module
import sync_ble
from bumble.core import BT_LE_TRANSPORT
from bumble.hci import (
    HCI_COMMAND_DISALLOWED_ERROR,
    HCI_Error,
    HCI_LE_Create_Connection_Cancel_Command,
    HCI_LE_Create_Connection_Command,
    Role,
)
from pyee.asyncio import AsyncIOEventEmitter

KEY = '00' * 32


class FakeConnection(AsyncIOEventEmitter):
    def __init__(self, role, address='5A:42:74:58:2B:02'):
        super().__init__()
        self.role = role
        self.transport = BT_LE_TRANSPORT
        self.peer_address = address

    async def disconnect(self):
        self.emit('disconnection', 0)


class FakeDevice(AsyncIOEventEmitter):
    """Records radio commands and fails when two callers interleave."""

    def __init__(self):
        super().__init__()
        self.sent = []
        self.adv = []
        self.legacy_advertising_set = None
        self.busy = False
        self.le_enabled = True

    async def _exclusive(self, name):
        assert not self.busy, f'{name} interleaved with another advertising command'
        self.busy = True
        await asyncio.sleep(0.01)
        self.busy = False
        self.adv.append(name)

    async def send_command(self, command, check_result=False):
        self.sent.append(type(command))

    async def start_advertising(self, **kw):
        await self._exclusive('start')
        self.legacy_advertising_set = object()

    async def stop_advertising(self):
        await self._exclusive('stop')
        self.legacy_advertising_set = None

    def create_l2cap_server(self, spec, handler):
        self.coc_handler = handler
        return types.SimpleNamespace(close=lambda: None)


def ble_host():
    h = ble.BLEMixin()
    h.device = FakeDevice()
    h._radio_lock = asyncio.Lock()
    h._sync_idle = asyncio.Event()
    h._sync_idle.set()
    h._first_page_done = asyncio.Event()
    h._first_page_done.set()
    return h


def make_host():
    host_module.DeviceCache = lambda _dir: None
    h = host_module.HIDHost('fake')
    h.device = FakeDevice()
    h.beacon = beacon.Beacon(h.device, h._track_task)
    h.ready = True
    return h


@pytest.fixture
def key_and_counter(tmp_path, monkeypatch):
    key = tmp_path / 'key.hex'
    key.write_text(KEY)
    monkeypatch.setattr(sync_ble, 'next_sync_counter', lambda *_: 1)

    async def no_caps(_device):
        return {}
    monkeypatch.setattr(sync_ble, '_collect_host_caps', no_caps)
    return str(key)


def test_initiator_ignores_a_peer_that_answers_our_advertising():
    async def run():
        h = ble_host()
        task = asyncio.create_task(h._ble_initiate(0.1))
        await asyncio.sleep(0.02)
        h.device.emit('connection', FakeConnection(Role.PERIPHERAL))
        assert await task is None
        assert h.device.sent[0] is HCI_LE_Create_Connection_Command
        assert HCI_LE_Create_Connection_Cancel_Command in h.device.sent
    asyncio.run(run())


def test_initiator_still_takes_the_link_it_asked_for():
    async def run():
        h = ble_host()
        task = asyncio.create_task(h._ble_initiate(5))
        await asyncio.sleep(0.02)
        connection = FakeConnection(Role.CENTRAL)
        h.device.emit('connection', connection)
        assert await task is connection
        assert HCI_LE_Create_Connection_Cancel_Command not in h.device.sent
    asyncio.run(run())


def test_refused_accept_list_cancels_the_stale_initiating():
    async def run():
        h = ble_host()
        h._ble_missing_addresses = lambda: ['AA']

        async def refuse(_missing):
            raise HCI_Error(HCI_COMMAND_DISALLOWED_ERROR)
        h._seed_accept_list = refuse
        task = asyncio.create_task(h._run_ble_accept_list_handler())
        await asyncio.sleep(0.05)
        task.cancel()
        assert h.device.sent == [HCI_LE_Create_Connection_Cancel_Command]
    asyncio.run(run())


def test_beacon_commands_never_interleave():
    async def run():
        b = beacon.Beacon(FakeDevice(), lambda t: t)
        for _ in range(5):
            await asyncio.gather(b.advertise(b'\x01', 5), b.stop(), b.advertise(b'\x02', 5))
        await b.stop()
        assert not b.active
        assert b.device.legacy_advertising_set is None
    asyncio.run(run())


def test_beacon_and_second_window_yield_to_a_running_window(key_and_counter):
    async def run():
        h = make_host()
        await h.advertise_beacon(b'\x01', 30, 1000)
        window = asyncio.create_task(h.run_sync_window(timeout=0.4, key_path=key_and_counter))
        await asyncio.sleep(0.1)
        assert h.sync_active
        before = list(h.device.adv)
        assert await h.advertise_beacon(b'\x02', 30, 1000) is True
        await h.stop_beacon()
        assert h.device.adv == before
        assert (await h.run_sync_window(key_path=key_and_counter))['error'] == 'locked'
        assert (await window)['error'] == 'timeout'
        assert not h.sync_active
        await h.advertise_beacon(b'\x03', 30, 1000)
        assert h.beacon.active
        await h.beacon.stop()
    asyncio.run(run())


def test_cleanup_ends_the_window_first(key_and_counter):
    async def run():
        h = make_host()
        window = asyncio.create_task(h.run_sync_window(timeout=30, key_path=key_and_counter))
        await asyncio.sleep(0.1)
        await asyncio.wait_for(h.cleanup(), 2)
        assert (await window)['error'] == 'aborted_by_suspend'
        assert h.device.legacy_advertising_set is None
        assert not h.ready
    asyncio.run(run())


def test_window_listens_again_after_losing_the_link(key_and_counter):
    async def run():
        device = FakeDevice()
        window = asyncio.create_task(sync_ble.run_on_device(
            device, key_path=key_and_counter, timeout=0.5))
        await asyncio.sleep(0.05)
        connection = FakeConnection(Role.PERIPHERAL)
        device.emit('connection', connection)
        connection.emit('disconnection', 8)
        assert (await window)['error'] == 'timeout'
        assert device.adv == ['start', 'start', 'stop']
    asyncio.run(run())


def test_window_leaves_hid_links_alone(key_and_counter):
    async def run():
        device = FakeDevice()
        window = asyncio.create_task(sync_ble.run_on_device(
            device, key_path=key_and_counter, timeout=0.2))
        await asyncio.sleep(0.05)
        connection = FakeConnection(Role.CENTRAL)
        dropped = []
        connection.on('disconnection', dropped.append)
        device.emit('connection', connection)
        await window
        assert dropped == []
    asyncio.run(run())


def test_watchdog_waits_for_the_window():
    async def run():
        h = make_host()
        h.media_remote = None
        h._sessions_changed = asyncio.Event()
        h.first_session_timeout = 0.05
        h._sync_idle.clear()
        task = asyncio.create_task(h._session_watchdog())
        await asyncio.sleep(0.15)
        assert not task.done()
        h._sync_idle.set()
        await asyncio.sleep(0.15)
        assert task.done() and task.exception() is not None
    asyncio.run(run())


def make_controller(host, bt_enabled=True):
    c = object.__new__(controller_module.DaemonController)
    c.daemon = types.SimpleNamespace(host=host, _suspended=False)
    c.loop = asyncio.get_running_loop()
    c._bt_enabled = bt_enabled
    return c


def test_sync_waits_for_the_radio_after_a_resume(monkeypatch):
    async def run():
        async def window(**_kw):
            return {'ok': True}
        host = types.SimpleNamespace(ready=False, run_sync_window=window)
        c = make_controller(host)
        asyncio.get_running_loop().call_later(0.2, setattr, host, 'ready', True)
        assert (await c._do_sync_once('insecure', 20, 0, None))['ok']
    asyncio.run(run())


def test_sync_tells_starting_from_stopped(monkeypatch):
    monkeypatch.setattr(controller_module, 'SYNC_READY_TIMEOUT', 0.1)

    async def run():
        res = await make_controller(None)._do_sync_once('insecure', 20, 0, None)
        assert res['error'] == 'Bluetooth starting'
        res = await make_controller(None, bt_enabled=False)._do_sync_once('insecure', 20, 0, None)
        assert res['error'] == 'Bluetooth stopped'
    asyncio.run(run())


def test_transport_rebuilds_back_off_and_reset():
    async def run():
        d = daemon_module.HIDDaemon()
        idle = types.SimpleNamespace(had_session=False, ready=True)
        seen = []
        for _ in range(6):
            d._adjust_first_session_timeout(idle)
            seen.append(d._first_session_timeout)
        assert seen == [120, 240, 480, 960, 960, 960]
        # A host that never opened the radio says nothing about the devices.
        d._adjust_first_session_timeout(types.SimpleNamespace(had_session=False, ready=False))
        assert d._first_session_timeout == 960
        d._adjust_first_session_timeout(types.SimpleNamespace(had_session=True, ready=True))
        assert d._first_session_timeout == 60
    asyncio.run(run())
