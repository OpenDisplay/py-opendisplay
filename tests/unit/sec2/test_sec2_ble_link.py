"""SEC2 login, claim and recovery through the bundled BLE transport with a fake Bleak client.

The fake client plays the display's link check: it refuses SEC_AUTH and claim START itself when
the negotiated ATT MTU is too small. The host must not decide that on its own.
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from refdevice import ClaimPeer

import opendisplay
from opendisplay.device.channel import SecureChannel
from opendisplay.exceptions import OpenDisplayConnectionError, OpenDisplayTimeoutError
from opendisplay.sec2 import claim, session, wire
from opendisplay.sec2.errors import (
    Sec2DeviceError,
    Sec2Error,
    Sec2FragmentError,
    Sec2KeyRequiredError,
    SecErr,
)
from opendisplay.sec2.keystore import JsonFileKeyStore, PendingClaim, owner_slot
from opendisplay.transport import connection as connection_module
from opendisplay.transport.connection import BLEConnection

ADDRESS = "AA:BB:CC:DD:EE:FF"
KEY = b"k" * 16
HELLO, FINISH = b"\0V\1", b"\0V\2"
START = b"\0Z\x10"
ADVICE = "connection may be too small.*Reconnect and try again, or update the firmware"

BlueZ = type("BleakClientBlueZDBus", (), {"__module__": "bleak.backends.bluezdbus.client"})
Proxy = type("ESPHomeClient", (), {"__module__": "bleak_esphome.backend.client"})
WinRT = type("BleakClientWinRT", (), {"__module__": "bleak.backends.winrt.client"})
CoreBluetooth = type("BleakClientCoreBluetooth", (), {"__module__": "bleak.backends.corebluetooth.client"})


class Link:
    """One adapter and display; each connection gets a fresh fake Bleak client."""

    def __init__(self, peer: ClaimPeer) -> None:
        self.peer = peer
        self.mtu = 247
        self.compact = False
        self.backend: type = BlueZ
        #: Refuse, truncate or drop on the request that starts with this prefix.
        self.fault: tuple[bytes, str] | None = None
        self.writes: list[bytes] = []

    async def establish(self, *, disconnected_callback, **_kwargs) -> FakeBleakClient:
        await self.peer.connect()
        return FakeBleakClient(self, disconnected_callback)

    def transport(self) -> BLEConnection:
        return BLEConnection(ADDRESS, ble_device=MagicMock())

    def sent(self, prefix: bytes) -> int:
        return sum(data.startswith(prefix) for data in self.writes)


class FakeBleakClient:
    """The parts of ``BleakClient`` that ``BLEConnection`` uses."""

    def __init__(self, link: Link, disconnected_callback) -> None:
        self._link, self._dropped = link, disconnected_callback
        self._backend = link.backend()
        if link.backend is BlueZ:
            self._backend._mtu_size = link.mtu
        self.is_connected = True
        self.mtu_size = link.mtu
        self.parts = bytearray()
        self.next_index = 0
        characteristic = SimpleNamespace(properties=["write", "write-without-response", "notify"])
        service = SimpleNamespace(get_characteristic=lambda _uuid: characteristic)
        self.services = SimpleNamespace(get_service=lambda _uuid: service)

    async def start_notify(self, _characteristic, callback) -> None:
        self._notify = callback

    async def stop_notify(self, _characteristic) -> None:
        pass

    async def disconnect(self) -> None:
        if self.is_connected:
            self.is_connected = False
            await self._link.peer.disconnect()
            self._dropped(self)

    async def write_gatt_char(self, _characteristic, data: bytes, response: bool) -> None:
        link, peer = self._link, self._link.peer
        link.writes.append(data)
        handshake = data[:2] in (b"\0V", b"\0Z")
        assert response or not handshake
        ceiling = min(244, self.mtu_size - 3) if self.mtu_size else 20
        chunk = ceiling - 4
        if link.compact and handshake:
            assert len(data) <= ceiling and data[3] & 127 == self.next_index
            self.parts.extend(data[4:])
            if not data[3] & 128:
                assert len(data) > 4
                self.next_index += 1
                return
            self.next_index = 0
            data = data[:3] + b"\x80" + bytes(self.parts)
            self.parts.clear()
            if data.startswith(START):
                assert len(data) == 17 and data[-1] == ceiling
                data = data[:-1]
            elif data.startswith(HELLO):
                assert data[5] == ceiling
        fault = link.fault[1] if link.fault and data.startswith(link.fault[0]) else None
        if fault == "refuse" or (data[:2] == b"\0V" and not link.compact and self.mtu_size < 89):
            self._send(bytes([0xFF, 0x56, data[2], 0x11]))
            return
        if data[:3] == START and not link.compact and self.mtu_size < 104:
            self._send(wire.value(0x5A, 0x91, bytes([9, 0, 0])))
            return
        await peer.write_command(data, response)
        while peer._queue:
            frame = peer._queue.popleft()
            if fault == "drop":
                await self.disconnect()
                return
            if link.compact and handshake and frame[0] == 0:
                for i, offset in enumerate(range(4, len(frame), chunk)):
                    marker = i | (128 if offset + chunk >= len(frame) else 0)
                    self._send(frame[:3] + bytes([marker]) + frame[offset : offset + chunk])
                continue
            self._send(frame[:-1] if fault == "truncate" else frame)

    def _send(self, frame: bytes) -> None:
        self._notify(None, bytearray(frame))


@pytest.fixture
def link(monkeypatch):
    link = Link(ClaimPeer())
    monkeypatch.setattr(connection_module, "establish_connection", link.establish)
    return link


@pytest.fixture
def store(tmp_path):
    return JsonFileKeyStore(tmp_path / "keys.json")


def candidate(link: Link, n: int, key: bytes) -> PendingClaim:
    return PendingClaim(link.peer.uid, bytes([n]) * 28, key)


async def login(link: Link, store: JsonFileKeyStore, **kwargs) -> None:
    async with opendisplay.connect(transport=link.transport(), key_store=store, **kwargs) as dev:
        assert dev.security.sec2_session_open


async def submit_claim(link: Link, store: JsonFileKeyStore) -> None:
    selected = claim.claim_time()
    async with opendisplay.connect(transport=link.transport(), key_store=store, claim_selected_at=selected) as dev:
        flow = await dev.security.claim(selected_at=selected)
        await flow.start()
        assert await flow.submit("004729")
        assert dev.security.sec2_session_open


@pytest.mark.parametrize("backend", [BlueZ, Proxy])
@pytest.mark.parametrize("mtu", [89, 247])
async def test_login(link, store, backend, mtu):
    link.backend, link.mtu, link.peer.k_dev = backend, mtu, KEY
    store.promote(owner_slot(link.peer.uid), KEY, uid=link.peer.uid)

    await login(link, store)

    assert (link.sent(HELLO), link.sent(FINISH)) == (1, 1)
    assert next(frame for frame in link.writes if frame.startswith(HELLO))[5] == mtu - 3


async def test_only_handshake_frame_changes_on_reconnect(link, monkeypatch):
    transport = link.transport()
    for mtu, limit in ((517, 244), (42, 39), (23, 20), (None, 20), (247, 244)):
        link.mtu = mtu
        async with transport:
            assert transport.handshake_frame == limit
            assert transport.max_frame == 244

    async def unavailable():
        raise OSError("No MTU report")

    monkeypatch.setattr(transport, "get_att_mtu", unavailable)
    async with transport:
        assert transport.handshake_frame == 20
        assert transport.max_frame == 244


@pytest.mark.parametrize("mtu", [None, 23, 247])
async def test_handshake_limit_does_not_resize_protected_commands_or_uploads(link, monkeypatch, mtu):
    link.mtu = mtu
    transport = link.transport()
    async with transport:
        channel = SecureChannel(transport)
        channel.session = session.Sec2Session(KEY, KEY)
        assert channel.pipe_data_size(transport.max_frame) == 225
        write = AsyncMock()
        monkeypatch.setattr(transport, "write_command", write)
        payload = bytes(range(32))
        await channel.write(b"\0\x70" + payload)
        write.assert_awaited_once()
        assert session.open_h2d(KEY, write.await_args.args[0]) == payload


@pytest.mark.parametrize("backend", [BlueZ, WinRT, CoreBluetooth, Proxy, object])
@pytest.mark.parametrize("mtu", [104, 247])
async def test_claim_then_login(link, store, backend, mtu):
    link.backend, link.mtu = backend, mtu

    await submit_claim(link, store)

    assert [len(data) for data in link.writes if data[:2] in (b"\0V", b"\0Z")] == [16, 101, 86, 20]
    assert store.confirmed(owner_slot(link.peer.uid)) == link.peer.k_dev
    await login(link, store)


@pytest.mark.parametrize("backend", [BlueZ, Proxy])
@pytest.mark.parametrize("compact", [False, True])
@pytest.mark.parametrize("explicit", [False, True])
async def test_recovery(link, store, backend, explicit, compact):
    if compact:
        link.compact, link.mtu = True, 23
    link.backend = backend
    link.peer.k_dev = KEY
    record = store.stage_claim(candidate(link, 1, KEY))

    await login(link, store, pending_claim=record if explicit else None)

    assert store.confirmed(owner_slot(link.peer.uid)) == KEY and not store.pending_claims(link.peer.uid)


@pytest.mark.parametrize("sub", [1, 2])
async def test_refused_connection_is_not_a_wrong_key(link, store, sub):
    slot = owner_slot(link.peer.uid)
    link.peer.k_dev = KEY
    store.promote(slot, b"w" * 16, uid=link.peer.uid)
    store.add_candidate(slot, KEY, "import")
    before = store.path.read_bytes()
    if sub == 1:
        link.mtu = 88
    else:
        link.fault = (FINISH, "refuse")

    with pytest.raises(Sec2DeviceError, match=ADVICE) as caught:
        await login(link, store)

    assert caught.value.err is SecErr.UNSUPPORTED and not isinstance(caught.value, Sec2KeyRequiredError)
    assert link.sent(HELLO) == 1 and store.path.read_bytes() == before
    link.mtu, link.fault = 247, None
    await login(link, store)
    assert store.confirmed(slot) == KEY


@pytest.mark.parametrize("sub", [1, 2])
async def test_refused_connection_keeps_the_recovery_cursor(link, store, sub):
    link.peer.k_dev = KEY
    for n, key in ((1, b"o" * 16), (2, KEY)):
        store.stage_claim(candidate(link, n, key))
    step = store.recovery_step(link.peer.uid)
    before = store.path.read_bytes()
    if sub == 1:
        link.mtu = 88
    else:
        link.fault = (FINISH, "refuse")

    with pytest.raises(Sec2DeviceError, match=ADVICE):
        await login(link, store)

    assert link.sent(HELLO + b"\0") + link.sent(HELLO + b"\x80") == 1 and store.path.read_bytes() == before
    assert step.key == KEY and store.recovery_step(link.peer.uid) == step  # neither paused nor advanced


async def test_try_next_on_a_refused_connection_skips_only_the_paused_key(link, store):
    link.mtu, link.peer.k_dev = 88, KEY
    records = [store.stage_claim(candidate(link, n, key)) for n, key in ((1, KEY), (2, b"w" * 16))]
    store.pause_recovery(store.recovery_step(link.peer.uid))
    connection = opendisplay.connect(transport=link.transport(), key_store=store)
    connection.select_claim(claim.claim_time(), link.peer.uid, recovery="next")

    with pytest.raises(Sec2DeviceError, match=ADVICE):
        async with connection:
            pytest.fail("refused connection")

    assert store.recovery_step(link.peer.uid).key == KEY
    assert store.pending_claims(link.peer.uid) == records[::-1]


@pytest.mark.parametrize("backend", [BlueZ, Proxy])
async def test_refused_start_keeps_every_key(link, store, backend):
    link.backend, link.mtu = backend, 103
    store.stage_claim(candidate(link, 1, KEY))
    before = store.path.read_bytes()

    # The stored key makes connect() read the status, which an unclaimed display answers normally.
    with pytest.raises(Sec2Error, match=ADVICE):
        await submit_claim(link, store)

    assert link.sent(START) == 1 and not link.peer.events
    assert store.path.read_bytes() == before


@pytest.mark.parametrize("fault", ["refuse", "truncate", "drop"])
@pytest.mark.parametrize("request_", [HELLO, FINISH])
async def test_failed_installing_login(link, store, request_, fault):
    older = store.stage_claim(candidate(link, 1, b"o" * 16))
    link.fault = (request_, fault)
    sent = request_ == FINISH

    with pytest.raises(
        claim.OwnershipUnconfirmed if sent else Sec2Error if fault != "drop" else OpenDisplayConnectionError
    ):
        await submit_claim(link, store)

    pending = store.pending_claims(link.peer.uid)
    assert older in pending and link.sent(FINISH) == int(sent)
    # Without a FINISH the display cannot hold the new key, so only that one is discarded.
    assert len(pending) == 1 + sent
    if sent and fault != "refuse":
        link.fault = None
        await login(link, store)
        assert store.confirmed(owner_slot(link.peer.uid)) == link.peer.k_dev


@pytest.mark.parametrize(("fault", "error"), [("truncate", Sec2FragmentError), ("drop", OpenDisplayConnectionError)])
@pytest.mark.parametrize("request_", [HELLO, FINISH])
@pytest.mark.parametrize("recovery", [False, True])
async def test_broken_reply_keeps_every_key(link, store, request_, fault, error, recovery):
    link.peer.k_dev = KEY
    if recovery:
        store.stage_claim(candidate(link, 1, KEY))
        store.recovery_step(link.peer.uid)
    else:
        store.promote(owner_slot(link.peer.uid), KEY, uid=link.peer.uid)
    before = store.path.read_bytes()
    link.fault = (request_, fault)

    with pytest.raises(error):
        await login(link, store)

    assert link.sent(HELLO + b"\0") + link.sent(HELLO + b"\x80") == 1 and store.path.read_bytes() == before
    link.fault = None
    await login(link, store)


@pytest.mark.parametrize("backend", [BlueZ, WinRT, CoreBluetooth, Proxy, object])
async def test_compact_claim_then_login(link, store, backend):
    link.backend, link.compact, link.mtu = backend, True, 23
    await submit_claim(link, store)
    assert store.confirmed(owner_slot(link.peer.uid)) == link.peer.k_dev
    await login(link, store)
    sizes = [len(data) for data in link.writes if data[:2] in (b"\0V", b"\0Z")]
    assert sizes == [17] + [20] * 6 + [5] + ([20] * 5 + [6, 20]) * 2


@pytest.mark.parametrize("size", [1, 16, 17, 32, 81, 97])
def test_fragment_round_trip(size):
    body = bytes(range(size))
    frames = wire.fragments(90, 144, body, 20)
    assembler = wire.Reassembler(90, {144: size}, 20)
    for frame in frames[:-1]:
        assert assembler.feed(frame) is None
    assert assembler.feed(frames[-1]) == wire.value(90, 144, body)
    with pytest.raises(Sec2FragmentError):
        assembler.feed(frames[-1])


@pytest.mark.parametrize(
    "bad",
    [
        b"",
        b"\0Z\x90\0" + bytes(16),
        b"\0Z\x90\x82x",
        b"\0Z\x91\x81x",
        b"\0Z\x90\x01x",
        b"\0Z\x90\x81xx",
        b"\xffZ\x90\x81x",
    ],
)
def test_bad_fragment_aborts_message(bad):
    assembler = wire.Reassembler(90, {144: 17, 145: 17}, 20)
    assert assembler.feed(b"\0Z\x90\0" + bytes(16)) is None
    with pytest.raises(Sec2FragmentError):
        assembler.feed(bad)
    with pytest.raises(Sec2FragmentError):
        assembler.feed(b"\0Z\x90\x81x")


@pytest.mark.parametrize("mtu", [23, 247])
async def test_unrelated_notifications_during_claim_and_login(link, store, monkeypatch, mtu):
    link.compact, link.mtu = mtu == 23, mtu
    send = FakeBleakClient._send

    def noisy(client, frame):
        if frame[:2] in (b"\0Z", b"\0V"):
            send(client, b"\0T\0\0")
            send(client, b"\xffT\0\1")
        send(client, frame)

    monkeypatch.setattr(FakeBleakClient, "_send", noisy)
    await submit_claim(link, store)
    await login(link, store)


async def test_busy_after_first_hello_write_stops_continuations(link, monkeypatch):
    link.mtu = 23
    write = FakeBleakClient.write_gatt_char

    async def busy(client, characteristic, data, response):
        if data.startswith(HELLO):
            link.writes.append(data)
            client._send(b"\0T\0\0")
            client._send(b"\xffV\1\x0c")
            return
        await write(client, characteristic, data, response)

    monkeypatch.setattr(FakeBleakClient, "write_gatt_char", busy)
    transport = link.transport()
    await transport.connect()
    try:
        with pytest.raises(Sec2DeviceError) as caught:
            await session.authenticate(transport, KEY, link.peer.uid)
    finally:
        await transport.disconnect()
    assert caught.value.err is SecErr.BUSY
    assert link.sent(HELLO) == 1


async def test_unrelated_notifications_do_not_extend_fragment_wait():
    async def read(timeout):
        await asyncio.sleep(0.005)
        return b"\0T\0\0"

    async def write(*args, **kwargs):
        pass

    transport = SimpleNamespace(read_response=read, write_command=write)
    async with asyncio.timeout(1):
        with pytest.raises(OpenDisplayTimeoutError):
            await session.exchange(transport, 86, 1, bytes(82), {1: 81}, frag_max=20, check=None, timeout=lambda: 0.03)


async def test_each_fragment_gets_a_fresh_read_timeout(monkeypatch):
    frames = iter(wire.fragments(86, 1, bytes(81), 20))
    monkeypatch.setattr(session, "TIMEOUT_HANDSHAKE", 0.1)

    async def read(timeout):
        assert timeout == 0.1
        await asyncio.sleep(0.025)
        return next(frames)

    async def write(*args, **kwargs):
        pass

    transport = SimpleNamespace(read_response=read, write_command=write)
    response = await session.exchange(
        transport, 86, 1, bytes(82), {1: 81}, frag_max=20, check=None, timeout=lambda: 0.1
    )
    assert response == wire.value(86, 1, bytes(81))


async def test_compact_renewal_after_claim(link, store):
    link.compact, link.mtu = True, 23
    selected = claim.claim_time()
    async with opendisplay.connect(transport=link.transport(), key_store=store, claim_selected_at=selected) as dev:
        flow = await dev.security.claim(selected_at=selected)
        await flow.start()
        assert await flow.submit("004729")
        await dev.security._channel().renew()
        assert link.sent(HELLO) == 12 and link.sent(FINISH) == 2


@pytest.mark.parametrize("mtu", [None, 24, 42, 88, 89, 99, 103])
async def test_direct_frame_negotiation(link, store, mtu):
    link.backend, link.compact, link.mtu = Proxy, True, mtu
    await submit_claim(link, store)
    limit = mtu - 3 if mtu else 20
    assert link.writes[0].startswith(START) and link.writes[0][-1] == limit
    assert max(map(len, link.writes)) == limit
    assert next(frame for frame in link.writes if frame.startswith(HELLO))[5] == limit
    await login(link, store)


async def test_uneven_writes_with_deterministic_replies(link, store, monkeypatch):
    link.compact, link.mtu = True, 23
    encode = wire.fragments

    def uneven(cmd, sub, body, frag_max):
        sizes = [1] * len(body) + [0] if sub == 2 else [1, 3] + [1] * (len(body) - 4)
        return encode(cmd, sub, body, frag_max, sizes=sizes)

    monkeypatch.setattr(wire, "fragments", uneven)
    await submit_claim(link, store)
    await login(link, store)
    assert link.writes[0][:4] == START + b"\x00" and len(link.writes[0]) == 5
    assert link.sent(HELLO + b"\x00\x02") == 2
    assert link.sent(FINISH + b"\x90") == 2


@pytest.mark.parametrize("sizes", [[], [0, 16], [1, 0, 15], [15], [17, -1], [16, 1]])
def test_invalid_write_sizes(sizes):
    with pytest.raises(ValueError):
        wire.fragments(86, 2, bytes(16), 20, sizes=sizes)


def test_short_nonfinal_notification_is_rejected():
    reply = wire.Reassembler(86, {1: 81}, 20)
    with pytest.raises(Sec2FragmentError):
        reply.feed(b"\0V\1\0" + bytes(15))
