"""Whole-value claims against canonical protocol 6fbe162 and a synthetic device."""

import asyncio
import json
from pathlib import Path

import pytest
from refdevice import ClaimPeer

import opendisplay
from opendisplay import redraw
from opendisplay.sec2 import claim, kdf, primitives, wire
from opendisplay.sec2.errors import Sec2BadPointError, Sec2Error
from opendisplay.sec2.keystore import JsonFileKeyStore, owner_slot
from opendisplay.sec2.session import authenticate

V = json.loads((Path(__file__).parents[2] / "fixtures/ble_claim_vectors.json").read_text())
h = bytes.fromhex


@pytest.fixture
def peer(monkeypatch):
    device = ClaimPeer()
    monkeypatch.setattr(claim, "claim_time", lambda: device.now)
    monkeypatch.setattr(opendisplay.device.api, "claim_time", lambda: device.now)
    return device


@pytest.fixture
def store(tmp_path):
    return JsonFileKeyStore(tmp_path / "keys.json")


@pytest.mark.parametrize("i", [1, 2, 3])
@pytest.mark.parametrize("correct", [True, False])
async def test_vector(i, correct):
    row = V["expected"]["success" if correct else "wrong"][i - 1]
    inputs = V["input"]
    ready = h(V["expected"]["ready"])[4:]
    challenge = kdf.Challenge(ready[:8], h(inputs["H"]), ready[8:24], ready[24:28])
    assert challenge.transaction == h(V["expected"]["transaction"])
    password = challenge.password(inputs["digits" if correct else "wrong_digits"].encode())
    private = h(row["x"])
    a = primitives.claim_share(private, password)
    b = h(row["B"])
    joint = primitives.claim_joint(private, password, a, b)
    proof = challenge.proof(bytes([i]), a, b, joint, password)
    assert wire.value(0x5A, 0x10 + i, a + proof.host) == h(row["submit"])
    if not correct:
        return
    owner = proof.verify(h(row["proof"])[4:])
    assert owner == h(row["owner"])
    for purpose in ("ordinary", "install"):
        auth = row[purpose]

        class Replay(ClaimPeer):
            async def write_command(self, data, response=True, drain_stale=True):
                name = "hello" if data[2] == 1 else "finish"
                assert response and data == h(auth[name])
                self._queue.append(h(auth[name + "_reply"]))

        device = Replay()
        await device.connect()
        session = await authenticate(
            device,
            owner,
            challenge.uid,
            install=(lambda: None) if purpose == "install" else None,
            _key_pair=primitives.key_pair_from_scalar(h(auth["dc"])),
            _nc=h(auth["Nc"]),
        )
        assert (session.k_h2d, session.k_d2h, session.sid) == tuple(h(auth[key]) for key in ("h2d", "d2h", "sid"))


@pytest.mark.parametrize("ordinal", [1, 2, 3, 4])
async def test_round_count(peer, store, ordinal):
    async with opendisplay.connect(transport=peer, key_store=store, claim_selected_at=peer.now) as dev:
        flow = await dev.security.claim(selected_at=peer.now)
        await flow.start()
        with pytest.raises(claim.InvalidClaimCode):
            await flow.submit("００４７２９")
        for _ in range(min(ordinal - 1, 2)):
            assert not await flow.submit("000000")
        if ordinal == 4:
            with pytest.raises(Sec2Error, match="No attempts"):
                await flow.submit("000000")
            assert not peer.claimed and len(peer.written) == 4
        else:
            assert await flow.submit("004 729")
            assert store.confirmed(owner_slot(peer.uid)) == peer.k_dev
            assert [len(x) for x in peer.written] == [16] + [101] * ordinal + [86, 20]
        with pytest.raises(Sec2Error, match="No claim input"):
            await flow.submit("004729")
        assert all(x[3] == 0x80 for x in peer.written)


