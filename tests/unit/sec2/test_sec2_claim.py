"""OpenDisplay 3.0 §15 conformance, pinned at protocol 4a79d60fc3bbb14afb8a02b9f7ddc7a6ad3ea073."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from unittest.mock import Mock

import pytest
from refdevice import ClaimPeer

import opendisplay
from opendisplay.exceptions import OpenDisplayTimeoutError
from opendisplay.sec2 import claim, errors, kdf, primitives, wire
from opendisplay.sec2.keystore import JsonFileKeyStore, owner_slot
from opendisplay.sec2.wire import ClaimKind as K
from opendisplay.transport.connection import _ClaimFrame

V = json.loads((Path(__file__).parents[2] / "fixtures/ble_claim_vectors.json").read_text())
h = bytes.fromhex


def test_rfc9382():
    row = {name: h(data) for name, data in V["rfc9382"].items()}
    assert primitives.claim_share(row["x"], row["w"]) == row["pA"]
    joint = primitives.claim_joint(row["x"], row["w"], row["pA"], row["pB"])
    assert joint == row["K"]
    transcript = kdf.fields(b"server", b"client", row["pA"], row["pB"], joint, row["w"])
    assert transcript == row["TT"]
    proof = kdf.confirmations(transcript, b"")
    assert (proof.ke, proof.host, proof.display) == (row["Ke"], row["cA"], row["cB"])


@pytest.mark.parametrize("row", V["success"])
def test_profile(row):
    i = row["input"]
    expected = {name: h(data) for name, data in row["expected"].items()}
    challenge = kdf.Challenge(
        h(i["uid"]),
        i["T"].to_bytes(4, "little"),
        h(i["H"]),
        h(i["D"]),
        i["draw_ms"].to_bytes(2, "little"),
        i["remaining_ms"].to_bytes(4, "little"),
    )
    assert challenge.transaction == expected["transaction"]
    password = challenge.password(i["digits"].encode())
    assert password == expected["w"]
    private = h(i["x"])
    host = primitives.claim_share(private, password)
    assert host == expected["pA"]
    joint = primitives.claim_joint(private, password, host, expected["pB"])
    assert joint == expected["K"]
    sub, attempt = i["S"].to_bytes(2, "little"), bytes([i["a"]])
    proof = challenge.proof(sub, attempt, host, expected["pB"], joint, password)
    assert (proof.aad, proof.host, proof.display) == (expected["AAD"], expected["cA"], expected["cB"])
    result = proof.verify(expected["cB"], challenge.serial, sub, attempt)
    assert (result.owner, result.commit, result.receipt) == (
        expected["owner"],
        attempt + b"\x01" + expected["U"],
        attempt + b"\x01" + expected["V"],
    )
    with pytest.raises(errors.Sec2MutualAuthError):
        proof.verify(bytes(32), challenge.serial, sub, attempt)


@pytest.mark.parametrize("case", V["invalid_shares"], ids=lambda case: case["name"])
def test_invalid_point(case):
    row = V["success"][0]["expected"]
    from opendisplay.sec2._p256 import Curve, M

    peer = h(case["bytes"])
    with pytest.raises(errors.Sec2BadPointError):
        # P2 negatives are Share A inputs to B. The reflected share is B's own
        # and the identity input is wM, whereas a host subtracts wN.
        if case["reject"] == "identity":
            with Curve() as curve:
                curve.spake(h(row["y"]), h(row["w"]), M, peer)
        else:
            primitives.claim_joint(h(row["y"]), h(row["w"]), h(row["pB"]), peer)


@pytest.mark.parametrize("row", V["wire"].values(), ids=V["wire"])
def test_frames(row):
    frames = list(map(h, row["frames"]))
    kind = K(frames[0][2])
    assert wire.claim_frames(kind, row["T"], row["S"], h(row["payload"])) == frames
    message = wire.ClaimAssembly()
    for frame in frames:
        result = message.feed(kind, frame[3], frame[10:], 0)
    assert result == h(row["payload"])


@pytest.fixture
def peer(monkeypatch):
    device = ClaimPeer()
    monkeypatch.setattr(claim, "claim_time", lambda: device.now)
    return device


@pytest.fixture
def store(tmp_path):
    return JsonFileKeyStore(tmp_path / "keys.json")


async def test_entry_poll_rejects_unexpected_control_after_duplicate_ready(peer, store):
    async with opendisplay.connect(transport=peer, key_store=store) as dev:
        flow = await dev.security.claim()
        with pytest.raises(errors.Sec2Error, match="Claim input is closed"):
            await flow.poll_entry()
        await flow.start()
        peer.reply(K.READY, peer.challenge.display_nonce + peer.challenge.remaining)
        await flow.poll_entry()
        assert flow.phase == claim.Phase.READY
        peer.reply(K.AUTH, b"\x03")
        with pytest.raises(errors.Sec2FragmentError, match="Unexpected message"):
            await flow.poll_entry()
        assert peer.events[-1] == "cancel" and not peer.attempts


async def test_two_late_corrections_same_code(peer, store):
    async with opendisplay.connect(transport=peer, key_store=store) as dev:
        flow = await dev.security.claim()
        assert peer.events == ["discover"]
        assert await flow.start() is None
        assert flow.remaining == 118
        for invalid in ("12345", "1234567", " 123456", "123  456", "１２３４５６", "123\t456"):
            with pytest.raises(ValueError):
                await flow.submit(invalid)
        assert flow.attempts == 0
        peer.mismatch_delay = 8.75
        for _ in range(2):
            peer.advance(flow.remaining - 0.001)
            assert not await flow.submit("123456")
            assert flow.remaining == pytest.approx(30)
            assert peer.shown_code == "004729"
        peer.advance(flow.remaining - 0.001)
        assert await flow.submit("004 729")
        assert flow.phase == claim.Phase.VERIFIED and dev.security.sec2_session_open
        assert peer.events.count("draw") == peer.events.count("start") == peer.events.count("commit") == 1
        assert len({frame[10:] for frame in peer.written if frame[:4] == b"\x00Y\x03\0"}) == 3
        assert store.keys_to_try(owner_slot(peer.uid)) == [peer.k_dev]
        assert not store.pending_claims(peer.uid)
        assert all(frame[:2] != b"\0U" for frame in peer.written)


async def test_third_mismatch_terminal(peer, store):
    async with opendisplay.connect(transport=peer, key_store=store) as dev:
        flow = await dev.security.claim()
        await flow.start()
        for _ in range(2):
            assert not await flow.submit("111111")
        with pytest.raises(claim.ClaimEnded) as end:
            await flow.submit("111111")
        assert end.value.cause == 5
        with pytest.raises(errors.Sec2Error):
            await flow.submit("004729")
        assert peer.attempts == 3 and peer.events.count("cancel") == 1


@pytest.mark.parametrize("receipt", ["lost", "partial", "gap", "duplicate", "corrupt"])
async def test_reserved_auth(peer, store, receipt):
    peer.receipt = receipt
    async with opendisplay.connect(transport=peer, key_store=store) as dev:
        flow = await dev.security.claim()
        await flow.start()
        assert await flow.submit("004729")
        assert peer.handshake_starts == 1 and peer.events.count("commit") == 1
        assert peer.events.count("readiness") == int(receipt != "duplicate")


async def test_recovery_update(peer, store):
    peer.reason, peer.auth = 2, 4
    async with opendisplay.connect(transport=peer, key_store=store) as dev:
        flow = await dev.security.claim()
        assert not flow.availability.recovery_required
        peer.reply(K.RECOVERY, b"\2\0\0\4")
        assert (await flow.refresh()).recovery_required
        assert (await flow.refresh()).recovery_required
        assert peer.events == ["discover"]


async def test_refusal_does_not_replay_start(peer, store):
    peer.refuse = 4
    async with opendisplay.connect(transport=peer, key_store=store) as dev:
        flow = await dev.security.claim()
        assert (await flow.start()).reason == claim.Eligibility.BUSY
        assert (await flow.discover()).reason == claim.Eligibility.ELIGIBLE
        assert peer.events == ["discover", "start", "discover"]


async def test_deadlines(peer, store):
    peer.draw_ms = 1000
    async with opendisplay.connect(transport=peer, key_store=store) as dev:
        flow = await dev.security.claim(selected_at=peer.now)
        peer.advance(6)
        with pytest.raises(OpenDisplayTimeoutError):
            await flow.start()
        assert peer.events[-1] == "cancel"
        flow = await dev.security.claim()
        await flow.start()
        peer.advance(flow.remaining)
        with pytest.raises(OpenDisplayTimeoutError):
            await flow.submit("004729")
        assert peer.attempts == 0


async def test_replaced_link(peer, store):
    async with opendisplay.connect(transport=peer, key_store=store) as dev:
        flow = await dev.security.claim()
        await flow.start()
        peer.link_identity = object()
        with pytest.raises(opendisplay.OpenDisplayError):
            await flow.submit("004729")
        assert "share_a" not in peer.events and "cancel" not in peer.events


async def test_unavailable_native_backend(peer, store, monkeypatch):
    from opendisplay.sec2 import _p256

    monkeypatch.setattr(_p256, "backend", Mock(side_effect=errors.Sec2Error("missing provider")))
    async with opendisplay.connect(transport=peer, key_store=store) as dev:
        flow = await dev.security.claim()
        with pytest.raises(errors.Sec2Error, match="missing provider"):
            await flow.start()
        assert peer.events == ["discover"]


async def test_proxy_rejected(peer, store):
    peer.direct_ble = False
    async with opendisplay.connect(transport=peer, key_store=store) as dev:
        with pytest.raises(errors.Sec2Error, match="direct"):
            await dev.security.claim()
        assert not peer.events


async def test_double_submit(peer, store):
    async with opendisplay.connect(transport=peer, key_store=store) as dev:
        flow = await dev.security.claim()
        await flow.start()
        results = await asyncio.gather(flow.submit("004729"), flow.submit("004729"), return_exceptions=True)
        assert results[0] is True and isinstance(results[1], errors.Sec2Error)
        assert peer.attempts == 1


def test_context_mutations():
    import hashlib

    row = V["success"][0]["expected"]
    transcript = h(row["TT"])
    offset = 0
    for _ in V["altered_context"]:
        context = bytearray(h(row["C"]))
        length = int.from_bytes(context[offset : offset + 8], "little")
        context[offset + 8] ^= 1
        offset += 8 + length
        changed = kdf.confirmations(transcript, hashlib.sha256(context).digest())
        assert changed.host != h(row["cA"])
        assert changed.display != h(row["cB"])
    assert offset == len(context)


@pytest.mark.parametrize("case", V["replay"], ids=lambda row: row["name"])
def test_fragment_sequences(case):
    message = wire.ClaimAssembly()
    serial = V["success"][0]["input"]["T"]
    submission = V["success"][0]["input"]["S"]
    outcome = "partial"
    progress = 0
    for raw in case["frames"]:
        frame = h(raw)
        _, kind, fragment, t, s = wire.CLAIM_HEADER.unpack_from(frame)
        if t != serial or s != submission:
            continue
        deadline = message.deadline
        try:
            payload = message.feed(K(kind), fragment, frame[10:], progress / 10)
        except errors.Sec2FragmentError:
            outcome = "End 03"
            break
        if message.deadline != deadline:
            progress += 1
        if payload is not None:
            outcome = "complete"
    assert [outcome, progress] == case["expect"]


@pytest.mark.parametrize("kind", [K.SHARE_B, K.CONFIRM_B, K.MISMATCH])
async def test_bad_attempt_never_stages(peer, store, kind, monkeypatch):
    original = peer.reply

    def corrupt(response, body):
        if response == kind:
            body = b"\x02" + body[1:]
        original(response, body)

    monkeypatch.setattr(peer, "reply", corrupt)
    async with opendisplay.connect(transport=peer, key_store=store) as dev:
        flow = await dev.security.claim()
        await flow.start()
        with pytest.raises(errors.Sec2FragmentError):
            await flow.submit("111111" if kind == K.MISMATCH else "004729")
    assert not store.pending_claims(peer.uid) and peer.events[-1] == "cancel"


@pytest.mark.parametrize("auth", [1, 4])
async def test_no_positive_readiness_never_promotes(peer, store, auth):
    peer.receipt = "lost"
    peer.readiness = auth
    async with opendisplay.connect(transport=peer, key_store=store) as dev:
        flow = await dev.security.claim()
        await flow.start()
        with pytest.raises(claim.OwnershipUnconfirmed):
            await flow.submit("004729")
    assert peer.now == (30 if auth == 1 else 1)
    assert not peer.handshake_starts and not store.confirmed(owner_slot(peer.uid))
    assert len(store.pending_claims(peer.uid)) == 1


def test_system_provider_selection(monkeypatch, tmp_path):
    from types import SimpleNamespace

    from opendisplay.sec2 import _p256

    platform = SimpleNamespace(
        platform="win32", base_prefix=str(tmp_path), implementation=SimpleNamespace(name="cpython")
    )
    monkeypatch.setattr(_p256, "sys", platform)
    loader = Mock()
    loader.return_value.OPENSSL_version_major.return_value = 3
    monkeypatch.setattr(_p256._ffi, "dlopen", loader)
    with pytest.raises(errors.Sec2Error):
        _p256.backend.__wrapped__()
    loader.assert_not_called()
    dll = tmp_path / "DLLs" / "libcrypto-3.dll"
    dll.parent.mkdir()
    dll.touch()
    assert _p256.backend.__wrapped__() is loader.return_value
    loader.assert_called_once_with(str(dll))
    platform.platform = "darwin"
    with pytest.raises(errors.Sec2Error):
        _p256.backend.__wrapped__()


async def test_cancel_at_context_exit(peer, store):
    async with opendisplay.connect(transport=peer, key_store=store) as dev:
        flow = await dev.security.claim()
        await flow.start()
        with pytest.raises(errors.Sec2Error):
            await flow.discover()
        with pytest.raises(errors.Sec2Error):
            await dev.security.claim()
    await flow.abort()
    assert peer.events == ["discover", "start", "draw", "ready", "cancel"]


async def test_interleaved_pending_and_late_replies(peer, store, monkeypatch):
    original = peer.reply

    def reordered(kind, body):
        if kind == K.RECEIPT:
            original(K.AUTH, b"\3")
        original(kind, body)

    monkeypatch.setattr(peer, "reply", reordered)
    async with opendisplay.connect(transport=peer, key_store=store) as dev:
        flow = await dev.security.claim()
        await flow.start()
        assert not await flow.submit("123456")
        peer._queue.extend(wire.claim_frames(K.MISMATCH, 2, 1, b"\1\2"))
        peer._queue.extend(wire.claim_frames(K.END, 1, 0, b"\3\0\0"))
        assert await flow.submit("004729")
    assert peer.handshake_starts == 1 and "readiness" not in peer.events


async def test_changed_discovery_identity_stops_before_start(peer, store, monkeypatch):
    original = peer.reply

    def changed(kind, body):
        if kind == K.STATUS:
            body = body[:9] + bytes([body[9] ^ 1]) + body[10:]
        original(kind, body)

    monkeypatch.setattr(peer, "reply", changed)
    async with opendisplay.connect(transport=peer, key_store=store) as dev:
        with pytest.raises(errors.Sec2Error, match="UID"):
            await dev.security.claim()
    assert peer.events == ["discover"]


async def test_late_stage_never_hands_off_commit(peer, store, monkeypatch):
    stage = store.stage_claim

    def late(record):
        stage(record)
        peer.advance(14)

    monkeypatch.setattr(store, "stage_claim", late)
    async with opendisplay.connect(transport=peer, key_store=store) as dev:
        flow = await dev.security.claim()
        await flow.start()
        with pytest.raises(OpenDisplayTimeoutError):
            await flow.submit("004729")
    assert peer.events[-1] == "cancel" and "commit" not in peer.events


async def test_ready_timestamp_is_first_fragment(peer, store, monkeypatch):
    original = peer.read_response

    async def delayed(timeout):
        frame = await original(timeout)
        if frame[:4] == b"\x00\x59\x84\x81":
            peer.advance(0.5)
        return frame

    async with opendisplay.connect(transport=peer, key_store=store) as dev:
        flow = await dev.security.claim()
        monkeypatch.setattr(peer, "read_response", delayed)
        await flow.start()
        assert flow.remaining == 117.5


async def test_direct_route_and_notification_time(monkeypatch):
    from types import SimpleNamespace

    from opendisplay.transport.connection import BLEConnection

    connection = BLEConnection("AA:BB:CC:DD:EE:FF")
    assert not connection.direct_ble
    connection._client = SimpleNamespace(_backend=object())
    assert not connection.direct_ble
    backend = type("BleakClientBlueZDBus", (), {"__module__": "bleak.backends.bluezdbus.client"})
    connection._client = SimpleNamespace(_backend=backend())
    assert connection.direct_ble
    monkeypatch.setattr(claim, "claim_time", lambda: 7.25)
    connection._notification_callback(None, bytearray.fromhex(V["wire"]["Ready"]["frames"][0]))
    assert (await connection.read_response(timeout=0)).arrived == 7.25
    with pytest.raises(OpenDisplayTimeoutError):
        await connection.read_response(timeout=0)


async def test_claimed_refusal_polls_until_status_confirms_auth_ready(peer, store, monkeypatch):
    peer.refuse = claim.Eligibility.CLAIMED

    async def advance(seconds):
        peer.advance(seconds)

    monkeypatch.setattr(claim.asyncio, "sleep", advance)
    async with opendisplay.connect(transport=peer, key_store=store) as dev:
        flow = await dev.security.claim()
        refused = await flow.start()
        assert refused.reason == claim.Eligibility.CLAIMED and refused.auth != 2
        peer.reason, peer.auth = 3, 1
        assert (await flow.refresh()).auth == 1
        peer.auth = 2
        assert (await flow.refresh()).auth == 2
        assert (await flow.refresh()).auth == 2
        assert peer.now == 1
        assert peer.events == ["discover", "start", "discover", "discover"]


@pytest.mark.parametrize("queued", [True, False])
async def test_receipt_queued_before_or_during_failed_readiness_write(peer, store, monkeypatch, queued):
    original = peer.write_command
    peer.receipt = "valid" if queued else "lost"
    polls = []

    async def write(data, **kwargs):
        if data[:3] == b"\x00\x59\x07":
            polls.append(peer.now)
            if not queued:
                peer.receipt = "valid"
                peer.reply(K.RECEIPT, peer.installation.receipt)
            raise OpenDisplayTimeoutError("Readiness write timed out")
        await original(data, **kwargs)
        if queued and data[:4] == b"\x00\x59\x06\x83":
            peer.advance(1.1)

    monkeypatch.setattr(peer, "write_command", write)
    async with opendisplay.connect(transport=peer, key_store=store) as dev:
        flow = await dev.security.claim()
        await flow.start()
        assert await flow.submit("004729")
        assert dev.security.sec2_session_open and peer.handshake_starts == 1
        assert polls == ([] if queued else [1.0])
        assert peer.events.count("commit") == 1 and "cancel" not in peer.events


async def test_lost_readiness_write_retries_on_original_link(peer, store, monkeypatch):
    original = peer.write_command
    peer.receipt = "lost"
    polls = []

    async def write(data, **kwargs):
        if data[:3] == b"\x00\x59\x07":
            polls.append(peer.now)
            if len(polls) == 1:
                raise OpenDisplayTimeoutError("Readiness write timed out")
        await original(data, **kwargs)

    monkeypatch.setattr(peer, "write_command", write)
    async with opendisplay.connect(transport=peer, key_store=store) as dev:
        flow = await dev.security.claim()
        await flow.start()
        assert await flow.submit("004729")
        assert polls == [1.0, 2.0]
        assert peer.handshake_starts == 1 and peer.events.count("commit") == 1


@pytest.mark.parametrize("outcome", ["pending", "ready", "timeout"])
async def test_slow_commit_foreground_wait(peer, store, monkeypatch, outcome):
    vector = V["host_wait_ms"]
    peer.now = vector["click"] / 1000
    peer.receipt = "lost"
    peer.readiness = 1 if outcome == "pending" else 3
    stage, write, wait = store.stage_claim, peer.write_command, asyncio.wait
    release = asyncio.Event()
    waits, polls = [], []

    def staged(record):
        stage(record)
        peer.advance((vector["Tsend"] - vector["click"]) / 1000)

    async def slow(data, **kwargs):
        if data[:4] == b"\0Y\6\0":
            await release.wait()
            if outcome == "timeout":
                raise OpenDisplayTimeoutError("send timeout")
        if data[:3] == b"\0Y\7":
            polls.append(peer.now * 1000)
        await write(data, **kwargs)

    async def elapsed(tasks, *, timeout=None, **kwargs):
        if timeout is None:
            return await wait(tasks, **kwargs)
        assert timeout <= 0.25
        if not waits or waits[-1][1] != flow.recovery_wait:
            waits.append((peer.now, flow.recovery_wait))
        peer.advance(3 if peer.now == 4 else timeout)  # suspend while the first timer is armed
        return set(), set(tasks)

    monkeypatch.setattr(store, "stage_claim", staged)
    monkeypatch.setattr(peer, "write_command", slow)
    monkeypatch.setattr(asyncio, "wait", elapsed)
    async with opendisplay.connect(transport=peer, key_store=store) as dev:
        flow = await dev.security.claim()
        await flow.start()
        with pytest.raises(claim.OwnershipUnconfirmed):
            await flow.submit("004729")
        assert waits == [(4, False), (9, True)]
        assert peer.now * 1000 == vector["wait"][3][0]
        assert flow.reconciling and not polls and len(store.pending_claims(peer.uid)) == 1
        with pytest.raises(errors.Sec2Error):
            await dev.security.claim()
        peer.advance(vector["send_complete"] / 1000 - peer.now)
        release.set()
        if outcome == "ready":
            assert await flow.wait_for_verification()
            assert polls == [vector["send_complete"]] and peer.handshake_starts == 1
            assert dev.security.sec2_session_open and not store.pending_claims(peer.uid)
        else:
            with pytest.raises(claim.OwnershipUnconfirmed):
                await flow.wait_for_verification()
            assert polls == (vector["pending_polls"] if outcome == "pending" else [])
            if outcome == "pending":
                peer.advance(1)
                assert peer.now == vector["click"] / 1000 + 31
                for raw in wire.claim_frames(K.RECEIPT, peer._serial, peer.attempts, peer.installation.receipt):
                    frame = _ClaimFrame(raw)
                    frame.arrived = peer.now
                    peer._queue.append(frame)
                assert peer._queue[0].arrived == 32
                await asyncio.sleep(0)
                with pytest.raises(claim.OwnershipUnconfirmed):
                    await flow.wait_for_verification()
            assert len(store.pending_claims(peer.uid)) == 1 and not peer.handshake_starts
        assert not flow.reconciling
        assert flow.missed_poll_target
    assert peer.events.count("commit") == int(outcome != "timeout")
    assert "cancel" not in peer.events and peer.events.count("start") == 1


@pytest.mark.parametrize("refused", [False, True])
async def test_advisory_expiry_retires_correlation(peer, store, refused):
    if refused:
        peer.refuse = 2
    else:
        peer.reason, peer.auth = 2, 4
    async with opendisplay.connect(transport=peer, key_store=store) as dev:
        flow = await dev.security.claim()
        if refused:
            assert (await flow.start()).reason is claim.Eligibility.CHECKING
        peer.advance(363)
        with pytest.raises(OpenDisplayTimeoutError):
            await flow.refresh()
        assert peer.now == 364
        peer.reply(K.RECOVERY, bytes(4))
        with pytest.raises(errors.Sec2Error):
            await flow.refresh()
        assert peer.events == (["discover", "start"] if refused else ["discover"])
        peer.reason, peer.auth = 3, 2
        assert (await flow.discover()).reason is claim.Eligibility.CLAIMED


@pytest.mark.parametrize("ready_at", [9, 29])
async def test_foreground_timeout_does_not_interrupt_reserved_handshake(peer, store, monkeypatch, ready_at):
    authenticate, read = claim.authenticate, peer.read_response
    release = asyncio.Event()

    async def delayed(timeout):
        frame = await read(timeout)
        if frame[:4] == b"\0Y\x88\0":
            peer.advance(ready_at)
        return frame

    async def verifying(*args, **kwargs):
        session = await authenticate(*args, **kwargs)
        peer.advance(1)
        await release.wait()
        peer.advance(1)
        return session

    monkeypatch.setattr(claim, "authenticate", verifying)
    monkeypatch.setattr(peer, "read_response", delayed)
    async with opendisplay.connect(transport=peer, key_store=store) as dev:
        flow = await dev.security.claim()
        await flow.start()
        with pytest.raises(claim.OwnershipUnconfirmed):
            await flow.submit("004729")
        assert flow.phase is claim.Phase.VERIFYING and peer.handshake_starts == 1
        await dev.security.abort_claim()
        observer = asyncio.create_task(flow.wait_for_verification())
        await asyncio.sleep(0)
        observer.cancel()
        with pytest.raises(asyncio.CancelledError):
            await observer
        release.set()
        if ready_at == 9:
            assert await flow.wait_for_verification()
            assert dev.security.sec2_session_open
        else:
            with pytest.raises(claim.OwnershipUnconfirmed):
                await flow.wait_for_verification()
            assert len(store.pending_claims(peer.uid)) == 1
        assert peer.now == ready_at + 2
    assert "readiness" not in peer.events and "cancel" not in peer.events
