#!/usr/bin/env python3
"""HTTP proxy on the Kindle whose traffic leaves through the phone over BLE.

Clients connect to 127.0.0.1:PORT. Each connection becomes a stream on one
L2CAP LE channel to the phone, which plugs it into the HTTP proxy it already
runs. The proxy protocol itself crosses untouched, so nothing here parses HTTP.

Wire format, the same both ways:
  HELLO   'VRPT' | ver | role | nonce(16) | HMAC-SHA256(key, all before)[:10]
  RECORD  length(2B BE) | AES-128-GCM(FRAME) | tag(16)
          nonce = record counter (12B BE), AAD = the length bytes
  FRAME   type | stream(2B BE) | payload
Each direction has its own key, derived from the shared key and both nonces, so
neither a replayed HELLO nor a replayed record is of any use.
"""

import asyncio
import ctypes
import hashlib
import hmac
import os
import struct
import time

from logging_utils import errstr, log

PORT = 1056
PSM = 0x0081
TYPE_BRIDGE = 0x21

HELLO_MAGIC = b'VRPT'
HELLO_VERSION = 1
HELLO_LEN = 32
HELLO_MAC_LEN = 10
ROLE_KINDLE = 1
ROLE_PHONE = 2
TAG_LEN = 16
FRAME_HEADER_LEN = 3

OPEN = 1
DATA = 2
FIN = 3
RESET = 4
CREDIT = 5

# One record per SDU: 2 + frame + tag has to fit the 4096 byte MTU.
PIECE = 4096 - 2 - TAG_LEN - FRAME_HEADER_LEN
# Bytes a side may send on a stream before the other one takes them, so a slow
# reader holds back its own stream and not the link.
WINDOW = 64 * 1024
CREDIT_STEP = WINDOW // 4
# ACL packets left in the queue before the next record is encrypted. Deeper
# only adds delay to whatever comes next.
MAX_BACKLOG = 16


class BridgeError(Exception):
    pass


def _load_libcrypto():
    """OpenSSL from our own dist, or the one in the Kindle firmware."""
    here = os.path.dirname(os.path.abspath(__file__))
    for name in (os.path.join(here, 'libcrypto.so.3'), '/usr/lib/libcrypto.so.3',
                 '/usr/lib/libcrypto.so.1.1', 'libcrypto.so.3', 'libcrypto.so.1.1'):
        try:
            lib = ctypes.CDLL(name)
        except OSError:
            continue
        lib.EVP_CIPHER_CTX_new.restype = ctypes.c_void_p
        lib.EVP_aes_128_gcm.restype = ctypes.c_void_p
        ptr, buf, num = ctypes.c_void_p, ctypes.c_char_p, ctypes.c_int
        lib.EVP_CIPHER_CTX_free.argtypes = [ptr]
        lib.EVP_CIPHER_CTX_free.restype = None
        lib.EVP_CIPHER_CTX_ctrl.argtypes = [ptr, num, num, ptr]
        lib.EVP_CipherInit_ex.argtypes = [ptr, ptr, ptr, buf, buf, num]
        lib.EVP_CipherUpdate.argtypes = [ptr, ptr, ptr, buf, num]
        lib.EVP_CipherFinal_ex.argtypes = [ptr, ptr, ptr]
        return lib
    raise BridgeError('no libcrypto')


