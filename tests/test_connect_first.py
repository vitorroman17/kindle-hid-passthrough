"""Tapping Connect on one device must page that device, not start a queue."""

import asyncio
import sys
import types
from pathlib import Path

import pytest

pytest.importorskip('bumble')
sys.path.insert(0, str(Path(__file__).parent.parent / 'kindle_hid_passthrough'))

import controller as controller_module
import host as host_module
from config import Protocol

BUDS = 'A0:AC:69:37:B5:80'
AIRDOTS = 'E8:EC:A3:42:40:0F'


class FakeDevice:
    def __init__(self):
        self.paged = []

    async def connect(self, target, transport=None):
        self.paged.append(str(target).split('/')[0])
        raise RuntimeError('page timeout')


def make_host():
    host_module.DeviceCache = lambda _dir: None
    h = host_module.HIDHost('fake')
    h.device = FakeDevice()
    h._radio_lock = asyncio.Lock()
    h.classic_devices = [types.SimpleNamespace(
        address=a, name=None, protocol=Protocol.CLASSIC_AUDIO) for a in (AIRDOTS, BUDS)]
    h.ble_devices = [types.SimpleNamespace(address='FF:FF:11:89:8F:CD', name=None)]
    return h


def test_requested_device_is_paged_first_and_holds_ble_back():
    async def run():
        h = make_host()
        h.request_first(BUDS)
        seeded = []

        async def seed(missing):
            seeded.append(list(h.device.paged))
            await asyncio.Event().wait()
        h._seed_accept_list = seed
        ble = asyncio.create_task(h._run_ble_accept_list_handler())
        await asyncio.sleep(0.05)
        assert seeded == []
        classic = asyncio.create_task(h._classic_active_connect_loop())
        await asyncio.sleep(0.05)
        assert h.device.paged == [BUDS]
        assert h.is_connecting_or_connected(BUDS)
        await asyncio.sleep(2.2)
        assert h.device.paged == [BUDS, AIRDOTS]
        assert len(seeded) == 1
        assert not h.is_connecting_or_connected(BUDS)
        for t in (ble, classic):
            t.cancel()
    asyncio.run(run())


def test_without_a_request_the_order_is_unchanged():
    async def run():
        h = make_host()
        h.ACTIVE_DELAY = 0
        task = asyncio.create_task(h._classic_active_connect_loop())
        await asyncio.sleep(0.05)
        assert h.device.paged == [AIRDOTS]
        task.cancel()
    asyncio.run(run())


def test_a_connected_headset_stops_the_search_for_others():
    async def run():
        h = make_host()
        keyboard = 'DC:2C:26:DF:AB:DC'
        h.classic_devices.append(types.SimpleNamespace(
            address=keyboard, name=None, protocol=Protocol.CLASSIC))
        assert h._classic_addresses_to_page() == [AIRDOTS, BUDS, keyboard]
        h.sessions[BUDS] = types.SimpleNamespace(protocol=Protocol.CLASSIC_AUDIO)
        assert h._classic_addresses_to_page() == [keyboard]
    asyncio.run(run())


def make_controller(host, monkeypatch):
    calls = []
    c = object.__new__(controller_module.DaemonController)
    c._op_lock = asyncio.Lock()
    c._bt_enabled = True
    c._audio_enabled = False

    async def suspend():
        calls.append('suspend')

    async def resume():
        calls.append('resume')
    c.daemon = types.SimpleNamespace(
        host=host, _suspended=False, suspend=suspend, resume=resume, connect_first=None)
    monkeypatch.setattr(controller_module.config, 'add_device', lambda *a: None)
    return c, calls


def test_repeated_taps_do_not_restart_the_attempt(monkeypatch):
    async def run():
        h = make_host()
        c, calls = make_controller(h, monkeypatch)
        await c._do_connect(BUDS, Protocol.CLASSIC_AUDIO)
        assert calls == ['suspend', 'resume']
        assert c.daemon.connect_first == BUDS
        h.request_first(BUDS)
        await c._do_connect(BUDS, Protocol.CLASSIC_AUDIO)
        assert calls == ['suspend', 'resume']
    asyncio.run(run())


def test_tapping_a_connected_device_keeps_it(monkeypatch):
    async def run():
        h = make_host()
        h.sessions[host_module.normalize_addr(BUDS)] = object()
        c, calls = make_controller(h, monkeypatch)
        await c._do_connect(BUDS, Protocol.CLASSIC_AUDIO)
        assert calls == []
    asyncio.run(run())
