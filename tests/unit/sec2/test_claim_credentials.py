"""Run OpenDisplay protocol 6fbe162 credential cases against isolated, reopened stores."""

from __future__ import annotations

import asyncio
import json
import os
import stat
import subprocess
import sys
import threading
from pathlib import Path
from unittest.mock import Mock

import pytest
from refdevice import ClaimPeer

import opendisplay
from opendisplay.exceptions import NoStoredConfigError
from opendisplay.sec2 import claim
from opendisplay.sec2.errors import Sec2KeyRequiredError, Sec2StorageError
from opendisplay.sec2.keystore import JsonFileKeyStore, PendingClaim, owner_slot

CASES = json.loads((Path(__file__).parents[2] / "fixtures/ble_claim_credentials.json").read_text())
A, B, C = (
    PendingClaim(*(bytes.fromhex(record[name]) for name in ("uid", "transaction", "owner")))
    for record in CASES["records"].values()
)


@pytest.fixture
def store(tmp_path):
    return JsonFileKeyStore(tmp_path / "keys.json")


@pytest.fixture
def peer(monkeypatch):
    device = ClaimPeer(uid=B.uid)
    monkeypatch.setattr(claim, "claim_time", lambda: device.now)
    return device


def reopen(store):
    return JsonFileKeyStore(store.path)


async def protected(store, peer):
    async with opendisplay.connect(transport=peer, key_store=reopen(store)) as dev:
        assert dev.security.sec2_session_open
        with pytest.raises(NoStoredConfigError):
            await dev.config.read()
        assert peer.written[-1][:2] == b"\0@" and len(peer.written[-1]) == 18


async def uncertain(store, peer):
    peer.fail_auth = True
    async with opendisplay.connect(transport=peer, key_store=store) as dev:
        flow = await dev.security.claim(selected_at=claim.claim_time())
        await flow.start()
        with pytest.raises(claim.OwnershipUnconfirmed):
            await flow.submit("004729")
        assert flow.phase == claim.Phase.UNCONFIRMED
    peer.fail_auth = False
    record = reopen(store).pending_claims(peer.uid)[0]
    assert record.key == peer.k_dev and record.uid == peer.uid
    return record