class Gcm:
    """AES-128-GCM for one direction, with a counter as nonce."""

    GET_TAG = 0x10
    SET_TAG = 0x11
    _lib = None

    def __init__(self, key: bytes, encrypt: bool):
        if Gcm._lib is None:
            Gcm._lib = _load_libcrypto()
        self._encrypt = int(encrypt)
        self._count = 0
        self._ctx = self._lib.EVP_CIPHER_CTX_new()
        self._check(self._lib.EVP_CipherInit_ex(
            self._ctx, self._lib.EVP_aes_128_gcm(), None, key, None, self._encrypt))

    @staticmethod
    def _check(ok):
        if ok != 1:
            raise BridgeError('libcrypto call failed')

    def _start(self, aad: bytes, size: int):
        nonce = self._count.to_bytes(12, 'big')
        self._count += 1
        n = ctypes.c_int()
        self._check(self._lib.EVP_CipherInit_ex(self._ctx, None, None, None, nonce, self._encrypt))
        self._check(self._lib.EVP_CipherUpdate(self._ctx, None, ctypes.byref(n), aad, len(aad)))
        return ctypes.create_string_buffer(size + TAG_LEN), n

    def seal(self, data: bytes, aad: bytes) -> bytes:
        out, n = self._start(aad, len(data))
        self._check(self._lib.EVP_CipherUpdate(self._ctx, out, ctypes.byref(n), data, len(data)))
        self._check(self._lib.EVP_CipherFinal_ex(self._ctx, ctypes.byref(out, n.value), ctypes.byref(n)))
        self._check(self._lib.EVP_CIPHER_CTX_ctrl(
            self._ctx, self.GET_TAG, TAG_LEN, ctypes.byref(out, len(data))))
        return out.raw[:len(data) + TAG_LEN]

    def open(self, sealed: bytes, aad: bytes) -> bytes:
        size = len(sealed) - TAG_LEN
        if size < 0:
            raise BridgeError('short record')
        out, n = self._start(aad, size)
        tag = ctypes.create_string_buffer(sealed[size:], TAG_LEN)
        self._check(self._lib.EVP_CipherUpdate(self._ctx, out, ctypes.byref(n), sealed[:size], size))
        self._check(self._lib.EVP_CIPHER_CTX_ctrl(self._ctx, self.SET_TAG, TAG_LEN, tag))
        if self._lib.EVP_CipherFinal_ex(self._ctx, ctypes.byref(out, n.value), ctypes.byref(n)) != 1:
            raise BridgeError('record failed authentication')
        return out.raw[:size]

    def close(self):
        if self._ctx:
            self._lib.EVP_CIPHER_CTX_free(self._ctx)
            self._ctx = None


def build_hello(key: bytes, role: int, nonce: bytes) -> bytes:
    body = HELLO_MAGIC + bytes([HELLO_VERSION, role]) + nonce
    return body + hmac.new(key, body, hashlib.sha256).digest()[:HELLO_MAC_LEN]


def parse_hello(raw: bytes, key: bytes, role: int) -> bytes:
    body, mac = raw[:-HELLO_MAC_LEN], raw[-HELLO_MAC_LEN:]
    if not hmac.compare_digest(hmac.new(key, body, hashlib.sha256).digest()[:HELLO_MAC_LEN], mac):
        raise BridgeError('HELLO failed authentication')
    if body[:6] != HELLO_MAGIC + bytes([HELLO_VERSION, role]):
        raise BridgeError('unexpected HELLO')
    return body[6:]


def derive(key: bytes, sender: int, kindle_nonce: bytes, phone_nonce: bytes) -> bytes:
    label = b'VRPT key' + bytes([HELLO_VERSION, sender])
    return hmac.new(key, label + kindle_nonce + phone_nonce, hashlib.sha256).digest()[:16]


class Link:
    """Authenticated, encrypted frames over a byte pipe."""

    def __init__(self, read_exact, write):
        self._read_exact = read_exact
        self._write = write
        self._lock = asyncio.Lock()
        self._tx = self._rx = None

    async def handshake(self, key: bytes, role: int = ROLE_KINDLE):
        peer = ROLE_PHONE if role == ROLE_KINDLE else ROLE_KINDLE
        mine = os.urandom(16)
        await self._write(build_hello(key, role, mine))
        theirs = parse_hello(await self._read_exact(HELLO_LEN, 10.0), key, peer)
        nonces = (mine, theirs) if role == ROLE_KINDLE else (theirs, mine)
        self._tx = Gcm(derive(key, role, *nonces), True)
        self._rx = Gcm(derive(key, peer, *nonces), False)

    async def send(self, kind: int, stream: int, payload: bytes = b''):
        frame = struct.pack('>BH', kind, stream) + payload
        size = struct.pack('>H', len(frame) + TAG_LEN)
        # Encrypting and writing under one lock keeps the counters in wire order.
        async with self._lock:
            await self._write(size + self._tx.seal(frame, size))

    async def receive(self):
        size = await self._read_exact(2, None)
        sealed = await self._read_exact(struct.unpack('>H', size)[0], 15.0)
        frame = self._rx.open(sealed, size)
        if len(frame) < FRAME_HEADER_LEN:
            raise BridgeError('short frame')
        kind, stream = struct.unpack('>BH', frame[:FRAME_HEADER_LEN])
        return kind, stream, frame[FRAME_HEADER_LEN:]

    def close(self):
        for side in (self._tx, self._rx):
            if side is not None:
                side.close()
        self._tx = self._rx = None