@pytest.mark.parametrize("sample", [0, 1, 180000, 180001])
async def test_ready_sample(peer, store, sample):
    peer.remaining_ms = sample
    async with opendisplay.connect(transport=peer, key_store=store, claim_selected_at=peer.now) as dev:
        flow = await dev.security.claim(selected_at=peer.now)
        if sample in (0, 180001):
            with pytest.raises(Sec2Error):
                await flow.start()
        else:
            await flow.start()
            assert flow.remaining == 180


@pytest.mark.parametrize("row", V["status"])
def test_status(row):
    assert wire.parse_sec_status(h(row["status"])).eligibility == row["reason"]


@pytest.mark.parametrize("elapsed", [179.999, 180, 180.001])
async def test_deadline_includes_connection_and_corrections(peer, store, elapsed, monkeypatch):
    from opendisplay.exceptions import OpenDisplayTimeoutError

    selected = peer.now
    peer.advance(3)
    async with opendisplay.connect(transport=peer, key_store=store, claim_selected_at=selected) as dev:
        with pytest.raises(Sec2Error):
            await dev.security.claim(selected_at=peer.now)
        flow = await dev.security.claim(selected_at=selected)
        await flow.start()
        assert not await flow.submit("123456")
        if elapsed < 180:
            read = peer.read_response

            async def finish(timeout):
                frame = await read(timeout)
                if frame[:3] == bytes([0, 0x56, 2]):
                    peer.now = selected + elapsed
                return frame

            monkeypatch.setattr(peer, "read_response", finish)
            assert await flow.submit("004729")
        else:
            peer.now = selected + elapsed
            with pytest.raises(OpenDisplayTimeoutError):
                await flow.submit("004729")
            assert len(peer.written) == 2 and not peer.is_connected


@pytest.mark.parametrize(
    "kind",
    [
        "uid",
        "share",
        "ordinal",
        "retry",
        "repeated",
        "count",
        "refusal",
        "error",
        "proof",
        "install",
        "legacy",
        "finish",
        "late",
    ],
)
async def test_malformed_or_late_notifications(peer, store, monkeypatch, kind):
    read = peer.read_response

    share = None

    async def corrupt(timeout):
        nonlocal share
        data = bytearray(await read(timeout))
        if data[:3] == b"\0Z\x90":
            share = data[32:]
            if kind == "refusal":
                return wire.value(0x5A, 0x91, bytes([8, 0, 0]))
            if kind == "error":
                return wire.value(0x5A, 0x9F, bytes([0x11, 1]))
            if kind == "uid":
                data[4] ^= 1
            if kind == "share":
                data[32] = 0
        if data[:3] == b"\0Z\xa1":
            if kind == "ordinal":
                data[2] += 1
            if kind == "proof":
                data[4] ^= 1
        if data[:3] == b"\0Z\xb1":
            if kind == "retry":
                data[7] = 0
            if kind == "repeated":
                data[7:] = share
            if kind == "count":
                data[4] = 3
        if data[:3] == b"\0V\1":
            if kind == "install":
                data[4] &= ~wire.DFLAG_INSTALL
            if kind == "legacy":
                data[4] |= wire.DFLAG_KEY_LEGACY
        if data[:3] == b"\0V\2":
            if kind == "finish":
                data[4] ^= 1
            if kind == "late":
                peer.advance(180)
        return bytes(data)

    monkeypatch.setattr(peer, "read_response", corrupt)
    async with opendisplay.connect(transport=peer, key_store=store, claim_selected_at=peer.now) as dev:
        flow = await dev.security.claim(selected_at=peer.now, expected_uid=peer.uid)
        invoked = kind in ("finish", "late")
        with pytest.raises(claim.OwnershipUnconfirmed if invoked else Sec2Error):
            await flow.start()
            await flow.submit("000000" if kind in ("retry", "repeated", "count") else "004729")
        assert not dev.security.sec2_session_open and not peer.is_connected
        assert len(store.pending_claims(peer.uid)) == int(invoked)
        assert peer.events.count("finish") == int(invoked)
        if kind in ("install", "legacy"):
            assert peer.handshake_starts == 1


