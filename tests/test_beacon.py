import asyncio
import sys
from pathlib import Path

import pytest

pytest.importorskip('bumble')
sys.path.insert(0, str(Path(__file__).parent.parent / 'kindle_hid_passthrough'))

import beacon
from bumble.device import AdvertisingType
from bumble.hci import OwnAddressType


class FakeAdvSet:
    def __init__(self, calls):
        self._calls = calls

    async def set_advertising_data(self, data):
        self._calls.append(('set_data', data))


class FakeDevice:
    def __init__(self):
        self.calls = []
        self.legacy_advertising_set = None

    async def start_advertising(
        self,
        advertising_type,
        own_address_type,
        auto_restart,
        advertising_data,
        advertising_interval_min,
        advertising_interval_max,
    ):
        self.calls.append((
            'start',
            advertising_type,
            own_address_type,
            auto_restart,
            advertising_data,
            advertising_interval_min,
            advertising_interval_max,
        ))
        self.legacy_advertising_set = FakeAdvSet(self.calls)

    async def stop_advertising(self):
        self.calls.append(('stop',))
        self.legacy_advertising_set = None


def make():
    device = FakeDevice()
    tasks = set()

    def track(task):
        tasks.add(task)
        return task

    return beacon.Beacon(device, track), device.calls, tasks


def test_interval_units_clamped():
    assert beacon.interval_units(1000) == 1600
    assert beacon.interval_units(10) == 160            # min 100 ms
    assert beacon.interval_units(99999) == 16384       # max 10.24 s


def test_rejects_bad_data():
    b, _, _ = make()
    with pytest.raises(ValueError):
        asyncio.run(b.advertise(b'', 5))
    with pytest.raises(ValueError):
        asyncio.run(b.advertise(bytes(32), 5))


def test_starts_nonconnectable_and_stops_at_deadline():
    async def run():
        b, calls, _ = make()
        await b.advertise(b'\x02\x01\x04', 1, 10)
        assert b.active
        assert calls[0] == (
            'start',
            AdvertisingType.UNDIRECTED,
            OwnAddressType.PUBLIC,
            False,
            b'\x02\x01\x04',
            100,
            100,
        )
        await asyncio.sleep(1.3)
        assert not b.active
        assert calls[-1] == ('stop',)

    asyncio.run(run())


def test_second_call_only_updates_data():
    async def run():
        b, calls, _ = make()
        await b.advertise(b'\x01', 30, 1000)
        n = len(calls)
        await b.advertise(b'\x02', 30, 1000)
        assert calls[n:] == [('set_data', b'\x02')]
        await b.stop()
        assert not b.active
        assert calls[-1] == ('stop',)

    asyncio.run(run())


def test_stop_without_start_is_noop():
    async def run():
        b, calls, _ = make()
        await b.stop()
        assert calls == []

    asyncio.run(run())


def test_task_is_tracked_for_host_cleanup():
    async def run():
        b, _, tasks = make()
        await b.advertise(b'\x01', 30, 1000)
        assert len(tasks) == 1
        await b.stop()

    asyncio.run(run())