class Stream:
    def __init__(self, number: int):
        self.number = number
        self.credit = WINDOW
        self.credit_added = asyncio.Event()
        self.incoming = asyncio.Queue()  # bytes, or None at the end
        self.finished = False


class Bridge:
    """The local proxy port, and whatever link currently serves it."""

    def __init__(self, link_timeout: float = 8.0, port: int = PORT, state_file: str = None):
        self.link_timeout = link_timeout
        self.port = port
        self.state_file = state_file
        self.link = None
        self.streams = {}
        self.wanted = asyncio.Event()     # someone needs the link
        self.linked = asyncio.Event()
        self.last_used = time.monotonic()
        self.totals = {'streams': 0, 'down': 0, 'up': 0}
        self._next = 0
        self._server = None

    async def start(self):
        self._server = await asyncio.start_server(self._serve, '127.0.0.1', self.port)

    async def stop(self):
        if self._server is not None:
            self._server.close()
            self._server = None
        self._drop_streams()

    def _show_state(self, up: bool):
        """state_file holds our pid for as long as the phone is linked."""
        if not self.state_file:
            return
        if up:
            tmp = f'{self.state_file}.tmp'
            with open(tmp, 'w', encoding='ascii') as f:
                f.write(f'{os.getpid()}\n')
            os.replace(tmp, self.state_file)
        elif os.path.exists(self.state_file):
            os.unlink(self.state_file)

    @property
    def idle_for(self) -> float:
        return 0.0 if self.streams else time.monotonic() - self.last_used

    async def run_link(self, link: Link):
        """Carry frames until the link breaks. The caller did the handshake."""
        self.link = link
        self.linked.set()
        self._show_state(True)
        try:
            while True:
                await self._dispatch(*await link.receive())
        finally:
            self._show_state(False)
            self.link = None
            self.linked.clear()
            self.last_used = time.monotonic()
            self._drop_streams()

    def _drop_streams(self):
        for s in list(self.streams.values()):
            s.finished = True
            s.incoming.put_nowait(None)
            s.credit_added.set()

    async def _dispatch(self, kind, number, payload):
        s = self.streams.get(number)
        if s is None:
            return
        if kind == DATA:
            s.incoming.put_nowait(payload)
        elif kind == CREDIT:
            s.credit += struct.unpack('>I', payload)[0]
            s.credit_added.set()
        elif kind in (FIN, RESET):
            s.finished = s.finished or kind == RESET
            s.incoming.put_nowait(None)
            s.credit_added.set()

    def _new_stream(self) -> Stream:
        while True:
            self._next = self._next % 0xFFFF + 1
            if self._next not in self.streams:
                break
        s = self.streams[self._next] = Stream(self._next)
        self.totals['streams'] += 1
        return s

    async def _serve(self, reader, writer):
        s = None
        link = None
        try:
            self.last_used = time.monotonic()
            self.wanted.set()
            try:
                await asyncio.wait_for(self.linked.wait(), self.link_timeout)
            except asyncio.TimeoutError:
                writer.write(b'HTTP/1.1 504 No phone in range\r\nContent-Length: 0\r\n'
                             b'Connection: close\r\n\r\n')
                await writer.drain()
                return
            link = self.link
            s = self._new_stream()
            await link.send(OPEN, s.number)
            up = asyncio.create_task(self._upload(link, s, reader))
            try:
                await self._download(link, s, writer)
            finally:
                up.cancel()
                await asyncio.gather(up, return_exceptions=True)
        except (OSError, BridgeError, asyncio.IncompleteReadError) as e:
            log.debug(f'[Bridge] stream ended: {errstr(e)}')
            if s is not None and self.link is link and link is not None:
                try:
                    await link.send(RESET, s.number)
                except Exception as reset_error:
                    log.debug(f'[Bridge] reset not sent: {errstr(reset_error)}')
        finally:
            if s is not None:
                self.streams.pop(s.number, None)
            self.last_used = time.monotonic()
            writer.close()

    async def _upload(self, link, s, reader):
        while True:
            while s.credit <= 0 and not s.finished:
                s.credit_added.clear()
                await s.credit_added.wait()
            if s.finished:
                return
            data = await reader.read(min(PIECE, s.credit))
            if not data:
                await link.send(FIN, s.number)
                return
            s.credit -= len(data)
            self.totals['up'] += len(data)
            await link.send(DATA, s.number, data)

    async def _download(self, link, s, writer):
        owed = 0
        while True:
            data = await s.incoming.get()
            if data is None:
                return
            writer.write(data)
            await writer.drain()
            self.totals['down'] += len(data)
            owed += len(data)
            if owed >= CREDIT_STEP and self.link is link:
                await link.send(CREDIT, s.number, struct.pack('>I', owed))
                owed = 0