@pytest.mark.parametrize("reason", [1, 2, 4, 5, 6, 7, 8])
async def test_known_ineligible(peer, store, monkeypatch, reason):
    from opendisplay.sec2.errors import DeviceLockedError
    from opendisplay.sec2.keystore import PendingClaim

    store.stage_claim(PendingClaim(peer.uid, b"a" * 28, b"a" * 16))
    step = store.recovery_step(peer.uid)
    status = bytearray(h(V["status"][reason]["status"]))
    status[7:15] = peer.uid
    monkeypatch.setattr(peer, "status_frame", lambda: bytes(status))
    with pytest.raises(DeviceLockedError if reason == 2 else Sec2Error) as caught:
        async with opendisplay.connect(transport=peer, key_store=store, claim_selected_at=peer.now) as dev:
            await dev.security.claim(selected_at=peer.now)
    if reason == 1:
        assert "Checking storage" in str(caught.value)
    assert peer.written == [b"\0T"] and store.recovery_step(peer.uid) == step


@pytest.mark.parametrize("failure", ["hello", "uncorrelated", "busy", "tag", "install", "exhausted"])
async def test_recovery_pauses_on_ambiguity(peer, store, monkeypatch, failure):
    from opendisplay.sec2.keystore import PendingClaim

    peer.k_dev = b"x" * 16
    store.stage_claim(PendingClaim(peer.uid, b"a" * 28, peer.k_dev if failure != "exhausted" else b"w" * 16))
    step = store.recovery_step(peer.uid)
    read = peer.read_response

    async def corrupt(timeout):
        data = await read(timeout)
        if data[:3] == b"\0V\1":
            if failure == "hello":
                return b"\xffV\1\7"
            if failure == "busy":
                return b"\xffV\1\x0c"
            if failure == "install":
                return data[:4] + bytes([data[4] | wire.DFLAG_INSTALL]) + data[5:]
        if data[:3] == b"\0V\2":
            if failure == "uncorrelated":
                return b"\xffV\1\7"
            if failure == "tag":
                return data[:4] + bytes([data[4] ^ 1]) + data[5:]
        return data

    now = [0.0]

    async def sleep(seconds):
        now[0] += seconds

    monkeypatch.setattr(redraw, "_clock", lambda: now[0])
    monkeypatch.setattr(redraw, "_sleep", sleep)
    monkeypatch.setattr(peer, "read_response", corrupt)
    with pytest.raises(Sec2Error):
        async with opendisplay.connect(transport=peer, key_store=store):
            pytest.fail("ambiguous authentication")
    if failure == "exhausted":
        assert store.recovery_step(peer.uid) is None
        assert store.recovery_step(peer.uid, restart=True)
    elif failure == "uncorrelated":
        assert store.recovery_step(peer.uid, paused_only=True).transaction == step.transaction
    else:
        assert store.recovery_step(peer.uid) == step
    # BUSY is retried on the same candidate for one redraw allowance, as in an ordinary login.
    assert peer.handshake_starts == (6 if failure == "busy" else 1) and len(store.pending_claims(peer.uid)) == 1
    if failure == "install":
        assert not any(frame[:3] == b"\0V\2" for frame in peer.written)


@pytest.mark.parametrize("custom", [True, False])
async def test_recovery_resumes_oldest_after_limit(peer, store, custom):
    from unittest.mock import Mock

    from opendisplay.sec2.keystore import ClaimStore, PendingClaim

    def adapter():
        reopened = JsonFileKeyStore(store.path)
        return Mock(spec=ClaimStore, wraps=reopened) if custom else reopened

    peer.k_dev = bytes(16)
    for i in range(4):
        store.stage_claim(PendingClaim(peer.uid, bytes([i + 1]) * 28, bytes([i]) * 16))
    with pytest.raises(claim.OwnershipUnconfirmed):
        async with opendisplay.connect(transport=peer, key_store=adapter()):
            pytest.fail("passed ordinary limit")
    assert peer.handshake_starts == 3
    async with opendisplay.connect(transport=peer, key_store=adapter()) as dev:
        assert dev.security.sec2_session_open
    assert peer.handshake_starts == 4
    assert len(store.pending_claims(peer.uid)) == 3