@pytest.mark.parametrize("case", [row["id"] for row in CASES["cases"]])
async def test_store_cases(case, store, peer, monkeypatch):
    if case == "unavailable":
        for mode in ("storage", "invalid-json"):
            async with opendisplay.connect(transport=peer, key_store=store) as dev:
                flow = await dev.security.claim(selected_at=claim.claim_time())
                with monkeypatch.context() as patch:
                    if mode == "storage":
                        patch.setattr(store, "_save", Mock(side_effect=Sec2StorageError("full")))
                    else:
                        store.path.write_text("{invalid")
                    with pytest.raises(Sec2StorageError):
                        await flow.start()
        assert "start" not in peer.events
        assert store.path.read_text() == "{invalid"
    elif case == "stage-failure":
        for operation in ("_save", "pending_claims"):
            async with opendisplay.connect(transport=peer, key_store=store) as dev:
                flow = await dev.security.claim(selected_at=claim.claim_time())
                await flow.start()
                with monkeypatch.context() as patch:
                    patch.setattr(store, operation, Mock(side_effect=Sec2StorageError("failure")))
                    with pytest.raises(Sec2StorageError):
                        await flow.submit("004729")
        assert "finish" not in peer.events
        assert not reopen(store).confirmed(owner_slot(B.uid))
    elif case == "abort-first":
        entered, release, complete = threading.Event(), threading.Event(), threading.Event()
        stage = store.stage_claim

        def slow(record):
            entered.set()
            assert release.wait(5)
            stage(record)
            complete.set()

        monkeypatch.setattr(store, "stage_claim", slow)
        async with opendisplay.connect(transport=peer, key_store=store) as dev:
            flow = await dev.security.claim(selected_at=claim.claim_time())
            await flow.start()
            task = asyncio.create_task(flow.submit("004729"))
            try:
                assert await asyncio.to_thread(entered.wait, 5)
                await flow.abort()
                reopen(store).stage_claim(B)
            finally:
                release.set()
            with pytest.raises(claim.Sec2Error):
                await task
            assert await asyncio.to_thread(complete.wait, 5)
        assert "finish" not in peer.events
        assert B in reopen(store).pending_claims(B.uid)
    elif case == "finish-first":
        original = peer.write_command

        async def write(data, **kwargs):
            if data[:3] == b"\0V\2":
                await original(data, **kwargs)
                await flow.abort()
                return
            await original(data, **kwargs)

        peer.fail_auth = True
        async with opendisplay.connect(transport=peer, key_store=store) as dev:
            flow = await dev.security.claim(selected_at=claim.claim_time())
            await flow.start()
            monkeypatch.setattr(peer, "write_command", write)
            with pytest.raises(claim.OwnershipUnconfirmed):
                await flow.submit("004729")
        assert peer.events.count("finish") == 1 and "cancel" not in peer.events
        assert reopen(store).pending_claims(B.uid)[0].key == peer.k_dev
        await protected(store, peer)
        assert not reopen(store).pending_claims(B.uid)
    elif case in ("uncertain-discard", "verified-replacement", "capacity"):
        old = await uncertain(store, peer)
        peer.k_dev = None
        if case == "capacity":
            async with opendisplay.connect(transport=peer, key_store=store) as dev:
                flow = await dev.security.claim(selected_at=claim.claim_time())
                await flow.start()
                monkeypatch.setattr(store, "_save", Mock(side_effect=Sec2StorageError("full")))
                with pytest.raises(Sec2StorageError):
                    await flow.submit("004729")
            assert reopen(store).pending_claims(B.uid) == [old]
            assert peer.events.count("finish") == 1
            return
        new = await uncertain(store, peer)
        assert new.transaction != old.transaction and new.key != old.key
        assert reopen(store).pending_claims(B.uid) == [new, old]
        if case == "uncertain-discard":
            with pytest.raises(Sec2StorageError, match="lose access"):
                store.discard_claim(old, accept_loss_of_access=False)
            store.discard_claim(old, accept_loss_of_access=True)
            assert reopen(store).pending_claims(B.uid) == [new]
        else:
            await protected(store, peer)
            assert reopen(store).pending_claims(B.uid) == [old]
            assert reopen(store).confirmed(owner_slot(B.uid)) == new.key
            await protected(store, peer)
    elif case == "draft-upgrade":
        for upgraded in (False, True):
            copy = JsonFileKeyStore(store.path.parent / f"{upgraded}.json")
            # Format written before the draft Commit, with no receipt or recovery pass.
            copy.path.write_text(
                json.dumps(
                    {
                        "format": 1,
                        "devices": {},
                        "pending_claims": {
                            owner_slot(A.uid): [{"transaction": A.transaction.hex(), "key": A.key.hex()}]
                        },
                    }
                )
            )
            copy.path.chmod(0o600)
            peer.k_dev = A.key
            if not upgraded:
                from refdevice import RefDevice

                await protected(copy, RefDevice(uid=A.uid, k_dev=A.key))
            else:
                await protected(copy, peer)
            assert reopen(copy).confirmed(owner_slot(A.uid)) == A.key
    elif case == "installation-hello":
        store.stage_claim(A)
        original = peer.write_command

        async def check_hello(data, **kwargs):
            if data[:3] == b"\0V\1":
                assert len(store.pending_claims(B.uid)) == 2
                assert not store.confirmed(owner_slot(B.uid))
            await original(data, **kwargs)

        monkeypatch.setattr(peer, "write_command", check_hello)
        async with opendisplay.connect(transport=peer, key_store=store) as dev:
            flow = await dev.security.claim(selected_at=claim.claim_time())
            await flow.start()
            assert await flow.submit("004729")
        assert peer.handshake_starts == 1 and store.pending_claims(B.uid) == [A]
        assert reopen(store).confirmed(owner_slot(B.uid)) == peer.k_dev
    elif case == "promotion-interrupted":
        peer.k_dev = B.key
        for field in ("uid", "confirmed"):
            selected = store.stage_claim(B)
            with monkeypatch.context() as patch:
                patch.setattr(store, field, Mock(return_value=bytes(8)))
                with pytest.raises(Sec2StorageError):
                    store.promote_claim(selected)
            assert not reopen(store).pending_claims(B.uid)
            assert reopen(store).confirmed(owner_slot(B.uid)) == B.key
        await protected(store, peer)
        assert not reopen(store).pending_claims(B.uid)
    elif case in ("same-name", "same-mac"):
        other = ClaimPeer(uid=C.uid, k_dev=C.key)
        store.stage_claim(C)
        await protected(store, other)
        assert peer.device_name == other.device_name
        if case == "same-mac":
            peer.mac_address = other.mac_address = "AA:BB:CC:DD:EE:FF"
            peer.k_dev = B.key
            with pytest.raises(Sec2KeyRequiredError):
                async with opendisplay.connect(transport=peer, key_store=reopen(store)):
                    pytest.fail("Identity was transferred")
            assert peer.handshake_starts == 0
            await protected(store, other)
            return
        async with opendisplay.connect(transport=peer, key_store=store) as dev:
            flow = await dev.security.claim(selected_at=claim.claim_time())
            await flow.start()
            assert await flow.submit("004729")
        for name in (peer.device_name, "RENAMED"):
            peer.device_name = name
            for device in (other, peer):
                assert not reopen(store).pending_claims(device.uid)
                await protected(store, device)
    elif case == "changed-uid":
        record = await uncertain(store, peer)
        peer.uid = C.uid
        with pytest.raises(Sec2KeyRequiredError):
            async with opendisplay.connect(transport=peer, key_store=reopen(store)):
                pytest.fail("Unexpected authentication")
        assert peer.handshake_starts == 1
        assert reopen(store).pending_claims(B.uid) == [record]
    else:
        pytest.fail(f"Unimplemented P2 case {case}")