# ==================== RADIO ====================

class ChannelPipe:
    """read_exact/write over a Bumble LE credit-based channel."""

    def __init__(self, channel):
        import sync_ble
        self._sync_ble = sync_ble
        self.channel = channel
        self.conn = channel.connection
        self._reader = sync_ble._ChannelReader(channel)
        q = sync_ble._get_acl_queue(self.conn)
        size = getattr(q, 'max_packet_size', 0) or 0
        if size > 4:
            # Keep the L2CAP header and its payload inside one ACL packet.
            channel.peer_mps = min(channel.peer_mps, size - 4)

    async def read_exact(self, n: int, timeout):
        return await self._reader.read_exact(n, timeout=float('inf') if timeout is None else timeout)

    async def write(self, data: bytes):
        if self._reader._closed:
            raise ConnectionError('channel closed')
        self.channel.write(data)
        await self.channel.drain()
        while not self._reader._closed:
            state = self._sync_ble._acl_queue_snapshot(self.conn)
            if not state or state['pending'] <= MAX_BACKLOG:
                return
            await asyncio.sleep(0.005)
        raise ConnectionError('channel closed')


async def serve_on_device(device, bridge: Bridge, key: bytes, counter_file: str,
                          stop_event: asyncio.Event, idle: float = 30.0) -> str:
    """Link the phone right away and again whenever a client needs it.

    Returns why it ended: 'idle', 'stopped' or 'no phone'.
    """
    from bumble.core import BT_LE_TRANSPORT
    from bumble.device import AdvertisingType
    from bumble.hci import OwnAddressType, Role
    from bumble.l2cap import LeCreditBasedChannelSpec

    import sync_ble

    pipes = asyncio.Queue()
    server = device.create_l2cap_server(
        spec=LeCreditBasedChannelSpec(psm=PSM, mtu=4096, mps=247, max_credits=64),
        # The pipe starts listening right here: the phone speaks first.
        handler=lambda channel: pipes.put_nowait(ChannelPipe(channel)))
    conns = []

    def on_connection(conn):
        if (getattr(conn, 'transport', None) == BT_LE_TRANSPORT
                and getattr(conn, 'role', None) == Role.PERIPHERAL):
            conns.append(conn)

    async def advertise():
        counter = sync_ble.next_sync_counter(counter_file)
        await device.start_advertising(
            advertising_type=AdvertisingType.UNDIRECTED_CONNECTABLE_SCANNABLE,
            own_address_type=OwnAddressType.PUBLIC,
            auto_restart=False,
            advertising_data=sync_ble.build_sync_adv_data(
                key, psm=PSM, flags=0, counter=counter, kind=TYPE_BRIDGE),
            advertising_interval_min=100,
            advertising_interval_max=100,
        )

    async def session(pipe):
        t0 = time.monotonic()
        link = Link(pipe.read_exact, pipe.write)
        speedup = asyncio.create_task(sync_ble._optimize_le_link(pipe.conn, {}))
        try:
            await link.handshake(key)
            log.success(f'[Bridge] Phone linked in {(time.monotonic() - t0) * 1000:.0f} ms')
            await bridge.run_link(link)
        finally:
            speedup.cancel()
            link.close()

    async def serve():
        while True:
            await bridge.wanted.wait()
            t0 = time.monotonic()
            await advertise()
            try:
                pipe = await asyncio.wait_for(pipes.get(), bridge.link_timeout)
            except asyncio.TimeoutError:
                log.warning('[Bridge] No phone answered')
                return
            log.info(f'[Bridge] Channel open after {(time.monotonic() - t0) * 1000:.0f} ms')
            try:
                await session(pipe)
            except (ConnectionError, asyncio.TimeoutError, BridgeError) as e:
                log.warning(f'[Bridge] Link ended: {errstr(e)}')
            # A client still waiting asks for the next link right away.
            if not bridge.streams:
                bridge.wanted.clear()

    async def watch_idle():
        while bridge.idle_for < idle:
            await asyncio.sleep(1.0)

    device.on('connection', on_connection)
    bridge.wanted.set()
    tasks = {asyncio.create_task(serve()): 'no phone', asyncio.create_task(watch_idle()): 'idle',
             asyncio.create_task(stop_event.wait()): 'stopped'}
    try:
        done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        first = done.pop()
        first.result()
        return tasks[first]
    finally:
        for t in tasks:
            t.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        device.remove_listener('connection', on_connection)
        server.close()
        if device.is_advertising:
            await device.stop_advertising()
        for conn in conns:
            if not getattr(conn, 'is_disconnected', True):
                try:
                    await asyncio.wait_for(conn.disconnect(), 2.0)
                except Exception as e:
                    log.debug(f'[Bridge] disconnect: {errstr(e)}')


