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


@pytest.mark.parametrize("change", ["start", "advance", "confirm"])
@pytest.mark.parametrize("replacement", [None, b"r" * 16])
def test_cursor_does_not_suppress_rotation_or_release(store, change, replacement):
    store.promote(SLOT, ACTIVE, uid=UID)
    store.stage_claim(candidate(1))
    if replacement:
        store.stage(SLOT, replacement, "rotation")
    other = JsonFileKeyStore(store.path)
    if change != "start":
        active = other.recovery_step(UID)
    update = store.owner_update(SLOT, UID)
    if change == "start":
        other.recovery_step(UID)
    elif change == "advance":
        other.advance_recovery(active)
    else:
        other.confirm_recovery(active)
    update(SLOT, replacement)
    assert other.confirmed(SLOT) == replacement
    assert other.pending_claims(UID) == [candidate(1)]
    assert SLOT not in json.loads(store.path.read_text())["recovery"]


@pytest.mark.parametrize("replacement", [None, b"r" * 16])
def test_owner_replaced_then_restored_blocks_update(store, replacement):
    store.promote(SLOT, ACTIVE, uid=UID)
    update = store.owner_update(SLOT, UID)
    store.promote(SLOT, b"x" * 16, uid=UID)
    store.promote(SLOT, ACTIVE, uid=UID)
    update(SLOT, replacement)
    assert store.confirmed(SLOT) == ACTIVE


@pytest.mark.parametrize("imports", ["A", SLOT])
def test_bound_imports_do_not_hide_named_owner(store, imports):
    imported = b"i" * 16
    document = {
        "format": 1,
        "devices": {
            imports: {
                "name": imports,
                "uid": UID.hex(),
                "confirmed": None,
                "candidates": [{"key": imported.hex(), "source": "import", "added": 1}],
            },
            "B": {"name": "B", "uid": UID.hex(), "confirmed": ACTIVE.hex(), "candidates": []},
        },
    }
    store.path.write_text(json.dumps(document))
    store.path.chmod(0o600)
    assert store.owner_index(UID) == imports
    active = store.recovery_step(UID)
    assert active.key == ACTIVE
    store.confirm_recovery(active)
    store.promote_claim(store.stage_claim(candidate(1)))
    assert store.confirmed("B") is None
    assert imported in store.keys_to_try(imports)
    assert store.owner_index(UID) == SLOT
    update = store.owner_update(SLOT, UID)
    if imports == SLOT:
        store.add_candidate(SLOT, b"j" * 16, "import")
    update(SLOT, None)
    assert store.owner_index(UID) == imports
    assert store.recovery_step(UID) is None


@pytest.mark.parametrize("discard", [True, False])
@pytest.mark.parametrize("stale", [True, False])
def test_original_staging_object(store, discard, stale):
    store.promote(SLOT, ACTIVE, uid=UID)
    claim = candidate(1)
    store.stage_claim(claim)
    reopened = JsonFileKeyStore(store.path)
    if stale:
        reopened.promote(SLOT, b"x" * 16, uid=UID)

    def finish():
        if discard:
            reopened.discard_claim(claim, accept_loss_of_access=True)
        else:
            reopened.promote_claim(claim)

    if stale:
        with pytest.raises(Sec2StorageError):
            finish()
        assert store.pending_claims(UID) == [claim]
        assert store.confirmed(SLOT) == b"x" * 16
    else:
        finish()
        assert not store.pending_claims(UID)
        assert store.confirmed(SLOT) == (ACTIVE if discard else claim.key)


@pytest.mark.parametrize("discard", [True, False])
@pytest.mark.parametrize("source", ["input", "readback", "reopened"])
def test_delayed_callback_cannot_mutate_restaged_claim(store, discard, source):
    original = candidate(1)
    readback = store.stage_claim(original)
    selected = {"input": original, "readback": readback, "reopened": store.pending_claims(UID)[0]}[source]

    def delayed():
        if discard:
            store.discard_claim(selected, accept_loss_of_access=True)
        else:
            store.promote_claim(selected)

    store.discard_claim(readback, accept_loss_of_access=True)
    fresh = JsonFileKeyStore(store.path).stage_claim(selected)
    with pytest.raises(Sec2StorageError, match="Stale"):
        delayed()
    assert store.pending_claims(UID) == [fresh]
    assert store.confirmed(SLOT) is None
    store.promote_claim(fresh)
    assert store.confirmed(SLOT) == original.key