async def test_same_name_requires_address(monkeypatch):
    from opendisplay import discovery
    from opendisplay.exceptions import BLEConnectionError

    async def discover(timeout):
        assert timeout <= 30
        return {"OD123456": "00:11:22:33:44:55", "OD123456_4456": "00:11:22:33:44:56"}

    monkeypatch.setattr(discovery, "discover_devices", discover)
    with pytest.raises(BLEConnectionError, match="Select an address"):
        async with opendisplay.connect(name="OD123456"):
            pytest.fail("ambiguous selection")


async def test_finish_invocation_failure_keeps_candidate(peer, store, monkeypatch):
    write = peer.write_command
    calls = []

    async def fail(data, **kwargs):
        if data[:3] == b"\0V\2":
            calls.append(data)
            raise OSError("delivery unknown")
        await write(data, **kwargs)

    monkeypatch.setattr(peer, "write_command", fail)
    async with opendisplay.connect(transport=peer, key_store=store, claim_selected_at=peer.now) as dev:
        flow = await dev.security.claim(selected_at=peer.now)
        await flow.start()
        with pytest.raises(claim.OwnershipUnconfirmed):
            await flow.submit("004729")
        assert len(calls) == 1 and len(store.pending_claims(peer.uid)) == 1
        assert not peer.is_connected


@pytest.mark.parametrize("frame", [V["unsupported"], V["error"]["draw"], "ff5a1011", "005a9080", "005a9100090000"])
async def test_terminal_start_reply(peer, store, monkeypatch, frame):
    async def respond(timeout):
        return h(frame)

    monkeypatch.setattr(peer, "read_response", respond)
    async with opendisplay.connect(transport=peer, key_store=store, claim_selected_at=peer.now) as dev:
        flow = await dev.security.claim(selected_at=peer.now)
        with pytest.raises(Sec2Error):
            await flow.start()
        with pytest.raises(Sec2Error):
            await flow.start()
        assert not peer.is_connected and len(peer.written) == 1


async def test_duplicate_suffixes_remain_addressable(monkeypatch):
    from types import SimpleNamespace

    from opendisplay import discovery

    addresses = ["00:11:22:33:44:55", "00:11:22:66:44:55", "00:11:22:77:44:55"]

    async def scan(**kwargs):
        adv = SimpleNamespace(manufacturer_data={discovery.MANUFACTURER_ID: b""})
        return {addr: (SimpleNamespace(name="OD", address=addr), adv) for addr in addresses}

    monkeypatch.setattr(discovery.BleakScanner, "discover", scan)
    assert list((await discovery.discover_devices()).values()) == addresses


@pytest.mark.parametrize("seconds", [2, 30])
@pytest.mark.parametrize("silent", [True, False])
async def test_install_wait_bound(peer, store, monkeypatch, seconds, silent):
    from opendisplay.exceptions import OpenDisplayTimeoutError

    read = peer.read_response
    limits = []

    async def wait(timeout):
        if peer.written[-1][:2] == b"\0V":
            limits.append(timeout)
            if peer.written[-1][2] == 2:
                if silent:
                    peer.advance(timeout)
                    raise OpenDisplayTimeoutError("No notification")
                peer.advance(timeout - 0.001)
        return await read(timeout)

    monkeypatch.setattr(peer, "read_response", wait)
    async with opendisplay.connect(transport=peer, key_store=store, claim_selected_at=peer.now) as dev:
        flow = await dev.security.claim(selected_at=peer.now)
        await flow.start()
        peer.advance(180 - seconds)
        if silent:
            with pytest.raises(claim.OwnershipUnconfirmed):
                await flow.submit("004729")
            assert store.pending_claims(peer.uid) and not peer.is_connected
        else:
            assert await flow.submit("004729")
        assert limits == [min(5, seconds)] * 2


