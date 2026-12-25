"""SEC2 login, claim and recovery through the bundled BLE transport with a fake Bleak client.

The fake client plays the display's link check: it refuses SEC_AUTH and claim START itself when
the negotiated ATT MTU is too small. The host must not decide that on its own.
"""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from refdevice import ClaimPeer

import opendisplay
from opendisplay.exceptions import OpenDisplayConnectionError
from opendisplay.sec2 import claim, wire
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
        self.is_connected = True
        self.mtu_size = link.mtu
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
        fault = link.fault[1] if link.fault and data.startswith(link.fault[0]) else None
        if fault == "refuse" or (data[:2] == b"\0V" and self.mtu_size < 89):
            self._send(bytes([0xFF, 0x56, data[2], 0x11]))
            return
        if data[:3] == START and self.mtu_size < 104:
            self._send(wire.value(0x5A, 0x91, bytes([9, 0, 0])))
            return
        await peer.write_command(data, response)
        while peer._queue:
            frame = peer._queue.popleft()
            if fault == "drop":
                await self.disconnect()
                return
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


@pytest.mark.parametrize("backend", [BlueZ, WinRT, CoreBluetooth, Proxy, object])
@pytest.mark.parametrize("mtu", [104, 247])
async def test_claim_then_login(link, store, backend, mtu):
    link.backend, link.mtu = backend, mtu

    await submit_claim(link, store)

    assert [len(data) for data in link.writes if data[:2] in (b"\0V", b"\0Z")] == [16, 101, 86, 20]
    assert store.confirmed(owner_slot(link.peer.uid)) == link.peer.k_dev
    await login(link, store)


@pytest.mark.parametrize("backend", [BlueZ, Proxy])
@pytest.mark.parametrize("explicit", [False, True])
async def test_recovery(link, store, backend, explicit):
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

    assert link.sent(HELLO) == 1 and store.path.read_bytes() == before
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

    assert link.sent(HELLO) == 1 and store.path.read_bytes() == before
    link.fault = None
    await login(link, store)
