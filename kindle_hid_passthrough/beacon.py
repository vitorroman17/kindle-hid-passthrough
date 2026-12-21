#!/usr/bin/env python3
"""Broadcast caller-supplied BLE advertising data over the daemon's controller.

While the daemon runs it owns /dev/stpbt, so no other tool can touch the radio.
This lets such a tool (e.g. a phone finder, an "I am here" presence beacon) ask
the daemon to advertise for it instead, with HID devices still connected.

The advertisement is legacy and non-connectable (ADV_NONCONN_IND) from the public
address, so it never interferes with HID connections or with the host's own
scanning. The payload is opaque to the daemon: the caller builds and signs it.
Calling again while active replaces the data and extends the deadline; that is
how a caller keeps a rolling counter fresh. It always stops at the deadline, on
stop(), and when the host shuts down (the task is tracked by the host).
"""

import asyncio

from bumble.device import AdvertisingType
from bumble.hci import OwnAddressType
from logging_utils import errstr, log

ADV_NONCONN_IND = 0x03
OWN_ADDRESS_PUBLIC = 0x00
ALL_CHANNELS = 0x07
MAX_DATA = 31
MAX_SECONDS = 600
MIN_INTERVAL_MS = 100
MAX_INTERVAL_MS = 10240


def interval_units(interval_ms: int) -> int:
    """Clamp and convert an interval in ms to 0.625 ms controller units."""
    ms = max(MIN_INTERVAL_MS, min(MAX_INTERVAL_MS, int(interval_ms)))
    return round(ms / 0.625)


class Beacon:
    def __init__(self, device, track_task):
        self.device = device
        self._track_task = track_task
        self._task = None
        self._deadline = 0.0
        # Start, update and stop share one advertising set: interleaved they
        # remove a set twice or update one that is gone.
        self._lock = asyncio.Lock()

    @property
    def active(self) -> bool:
        return self._task is not None and not self._task.done()

    async def advertise(self, data: bytes, seconds: float, interval_ms: int = 1000):
        if not data or len(data) > MAX_DATA:
            raise ValueError(f"advertising data must be 1..{MAX_DATA} bytes")
        seconds = max(1.0, min(float(seconds), MAX_SECONDS))
        ms = max(MIN_INTERVAL_MS, min(MAX_INTERVAL_MS, int(interval_ms)))
        async with self._lock:
            await self._advertise(data, seconds, ms)

    async def _advertise(self, data: bytes, seconds: float, ms: int):
        loop = asyncio.get_running_loop()
        if self.active:
            adv_set = getattr(self.device, 'legacy_advertising_set', None)
            if adv_set is not None and hasattr(adv_set, 'set_advertising_data'):
                await adv_set.set_advertising_data(data)
            else:
                await self.device.start_advertising(
                    advertising_type=AdvertisingType.UNDIRECTED,
                    own_address_type=OwnAddressType.PUBLIC,
                    auto_restart=False,
                    advertising_data=data,
                    advertising_interval_min=ms,
                    advertising_interval_max=ms,
                )
            self._deadline = loop.time() + seconds
            return
        await self.device.start_advertising(
            advertising_type=AdvertisingType.UNDIRECTED,
            own_address_type=OwnAddressType.PUBLIC,
            auto_restart=False,
            advertising_data=data,
            advertising_interval_min=ms,
            advertising_interval_max=ms,
        )
        self._deadline = loop.time() + seconds
        self._task = self._track_task(asyncio.create_task(self._run()))
        log.info(f"[Beacon] Advertising {len(data)} bytes for {seconds:.0f}s (interval={ms}ms)")

    async def _disable(self):
        try:
            await asyncio.wait_for(self.device.stop_advertising(), timeout=2.0)
            log.info("[Beacon] Stopped")
        except Exception as e:
            log.warning(f"[Beacon] Could not stop advertising: {errstr(e)}")

    async def _run(self):
        loop = asyncio.get_running_loop()
        while True:
            left = self._deadline - loop.time()
            if left > 0:
                await asyncio.sleep(min(left, 1.0))
                continue
            async with self._lock:
                if self._deadline > loop.time():
                    continue  # renewed while we waited for the lock
                self._task = None
                await self._disable()
                return

    async def stop(self):
        # Disabling here, not in a finally of _run: a task cancelled before its
        # first step never runs its finally and would leave the radio advertising.
        # On host shutdown the tracked task is just cancelled; the transport
        # closes with it.
        async with self._lock:
            task = self._task
            if task is None or task.done():
                return
            self._task = None
            task.cancel()
            try:
                await task
            except (asyncio.CancelledError, Exception):
                pass
            await self._disable()