@pytest.mark.parametrize("custom", [False, True])
@pytest.mark.parametrize("known", ["other", "pending", "active"])
async def test_routing_follows_selected_uid(peer, store, custom, known):
    from unittest.mock import Mock

    from opendisplay.sec2.keystore import ClaimStore, PendingClaim

    uid = bytes(8) if known == "other" else peer.uid
    record = PendingClaim(uid, b"a" * 28, b"b" * 16)
    store.stage_claim(record)
    if known == "active":
        store.promote_claim(record)
    if known != "other":
        peer.k_dev = record.key
    adapter = Mock(spec=ClaimStore, wraps=store) if custom else store
    connection = opendisplay.connect(transport=peer, key_store=adapter)
    connection.select_claim(peer.now, peer.uid)
    async with connection as dev:
        if known == "other":
            flow = await dev.security.claim(selected_at=peer.now)
            await flow.start()
            assert peer.written[0][:3] == b"\0Z\x10"
        else:
            assert dev.security.sec2_session_open and peer.written[0] == b"\0T"
            assert not peer.events and not store.pending_claims(uid)


@pytest.mark.parametrize("action", ["next", "restart"])
async def test_custom_store_recovery_action(peer, store, action):
    from unittest.mock import Mock

    from opendisplay.sec2.keystore import ClaimStore, PendingClaim

    peer.k_dev = b"k" * 16
    store.stage_claim(PendingClaim(peer.uid, b"a" * 28, peer.k_dev))
    if action == "next":
        store.stage_claim(PendingClaim(peer.uid, b"b" * 28, b"w" * 16))
        store.pause_recovery(store.recovery_step(peer.uid))
    else:
        store.advance_recovery(store.recovery_step(peer.uid))
    custom = Mock(spec=ClaimStore, wraps=JsonFileKeyStore(store.path))
    connection = opendisplay.connect(transport=peer, key_store=custom)
    connection.select_claim(peer.now, peer.uid, recovery=action)
    async with connection as dev:
        assert dev.security.sec2_session_open
    assert peer.handshake_starts == 1 and store.confirmed(owner_slot(peer.uid)) == peer.k_dev


async def test_ordinary_owner_without_recovery(peer, store):
    from types import SimpleNamespace
    from unittest.mock import Mock

    from opendisplay.sec2.keystore import ClaimStore, OwnerStore

    peer.k_dev = b"k" * 16
    slot = owner_slot(peer.uid)
    store.promote(slot, peer.k_dev, uid=peer.uid)
    methods = (
        "keys_to_try uid add_candidate stage promote forget check_claim_storage "
        "pending_claims stage_claim promote_claim discard_claim"
    )
    adapter = SimpleNamespace(
        **{name: getattr(store, name) for name in methods.split()}, owner_update=Mock(wraps=store.owner_update)
    )
    assert isinstance(adapter, OwnerStore) and not isinstance(adapter, ClaimStore)
    async with opendisplay.connect(transport=peer, key_store=adapter) as dev:
        assert dev.security.sec2_session_open
        await dev.security.unclaim()
    assert adapter.owner_update.call_count == 2
    assert not peer.claimed and store.confirmed(slot) is None


@pytest.mark.parametrize("action", ["rotate_key", "unclaim"])
async def test_recovered_named_owner(peer, store, action):
    from unittest.mock import Mock

    from opendisplay.sec2.keystore import ClaimStore, PendingClaim

    peer.k_dev = b"k" * 16
    store.promote("old-name", peer.k_dev, uid=peer.uid)
    pending = PendingClaim(peer.uid, b"a" * 28, b"p" * 16)
    store.stage_claim(pending)
    adapter = Mock(spec=ClaimStore, wraps=store)
    async with opendisplay.connect(transport=peer, key_store=adapter) as dev:
        assert dev.security.sec2_session_open
        result = await getattr(dev.security, action)()
    adapter.confirm_recovery.assert_called_once()
    assert store.confirmed("old-name") == result == peer.k_dev
    assert store.confirmed(owner_slot(peer.uid)) is None
    assert store.pending_claims(peer.uid) == [pending]