async def test_existing_json_store_allows_claim_and_recovery(store, peer):
    store.path.write_text('{"format":1,"devices":{}}')
    if os.name == "posix":
        store.path.parent.chmod(0o770)
        store.path.chmod(0o644)
    record = await uncertain(store, peer)
    await protected(store, peer)
    assert reopen(store).confirmed(owner_slot(peer.uid)) == record.key
    assert not reopen(store).pending_claims(peer.uid)


def test_full_index_in_fresh_process(store):
    for record in (A, B, C):
        store.stage_claim(record)
    subprocess.run(
        [
            sys.executable,
            "-c",
            """
import sys
from opendisplay.sec2.keystore import JsonFileKeyStore
store=JsonFileKeyStore(sys.argv[1])
uid=bytes.fromhex("000102aabbccddff")
new,old=store.pending_claims(uid)
assert old.transaction[0]==1 and new.transaction[0]==2
assert old.key==bytes(range(0x30,0x40)) and new.key==bytes(range(0x60,0x70))
assert store.pending_claims(uid[:-1]+b'\\xfe')[0].key==bytes(range(0x90,0xa0))
""",
            str(store.path),
        ],
        check=True,
        timeout=10,
    )


async def test_explicit_recovery_outside_ordinary_budget(peer, store):
    store.stage_claim(A)
    for i in range(4):
        store.stage_claim(PendingClaim(A.uid, bytes([i + 10]) * 28, bytes([i]) * 16))
    peer.k_dev = A.key
    async with opendisplay.connect(transport=peer, key_store=reopen(store), pending_claim=A) as dev:
        assert dev.security.sec2_session_open and peer.handshake_starts == 1
    assert len(store.pending_claims(A.uid)) == 4
    assert store.confirmed(owner_slot(A.uid)) == A.key
    peer.uid = C.uid
    with pytest.raises(claim.Sec2Error, match="matching pending claim"):
        async with opendisplay.connect(transport=peer, key_store=reopen(store), pending_claim=A):
            pytest.fail("Changed UID")
    assert peer.handshake_starts == 1


