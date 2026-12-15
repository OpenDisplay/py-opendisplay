"""Run OpenDisplay protocol 80456af credential cases against isolated, reopened stores."""

from __future__ import annotations

import asyncio
import json
import subprocess
import sys
import threading
from pathlib import Path
from unittest.mock import Mock

import pytest
from refdevice import ClaimPeer

import opendisplay
from opendisplay.exceptions import NoStoredConfigError
from opendisplay.sec2 import claim, wire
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
    peer.receipt = "lost"
    peer.fail_auth = True
    async with opendisplay.connect(transport=peer, key_store=store) as dev:
        flow = await dev.security.claim()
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
        for mode in ("storage", "permissions"):
            async with opendisplay.connect(transport=peer, key_store=store) as dev:
                flow = await dev.security.claim()
                with monkeypatch.context() as patch:
                    if mode == "storage":
                        patch.setattr(store, "_save", Mock(side_effect=Sec2StorageError("full")))
                    else:
                        store.path.write_text('{"format":1,"devices":{}}')
                        store.path.chmod(0o644)
                    with pytest.raises(Sec2StorageError):
                        await flow.start()
        assert "start" not in peer.events
    elif case == "stage-failure":
        for operation in ("_save", "pending_claims"):
            async with opendisplay.connect(transport=peer, key_store=store) as dev:
                flow = await dev.security.claim()
                await flow.start()
                with monkeypatch.context() as patch:
                    patch.setattr(store, operation, Mock(side_effect=Sec2StorageError("failure")))
                    with pytest.raises(Sec2StorageError):
                        await flow.submit("004729")
        assert peer.events.count("cancel") == 2 and "commit" not in peer.events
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
            flow = await dev.security.claim()
            await flow.start()
            task = asyncio.create_task(flow.submit("004729"))
            try:
                assert await asyncio.to_thread(entered.wait, 5)
                await flow.abort()
                reopen(store).stage_claim(B)
            finally:
                release.set()
            with pytest.raises(asyncio.CancelledError):
                await task
            assert await asyncio.to_thread(complete.wait, 5)
        assert "commit" not in peer.events and peer.events.count("cancel") == 1
        assert B in reopen(store).pending_claims(B.uid)
    elif case == "commit-first":
        original = peer.write_command

        async def write(data, **kwargs):
            if data[:3] == b"\0Y\6":
                await flow.abort()
            await original(data, **kwargs)

        peer.receipt = "lost"
        peer.fail_auth = True
        async with opendisplay.connect(transport=peer, key_store=store) as dev:
            flow = await dev.security.claim()
            await flow.start()
            monkeypatch.setattr(peer, "write_command", write)
            with pytest.raises(claim.OwnershipUnconfirmed):
                await flow.submit("004729")
        assert peer.events.count("commit") == 1 and "cancel" not in peer.events
        assert reopen(store).pending_claims(B.uid)[0].key == peer.k_dev
        await protected(store, peer)
        assert not reopen(store).pending_claims(B.uid)
    elif case in ("uncertain-discard", "verified-replacement", "capacity"):
        old = await uncertain(store, peer)
        peer.k_dev = None
        if case == "capacity":
            async with opendisplay.connect(transport=peer, key_store=store) as dev:
                flow = await dev.security.claim()
                await flow.start()
                monkeypatch.setattr(store, "_save", Mock(side_effect=Sec2StorageError("full")))
                with pytest.raises(Sec2StorageError):
                    await flow.submit("004729")
            assert reopen(store).pending_claims(B.uid) == [old]
            assert peer.events.count("commit") == 1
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
            assert not reopen(store).pending_claims(B.uid)
            assert reopen(store).confirmed(owner_slot(B.uid)) == new.key
            await protected(store, peer)
    elif case == "reserved-hello":
        store.stage_claim(A)
        original = peer.request

        def both(kind, body):
            original(kind, body)
            if kind == wire.ClaimKind.COMMIT:
                assert len(store.pending_claims(B.uid)) == 2
                assert not store.confirmed(owner_slot(B.uid))
                peer.reply(wire.ClaimKind.AUTH, b"\3")

        monkeypatch.setattr(peer, "request", both)
        async with opendisplay.connect(transport=peer, key_store=store) as dev:
            flow = await dev.security.claim()
            await flow.start()
            assert await flow.submit("004729")
        assert peer.handshake_starts == 1 and not store.pending_claims(B.uid)
        assert reopen(store).confirmed(owner_slot(B.uid)) == peer.k_dev
    elif case == "promotion-interrupted":
        store.stage_claim(B)
        peer.k_dev = B.key
        for field in ("uid", "confirmed"):
            with monkeypatch.context() as patch:
                patch.setattr(store, field, Mock(return_value=bytes(8)))
                with pytest.raises(Sec2StorageError):
                    store.promote_claim(B)
            assert reopen(store).pending_claims(B.uid) == [B]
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
            flow = await dev.security.claim()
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
        flow = await dev.security.claim()
        await flow.start()
        assert await flow.submit("004729")
    other = ClaimPeer(uid=C.uid, k_dev=C.key, name="RENAMED")
    await protected(store, other)
    await protected(store, peer)
    assert store.confirmed(original) == C.key and store.uid(original) == C.uid
    assert store.confirmed(owner_slot(B.uid)) == peer.k_dev