async def run_bridge(key_path: str, counter_file: str, idle: float = 30.0, port: int = PORT,
                     state_file: str = None) -> int:
    """Standalone mode: take the radio, serve until idle, suspended or signalled."""
    import signal

    import sync_ble
    from bt_setup import chip, prepare_bt

    loop = asyncio.get_running_loop()
    stop_event = asyncio.Event()
    for sig in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(sig, stop_event.set)
    key = sync_ble.load_key(key_path)
    Gcm(bytes(16), True).close()  # fail before touching the radio
    stop_watcher = sync_ble._start_suspend_watcher(loop, stop_event)
    transport = None
    paused = False
    bridge = Bridge(port=port, state_file=state_file)
    try:
        acquired, paused = sync_ble.acquire_achar_pause()
        if not acquired:
            log.error('[Bridge] Radio busy')
            return 2

        def configure(device):
            device.classic_enabled = False
            device.le_enabled = True
            device.discoverable = False
            device.connectable = True
            device.keystore = None
            device.disable_address_resolution_offload = True
            device.pairing_config_factory = lambda _c=None: sync_ble.create_sync_pairing_config(
                _c, bonding=False)

        prepare_bt()
        transport, device = await sync_ble.open_radio(configure)
        await bridge.start()
        log.success(f'[Bridge] Proxy on 127.0.0.1:{port}')
        reason = await serve_on_device(device, bridge, key, counter_file, stop_event, idle)
        log.info(f'[Bridge] Ended ({reason}): {bridge.totals}')
        return 0
    finally:
        await bridge.stop()
        stop_watcher()
        if transport is not None:
            try:
                await asyncio.wait_for(transport.close(), 3.0)
            except Exception as e:
                log.warning(f'[Bridge] Transport close: {errstr(e)}')
            chip().on_transport_close()
        sync_ble.release_achar_pause(paused)