async def test_existing_named_owner_keeps_access_after_label_collision_and_rename(peer, store):
    original = peer.device_name
    store.promote(original, C.key, uid=C.uid)
    async with opendisplay.connect(transport=peer, key_store=store) as dev:
        flow = await dev.security.claim(selected_at=claim.claim_time())
        await flow.start()
        assert await flow.submit("004729")
    other = ClaimPeer(uid=C.uid, k_dev=C.key, name="RENAMED")
    await protected(store, other)
    await protected(store, peer)
    assert store.confirmed(original) == C.key and store.uid(original) == C.uid
    assert store.confirmed(owner_slot(B.uid)) == peer.k_dev


@pytest.mark.parametrize("source", ["confirmed", "candidate", "explicit"])
async def test_delayed_session_does_not_replace_new_owner(store, peer, monkeypatch, source):
    from opendisplay.device import security

    slot = owner_slot(A.uid)
    store.stage_claim(A)
    store.promote_claim(A)
    peer.k_dev = A.key if source == "confirmed" else C.key
    if source == "candidate":
        store.add_candidate(slot, C.key, "import")
    kwargs = {"encryption_key": opendisplay.DeviceKey(C.key)} if source == "explicit" else {}
    authenticate = security.authenticate

    async def delayed(*args, **kw):
        session = await authenticate(*args, **kw)
        newer = reopen(store)
        newer.stage_claim(B)
        newer.promote_claim(B)
        return session

    monkeypatch.setattr(security, "authenticate", delayed)
    async with opendisplay.connect(transport=peer, key_store=store, **kwargs):
        pass
    assert reopen(store).confirmed(slot) == B.key
    assert not reopen(store).pending_claims(B.uid)


async def test_promotion_deadline_preserves_pending_after_worker_returns(store, peer, monkeypatch):
    promote = store.promote_claim

    def late(record):
        peer.advance(180)
        promote(record)

    monkeypatch.setattr(store, "promote_claim", late)
    async with opendisplay.connect(transport=peer, key_store=store) as dev:
        flow = await dev.security.claim(selected_at=claim.claim_time())
        await flow.start()
        with pytest.raises(claim.OwnershipUnconfirmed):
            await flow.submit("004729")
        assert flow.phase is claim.Phase.UNCONFIRMED
    assert peer.handshake_starts == 1 and "cancel" not in peer.events
    assert reopen(store).pending_claims(B.uid)[0].key == peer.k_dev
    await protected(store, peer)


@pytest.mark.skipif(os.name != "posix", reason="POSIX directory locking")
async def test_promotion_cannot_wait_on_another_process_lock(store, peer, monkeypatch):
    import fcntl

    original = peer.write_command
    fd = os.open(store.path.parent, os.O_RDONLY)

    async def hold(data, **kwargs):
        await original(data, **kwargs)
        if data[:3] == b"\0V\2":
            fcntl.flock(fd, fcntl.LOCK_EX)

    monkeypatch.setattr(peer, "write_command", hold)
    try:
        async with opendisplay.connect(transport=peer, key_store=store) as dev:
            flow = await dev.security.claim(selected_at=claim.claim_time())
            await flow.start()
            with pytest.raises(claim.OwnershipUnconfirmed):
                await asyncio.wait_for(flow.submit("004729"), 2)
    finally:
        os.close(fd)
        monkeypatch.setattr(peer, "write_command", original)
    assert len(reopen(store).pending_claims(B.uid)) == 1
    await protected(store, peer)