async def test_a_callers_own_timeout_is_not_converted(monkeypatch, peer):
    monkeypatch.setattr(peer, "connect", asyncio.Event().wait)

    with pytest.raises(TimeoutError):
        async with asyncio.timeout(0.01), opendisplay.connect(transport=peer, claim_selected_at=peer.now):
            pytest.fail("connected")


async def test_a_timeout_from_the_link_is_not_the_deadline(monkeypatch, peer):
    async def refuse():
        raise TimeoutError("from the adapter")

    monkeypatch.setattr(peer, "connect", refuse)

    with pytest.raises(TimeoutError, match="from the adapter"):
        async with opendisplay.connect(transport=peer, claim_selected_at=peer.now):
            pytest.fail("connected")


async def test_the_deadline_raises_the_librarys_timeout(monkeypatch, peer):
    monkeypatch.setattr(peer, "connect", asyncio.Event().wait)
    connection = opendisplay.connect(transport=peer, claim_selected_at=peer.now)
    peer.advance(179.99)

    with pytest.raises(opendisplay.OpenDisplayTimeoutError, match="Claim timed out"):
        async with connection:
            pytest.fail("connected")


async def test_cancel_selection_during_connect(peer, store, monkeypatch):
    started = asyncio.Event()
    closed = asyncio.Event()
    connect, disconnect = peer.connect, peer.disconnect

    async def stall():
        await connect()
        started.set()
        await asyncio.Event().wait()

    async def close():
        await disconnect()
        closed.set()

    monkeypatch.setattr(peer, "connect", stall)
    monkeypatch.setattr(peer, "disconnect", close)
    connection = opendisplay.connect(transport=peer, key_store=store, claim_selected_at=peer.now)
    task = asyncio.create_task(connection.__aenter__())
    await asyncio.wait_for(started.wait(), 1)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    await asyncio.wait_for(closed.wait(), 1)
    assert not peer.is_connected


@pytest.mark.parametrize("byte,value", [(2, 1), (3, 3), (5, 1), (17, wire.DFLAG_INSTALL), (18, 9)])
def test_inconsistent_claim_status(byte, value):
    from opendisplay.exceptions import InvalidResponseError

    status = bytearray(h(V["status"][0]["status"]))
    status[byte] = value
    with pytest.raises(InvalidResponseError, match="Inconsistent"):
        wire.parse_sec_status(bytes(status))


async def test_invalid_selection_before_connect(peer, store):
    from opendisplay.exceptions import OpenDisplayTimeoutError

    connection = opendisplay.connect(transport=peer, key_store=store)
    with pytest.raises(ValueError):
        connection.select_claim(peer.now, b"short")
    connection.select_claim(peer.now, peer.uid)
    peer.advance(180)
    with pytest.raises(ValueError):
        connection.select_claim(peer.now, peer.uid)
    with pytest.raises(OpenDisplayTimeoutError):
        await connection.__aenter__()
    assert not peer.written and not peer.is_connected


async def test_claim_checks_owner_added_after_selection(peer, store):
    async with opendisplay.connect(transport=peer, key_store=store, claim_selected_at=peer.now) as dev:
        peer.k_dev = b"k" * 16
        store.promote("previous", peer.k_dev, uid=peer.uid)
        with pytest.raises(Sec2Error, match="Ownership verified"):
            await dev.security.claim(selected_at=peer.now, expected_uid=peer.uid)
        assert dev.security.sec2_session_open and "start" not in peer.events