@pytest.mark.parametrize("discard", [True, False])
def test_equivalent_paths_share_selection_only_for_same_store(store, discard):
    subdir = store.path.parent / "subdir"
    subdir.mkdir(mode=0o700)
    alias = JsonFileKeyStore(subdir / ".." / store.path.name)
    other = JsonFileKeyStore(subdir / store.path.name)
    claim = candidate(1)
    alias.promote(SLOT, ACTIVE, uid=UID)
    alias.stage_claim(claim)
    other.stage_claim(candidate(1))

    def finish(target):
        if discard:
            target.discard_claim(claim, accept_loss_of_access=True)
        else:
            target.promote_claim(claim)

    with pytest.raises(Sec2StorageError):
        finish(other)
    finish(store)
    assert not alias.pending_claims(UID)
    assert alias.confirmed(SLOT) == (ACTIVE if discard else claim.key)
    assert other.pending_claims(UID) == [claim]


def test_pause_only_authorizes_one_cursor_position(store):
    for i in (1, 2, 3):
        store.stage_claim(candidate(i))
    step = store.recovery_step(UID)
    store.pause_recovery(step)
    reopened = JsonFileKeyStore(store.path)
    paused = reopened.recovery_step(UID, paused_only=True)
    assert paused.transaction == step.transaction
    with pytest.raises(Sec2StorageError):
        reopened.advance_recovery(step)
    reopened.advance_recovery(paused)
    with pytest.raises(Sec2StorageError):
        reopened.recovery_step(UID, paused_only=True)
    assert len(reopened.pending_claims(UID)) == 3


@pytest.mark.parametrize("change", ["restage", "rebind", "forget", "other_owner"])
def test_saved_key_selection_rejects_stale_updates(store, change):
    store.promote(SLOT, ACTIVE, uid=UID)
    store.stage_claim(candidate(1))
    store.add_candidate("OD", candidate(2).key, "import")
    for _ in range(2):
        store.advance_recovery(store.recovery_step(UID))
    step = store.recovery_step(UID, name="OD")
    other = JsonFileKeyStore(store.path)
    if change == "restage":
        other.stage("OD", step.key, "rotation")
    elif change == "rebind":
        other.promote("OD", step.key, uid=b"another!")
    elif change == "forget":
        other.forget("OD")
    else:
        other.promote(SLOT, candidate(3).key, uid=UID)
    before = store.path.read_bytes()
    for operation in (store.confirm_recovery, store.advance_recovery, store.pause_recovery):
        with pytest.raises(Sec2StorageError):
            operation(step)
    assert store.path.read_bytes() == before


def test_saved_key_confirmation_preserves_concurrent_imports(store):
    store.stage_claim(candidate(1))
    store.add_candidate(SLOT, candidate(2).key, "import")
    store.advance_recovery(store.recovery_step(UID))
    selected = store.recovery_step(UID)
    JsonFileKeyStore(store.path).add_candidate(SLOT, candidate(3).key, "import")
    assert store.confirm_recovery(selected) == SLOT
    assert store.keys_to_try(SLOT) == [selected.key, candidate(3).key]
    assert store.pending_claims(UID) == [candidate(1)]


def test_discarding_one_duplicate_keeps_the_other_transaction_in_the_pass(store):
    first = store.stage_claim(candidate(1))
    second = store.stage_claim(replace(candidate(2), key=first.key))
    assert store.recovery_step(UID).transaction == second.transaction
    store.discard_claim(store.pending_claims(UID)[0], accept_loss_of_access=True)
    assert store.recovery_step(UID).transaction == first.transaction
    assert store.pending_claims(UID) == [first]


def test_refusing_one_duplicate_does_not_retry_or_remove_the_other_transaction(store):
    first = store.stage_claim(candidate(1))
    second = store.stage_claim(replace(candidate(2), key=first.key))
    store.advance_recovery(store.recovery_step(UID))
    assert store.recovery_step(UID) is None
    assert store.pending_claims(UID) == [second, first]
