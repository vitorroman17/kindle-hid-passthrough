import asyncio
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent / 'kindle_hid_passthrough'))

import bridge

KEY = bytes(range(32))


class Pipe:
    """One direction of an in-memory link."""

    def __init__(self):
        self.reader = asyncio.StreamReader()

    async def write(self, data):
        self.reader.feed_data(data)

    async def read_exact(self, n, timeout):
        return await asyncio.wait_for(self.reader.readexactly(n), timeout)


async def linked(kindle_key=KEY, phone_key=KEY):
    up, down = Pipe(), Pipe()
    kindle = bridge.Link(down.read_exact, up.write)
    phone = bridge.Link(up.read_exact, down.write)
    await asyncio.gather(kindle.handshake(kindle_key),
                         phone.handshake(phone_key, bridge.ROLE_PHONE))
    return kindle, phone, up, down


def test_gcm_matches_the_published_vector():
    # NIST GCM test case 2: zero key, zero nonce, one zero block.
    sealed = bridge.Gcm(bytes(16), True).seal(bytes(16), b'')
    assert sealed.hex() == '0388dace60b6a392f328c2b971b2fe78ab6e47d42cec13bdf53a67b21257bddf'
    assert bridge.Gcm(bytes(16), False).open(sealed, b'') == bytes(16)


def test_frames_cross_both_ways():
    async def run():
        kindle, phone, *_ = await linked()
        for i in range(3):
            await kindle.send(bridge.DATA, 7, bytes([i]) * bridge.PIECE)
            assert await phone.receive() == (bridge.DATA, 7, bytes([i]) * bridge.PIECE)
        await phone.send(bridge.FIN, 0xFFFF)
        assert await kindle.receive() == (bridge.FIN, 0xFFFF, b'')
    asyncio.run(run())


def test_a_full_piece_fits_the_channel_mtu():
    async def run():
        kindle, _, up, _ = await linked()
        await kindle.send(bridge.DATA, 1, bytes(bridge.PIECE))
        assert len(up.reader._buffer) == 4096
    asyncio.run(run())


def test_wrong_key_and_reflected_hello_are_refused():
    async def run():
        with pytest.raises(bridge.BridgeError):
            await linked(phone_key=bytes(32))
        loop = Pipe()
        with pytest.raises(bridge.BridgeError):
            await bridge.Link(loop.read_exact, loop.write).handshake(KEY)
    asyncio.run(run())


def test_changed_and_replayed_records_are_refused():
    async def run():
        kindle, phone, up, _ = await linked()
        await kindle.send(bridge.DATA, 1, b'hello')
        record = bytes(up.reader._buffer)
        assert (await phone.receive())[2] == b'hello'
        await up.write(record)
        with pytest.raises(bridge.BridgeError):
            await phone.receive()

        kindle, phone, up, _ = await linked()
        await kindle.send(bridge.DATA, 1, b'hello')
        up.reader._buffer[5] ^= 1
        with pytest.raises(bridge.BridgeError):
            await phone.receive()
    asyncio.run(run())