@pytest.mark.parametrize("operation", ["rotate", "unclaim"])
@pytest.mark.parametrize("concurrent", ["replacement", "import"])
async def test_delayed_key_change_keeps_concurrent_credentials(store, peer, monkeypatch, operation, concurrent):
    peer.k_dev = A.key
    slot = owner_slot(A.uid)
    store.stage_claim(A)
    store.promote_claim(A)
    async with opendisplay.connect(transport=peer, key_store=store) as dev:
        read = peer.read_response

        async def replace(timeout):
            data = await read(timeout)
            if (operation == "rotate" and data[:3] == b"\x00\x56\x02") or (operation == "unclaim" and not peer.claimed):
                newer = reopen(store)
                if concurrent == "replacement":
                    newer.stage_claim(B)
                    newer.promote_claim(B)
                else:
                    newer.add_candidate(slot, C.key, "import")
            return data

        monkeypatch.setattr(peer, "read_response", replace)
        if operation == "rotate":
            rotated = await dev.security.rotate_key()
        else:
            await dev.security.unclaim()
    if concurrent == "replacement":
        assert reopen(store).confirmed(slot) == B.key
    elif operation == "rotate":
        assert reopen(store).confirmed(slot) == rotated
        assert reopen(store).keys_to_try(slot) == [rotated, C.key]
        reopen(store).add_candidate(slot, B.key, "import")
        await protected(store, peer)
    else:
        assert reopen(store).confirmed(slot) is None
        assert reopen(store).keys_to_try(slot) == [C.key]


@pytest.mark.parametrize("stall", ["entry", "owner", "published"])
async def test_blocked_promotion_worker_cannot_retire_pending_after_timeout(store, peer, monkeypatch, stall):
    # Time advances at receipt delivery, after all commit fragments were handed off.
    entered, release, finished = threading.Event(), threading.Event(), threading.Event()
    promote = store.promote_claim

    fsync = os.fsync
    replace = os.replace

    def pause():
        entered.set()
        assert release.wait(3)

    def sync(fd):
        fsync(fd)
        if stat.S_ISREG(os.fstat(fd).st_mode):
            pause()

    def publish(*args):
        replace(*args)
        pause()

    def blocked(record):
        try:
            if stall == "entry":
                pause()
            elif stall == "owner":
                monkeypatch.setattr(os, "fsync", sync)
            else:
                monkeypatch.setattr(os, "replace", publish)
            promote(record)
        finally:
            finished.set()

    async with opendisplay.connect(transport=peer, key_store=store) as dev:
        flow = await dev.security.claim(selected_at=claim.claim_time())
        await flow.start()
        monkeypatch.setattr(store, "promote_claim", blocked)
        try:
            with pytest.raises(claim.OwnershipUnconfirmed):
                await asyncio.wait_for(flow.submit("004729"), 1)
            assert flow.phase is claim.Phase.UNCONFIRMED and entered.is_set()
        finally:
            release.set()
        assert await asyncio.to_thread(finished.wait, 1)
    assert len(reopen(store).pending_claims(B.uid)) == (0 if stall == "published" else 1)
    assert reopen(store).confirmed(owner_slot(B.uid)) == (peer.k_dev if stall == "published" else None)
    assert list(store.path.parent.iterdir()) == [store.path]
    await protected(store, peer)


def test_replaced_candidate_is_not_promoted_by_stale_callback(store):
    slot = owner_slot(A.uid)
    store.add_candidate(slot, A.key, "import")
    update = store.owner_update(slot, A.uid)
    reopen(store).stage(slot, A.key, "rotation")
    update(slot, A.key)
    assert reopen(store).confirmed(slot) is None
    assert reopen(store).keys_to_try(slot) == [A.key]


