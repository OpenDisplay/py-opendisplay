"""Durable credential selection across restarts and competing writers."""

import json
import os
import subprocess
import sys
from dataclasses import replace

import pytest

from opendisplay.sec2.errors import Sec2StorageError
from opendisplay.sec2.keystore import JsonFileKeyStore, PendingClaim, owner_slot, promotion_check

UID = bytes(range(8))
SLOT = owner_slot(UID)
ACTIVE = b"a" * 16


def candidate(n):
    return PendingClaim(UID, bytes([n]) * 28, bytes([n]) * 16)


@pytest.fixture
def store(tmp_path):
    return JsonFileKeyStore(tmp_path / "keys.json")


def test_old_snapshot(store):
    claim = candidate(1)
    document = {
        "format": 1,
        "devices": {"OD": {"name": "OD", "uid": UID.hex(), "confirmed": ACTIVE.hex(), "candidates": []}},
        "pending_claims": {SLOT: [{"transaction": claim.transaction.hex(), "key": claim.key.hex()}]},
    }
    store.path.write_text(json.dumps(document))
    store.path.chmod(0o600)
    active = store.recovery_step(UID)
    assert active.key == ACTIVE and active.transaction is None
    store.confirm_recovery(active)
    assert store.pending_claims(UID) == [claim]
    assert store.confirmed("OD") == ACTIVE
    assert SLOT not in json.loads(store.path.read_text())["recovery"]
    store.promote_claim(store.pending_claims(UID)[0])
    assert store.confirmed("OD") is None and store.confirmed(SLOT) == claim.key


def test_exact_record(store):
    store.promote(SLOT, ACTIVE, uid=UID)
    store.add_candidate(SLOT, b"r" * 16, "rotation")
    older = store.stage_claim(candidate(1))
    selected = store.stage_claim(replace(candidate(2), key=older.key))
    later = store.stage_claim(candidate(3))
    with pytest.raises(Sec2StorageError):
        store.promote_claim(replace(selected, key=later.key))
    store.promote_claim(selected)
    assert store.pending_claims(UID) == [later, older]
    assert store.keys_to_try(SLOT) == [selected.key, b"r" * 16]


def test_restart_and_exhaustion(store):
    store.promote(SLOT, ACTIVE, uid=UID)
    pending = [store.stage_claim(candidate(n)) for n in range(1, 14)]
    active = store.recovery_step(UID)
    assert active.key == ACTIVE
    arrival = store.stage_claim(candidate(14))
    store.advance_recovery(active)
    with pytest.raises(Sec2StorageError):
        store.advance_recovery(active)
    for expected in reversed(pending):
        reopened = JsonFileKeyStore(store.path)
        step = reopened.recovery_step(UID)
        assert step.transaction == expected.transaction
        assert store.recovery_step(UID, restart=True) == step
        reopened.advance_recovery(step)
    assert JsonFileKeyStore(store.path).recovery_step(UID) is None
    assert store.pending_claims(UID) == [arrival, *reversed(pending)]
    restarted = store.recovery_step(UID, restart=True)
    assert restarted.key == ACTIVE
    with pytest.raises(Sec2StorageError):
        store.confirm_recovery(active)
    store.advance_recovery(restarted)
    assert store.recovery_step(UID).key == arrival.key


def test_oldest_match(store):
    for n in range(1, 13):
        store.stage_claim(candidate(n))
    for _ in range(11):
        store.advance_recovery(store.recovery_step(UID))
    reopened = JsonFileKeyStore(store.path)
    reopened.confirm_recovery(reopened.recovery_step(UID))
    assert store.confirmed(SLOT) == candidate(1).key
    assert len(store.pending_claims(UID)) == 11
    assert store.recovery_step(UID).transaction is None


@pytest.mark.parametrize("cut", ["before", "published", "readback"])
def test_interrupted_save(store, monkeypatch, cut):
    store.promote(SLOT, ACTIVE, uid=UID)
    store.stage_claim(candidate(1))
    store.advance_recovery(store.recovery_step(UID))
    step = store.recovery_step(UID)
    original = os.replace
    saves = []

    def interrupt(*args):
        saves.append(True)
        if cut == "before":
            raise OSError("full")
        original(*args)
        if cut == "published":
            raise OSError("interrupted")

    monkeypatch.setattr(os, "replace", interrupt)
    if cut == "readback":
        monkeypatch.setattr(store, "confirmed", lambda _: None)
    with pytest.raises(Sec2StorageError):
        store.confirm_recovery(step)
    assert len(saves) == 1
    reopened = JsonFileKeyStore(store.path)
    if cut == "before":
        assert reopened.confirmed(SLOT) == ACTIVE
        assert reopened.recovery_step(UID) == step
    else:
        assert reopened.confirmed(SLOT) == step.key
        assert reopened.pending_claims(UID) == []
        assert SLOT not in json.loads(store.path.read_text())["recovery"]


def test_late_readback(store):
    selected = store.stage_claim(candidate(1))

    def check():
        if store.confirmed(SLOT):
            raise Sec2StorageError("expired")

    token = promotion_check.set(check)
    try:
        with pytest.raises(Sec2StorageError, match="expired"):
            store.promote_claim(selected)
    finally:
        promotion_check.reset(token)
    assert store.confirmed(SLOT) == selected.key
    assert not store.pending_claims(UID)


def test_other_process_promoted(store):
    stale = store.stage_claim(candidate(1))
    store.stage_claim(candidate(2))
    subprocess.run(
        [
            sys.executable,
            "-c",
            """
import sys
from opendisplay.sec2.keystore import JsonFileKeyStore
store = JsonFileKeyStore(sys.argv[1])
store.promote_claim(store.pending_claims(bytes(range(8)))[0])
""",
            str(store.path),
        ],
        check=True,
        timeout=10,
    )
    with pytest.raises(Sec2StorageError):
        store.promote_claim(stale)
    assert store.confirmed(SLOT) == candidate(2).key
    assert store.pending_claims(UID) == [stale]


def test_rotation_invalidates_selection_even_after_restoring_owner(store):
    store.promote(SLOT, ACTIVE, uid=UID)
    selected = store.stage_claim(candidate(1))
    store.owner_update(SLOT, UID)(SLOT, b"x" * 16)
    store.owner_update(SLOT, UID)(SLOT, ACTIVE)
    with pytest.raises(Sec2StorageError):
        store.promote_claim(selected)
    with pytest.raises(Sec2StorageError):
        store.discard_claim(selected, accept_loss_of_access=True)
    assert store.pending_claims(UID) == [selected]
