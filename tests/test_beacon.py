import asyncio
import sys
from pathlib import Path

import pytest

pytest.importorskip('bumble')
sys.path.insert(0, str(Path(__file__).parent.parent / 'kindle_hid_passthrough'))

import beacon
from bumble.hci import (
    HCI_LE_Set_Advertising_Data_Command,
    HCI_LE_Set_Advertising_Enable_Command,
    HCI_LE_Set_Advertising_Parameters_Command,
)


class FakeHost:
    def __init__(self):
        self.commands = []

    async def send_command(self, command, check_result=False):
        self.commands.append(command)


class FakeDevice:
    def __init__(self):
        self.host = FakeHost()


def make():
    device = FakeDevice()
    tasks = set()

    def track(task):
        tasks.add(task)
        return task

    return beacon.Beacon(device, track), device.host.commands, tasks


def kinds(commands):
    return [type(c) for c in commands]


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
        b, cmds, _ = make()
        await b.advertise(b'\x02\x01\x04', 1, 100)
        assert b.active
        params = cmds[0]
        assert isinstance(params, HCI_LE_Set_Advertising_Parameters_Command)
        assert params.advertising_type == beacon.ADV_NONCONN_IND
        assert params.own_address_type == beacon.OWN_ADDRESS_PUBLIC
        assert params.advertising_interval_min == 160
        assert isinstance(cmds[1], HCI_LE_Set_Advertising_Data_Command)
        assert cmds[1].advertising_data == b'\x02\x01\x04'
        assert isinstance(cmds[2], HCI_LE_Set_Advertising_Enable_Command)
        assert cmds[2].advertising_enable == 1
        await asyncio.sleep(1.3)
        assert not b.active
        assert isinstance(cmds[-1], HCI_LE_Set_Advertising_Enable_Command)
        assert cmds[-1].advertising_enable == 0

    asyncio.run(run())


def test_second_call_only_updates_data():
    async def run():
        b, cmds, _ = make()
        await b.advertise(b'\x01', 30, 1000)
        n = len(cmds)
        await b.advertise(b'\x02', 30, 1000)
        assert kinds(cmds[n:]) == [HCI_LE_Set_Advertising_Data_Command]
        assert cmds[-1].advertising_data == b'\x02'
        await b.stop()
        assert not b.active
        assert cmds[-1].advertising_enable == 0

    asyncio.run(run())


def test_stop_without_start_is_noop():
    async def run():
        b, cmds, _ = make()
        await b.stop()
        assert cmds == []

    asyncio.run(run())


def test_task_is_tracked_for_host_cleanup():
    async def run():
        b, _, tasks = make()
        await b.advertise(b'\x01', 30, 1000)
        assert len(tasks) == 1
        await b.stop()

    asyncio.run(run())