async def test_full_store_before_finish_preserves_pass(store, peer, monkeypatch):
    slot = owner_slot(peer.uid)
    store.promote(slot, C.key, uid=peer.uid)
    store.stage_claim(A)
    store.stage_claim(B)
    store.advance_recovery(store.recovery_step(peer.uid))
    step = store.recovery_step(peer.uid)
    async with opendisplay.connect(transport=peer, key_store=store) as dev:
        flow = await dev.security.claim(selected_at=claim.claim_time())
        await flow.start()
        snapshot = store.path.read_bytes()
        with monkeypatch.context() as patch:
            patch.setattr(os, "replace", Mock(side_effect=OSError("full")))
            with pytest.raises(Sec2StorageError, match="full"):
                await flow.submit("004729")
    assert "finish" not in peer.events
    assert store.path.read_bytes() == snapshot
    reopened = reopen(store)
    assert reopened.confirmed(slot) == C.key
    assert reopened.pending_claims(peer.uid) == [B, A]
    assert reopened.recovery_step(peer.uid) == step


@pytest.mark.parametrize("imports", ["A", owner_slot(A.uid)])
async def test_legacy_login_still_uses_bound_import(store, peer, imports):
    store.promote(imports, C.key, uid=peer.uid)
    release = store.owner_update(imports, peer.uid)
    store.add_candidate(imports, A.key, "import")
    release(imports, None)
    store.promote("B", B.key, uid=peer.uid)
    peer.k_dev = A.key
    await protected(store, peer)
    assert peer.handshake_starts == 1
    assert store.confirmed(imports) == A.key


@pytest.mark.parametrize(
    ("path", "stop"),
    [
        (path, stop)
        for path in ("advance", "confirm", "explicit", "manual")
        for stop in ("cancel", "disconnect", "expire")
        if (path, stop) != ("explicit", "expire")
    ],
)
async def test_retired_recovery_cannot_publish(path, stop, store, peer, monkeypatch):
    from opendisplay.exceptions import OpenDisplayError
    from opendisplay.sec2.keystore import PromotionSnapshot

    peer.k_dev = A.key if path == "advance" else B.key
    store.stage_claim(B)
    store.recovery_step(B.uid)
    before = store.path.read_bytes()
    entered, release, finished = threading.Event(), threading.Event(), threading.Event()
    publish = PromotionSnapshot.publish

    def pause(snapshot, destination):
        entered.set()
        try:
            assert release.wait(5)
            publish(snapshot, destination)
        finally:
            finished.set()

    monkeypatch.setattr(PromotionSnapshot, "publish", pause)

    kwargs = {}
    if path == "explicit":
        kwargs["pending_claim"] = B
    elif path == "manual":
        kwargs["encryption_key"] = B.key
    if stop == "expire":
        kwargs["claim_selected_at"] = peer.now
        monkeypatch.setattr(opendisplay.device.api, "claim_time", lambda: peer.now)

    async def connect():
        async with opendisplay.connect(transport=peer, key_store=store, **kwargs):
            pytest.fail("retired session installed")

    task = asyncio.create_task(connect())
    try:
        assert await asyncio.to_thread(entered.wait, 3)
        if stop == "cancel":
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        elif stop == "disconnect":
            await peer.disconnect()
        else:
            peer.advance(180)
    finally:
        release.set()
    if stop != "cancel":
        with pytest.raises(OpenDisplayError):
            await task
    assert await asyncio.to_thread(finished.wait, 3)
    assert store.path.read_bytes() == before


def test_discard_paused_record_does_not_skip_next_key(store):
    store.stage_claim(A)
    store.stage_claim(B)
    step = store.recovery_step(B.uid)
    store.pause_recovery(step)
    current = store.pending_claims(B.uid)[0]
    assert current == B
    store.discard_claim(current, accept_loss_of_access=True)
    with pytest.raises(Sec2StorageError, match="No paused"):
        reopen(store).recovery_step(B.uid, paused_only=True)
    assert reopen(store).recovery_step(B.uid).key == A.key