@pytest.mark.parametrize("known", [False, True])
async def test_selected_uid_cannot_change(peer, store, known):
    connection = opendisplay.connect(transport=peer, key_store=store)
    wrong = bytes(8)
    if known:
        store.promote("previous", b"k" * 16, uid=wrong)
    connection.select_claim(peer.now, wrong)
    with pytest.raises(Sec2Error, match="Selected display changed"):
        async with connection as dev:
            assert not known
            await dev.security.claim(selected_at=peer.now, expected_uid=peer.uid)
    assert not peer.handshake_starts and "start" not in peer.events


async def test_changed_stage_receipt_stops_install(peer, store, monkeypatch):
    from dataclasses import replace

    monkeypatch.setattr(store, "stage_claim", lambda record: replace(record, uid=bytes(8)))
    async with opendisplay.connect(transport=peer, key_store=store, claim_selected_at=peer.now) as dev:
        flow = await dev.security.claim(selected_at=peer.now)
        await flow.start()
        with pytest.raises(Sec2Error, match="Staged credential changed"):
            await flow.submit("004729")
    assert not peer.handshake_starts and not peer.claimed


async def test_recovery_rejects_unbound_index(peer, store, monkeypatch):
    from opendisplay.sec2.keystore import PendingClaim

    peer.k_dev = b"k" * 16
    store.stage_claim(PendingClaim(peer.uid, b"a" * 28, peer.k_dev))
    monkeypatch.setattr(store, "confirm_recovery", lambda step: "unrelated")
    connection = opendisplay.connect(transport=peer, key_store=store)
    with pytest.raises(Sec2Error, match="verified owner record"):
        await connection.__aenter__()
    assert not connection.security.sec2_session_open and not peer.is_connected


async def test_claim_requires_store_and_valid_selection_time(peer, store):
    async with opendisplay.connect(transport=peer, claim_selected_at=peer.now) as dev:
        with pytest.raises(ValueError, match="durable"):
            await dev.security.claim(selected_at=peer.now)
    peer.now = -1.0
    async with opendisplay.connect(transport=peer, key_store=store, claim_selected_at=peer.now) as dev:
        with pytest.raises(Sec2Error, match="selection time"):
            await dev.security.claim(selected_at=peer.now)
    assert not peer.written


async def test_start_retries_zero_host_prefix_locally(peer, store, monkeypatch):
    original = claim.secrets.token_bytes
    samples = iter([bytes(12), b"h" * 12])
    monkeypatch.setattr(claim.secrets, "token_bytes", lambda n: next(samples) if n == 12 else original(n))
    async with opendisplay.connect(transport=peer, key_store=store, claim_selected_at=peer.now) as dev:
        flow = await dev.security.claim(selected_at=peer.now)
        await flow.start()
    assert len(peer.written) == 1 and peer.written[0][4:] == b"h" * 12


async def test_claim_rejects_mismatched_cached_status(peer, store):
    async with opendisplay.connect(transport=peer, key_store=store, claim_selected_at=peer.now) as dev:
        await dev.security.refresh_status()
        with pytest.raises(Sec2Error, match="Selected display changed"):
            await dev.security.claim(selected_at=peer.now, expected_uid=bytes(8))
    assert "start" not in peer.events


async def test_python_scalar_fallback_stops_before_start(peer, store, monkeypatch):
    from opendisplay.sec2 import _p256

    monkeypatch.setattr(_p256, "Integer", int)
    async with opendisplay.connect(transport=peer, key_store=store, claim_selected_at=peer.now) as dev:
        flow = await dev.security.claim(selected_at=peer.now)
        with pytest.raises(Sec2Error, match="native"):
            await flow.start()
    assert not peer.written
    assert not store.path.exists()


def test_password_reduction_uses_the_full_40_bytes():
    order = primitives.P256_N
    wide = ((1 << 64) * order + 1).to_bytes(40, "big")
    assert primitives.claim_password(wide) == (1).to_bytes(32, "big")
    with pytest.raises(Sec2BadPointError):
        primitives.claim_password(order.to_bytes(40, "big"))
