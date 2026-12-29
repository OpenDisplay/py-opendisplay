"""A BUSY display is waited out while a pending claim is recovered, without spending the pass."""

from __future__ import annotations

import json

import pytest
from refdevice import ClaimPeer

import opendisplay
from opendisplay import redraw
from opendisplay.device import api
from opendisplay.exceptions import OpenDisplayConnectionError
from opendisplay.sec2 import claim, wire
from opendisplay.sec2.errors import RateLimitedError, Sec2BusyError, Sec2Error, Sec2UncorrelatedRefusal
from opendisplay.sec2.keystore import JsonFileKeyStore, PendingClaim, owner_slot

UID = ClaimPeer().uid
SLOT = owner_slot(UID)
OLDEST, MIDDLE, NEWEST = (PendingClaim(UID, bytes([n]) * 28, bytes([n]) * 16) for n in (1, 2, 3))


class Clock:
    """A fake clock that each sleep advances. ``on_sleep`` runs during the wait."""

    def __init__(self) -> None:
        self.now = 0.0
        self.sleeps: list[float] = []
        self.on_sleep = lambda: None

    async def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds
        self.on_sleep()


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> Clock:
    clock = Clock()
    monkeypatch.setattr(redraw, "_clock", lambda: clock.now)
    monkeypatch.setattr(redraw, "_sleep", clock.sleep)
    return clock


@pytest.fixture
def store(tmp_path) -> JsonFileKeyStore:
    store = JsonFileKeyStore(tmp_path / "keys.json")
    for record in (OLDEST, MIDDLE, NEWEST):
        store.stage_claim(record)
    return store


def _pass(store: JsonFileKeyStore) -> dict:
    return json.loads(store.path.read_text())["recovery"][SLOT]


async def _refused(peer: ClaimPeer, store: JsonFileKeyStore, error: type[Exception], **kwargs) -> None:
    with pytest.raises(error):
        async with opendisplay.connect(transport=peer, key_store=store, **kwargs):
            pytest.fail("entered")


async def test_busy_does_not_spend_the_three_key_budget(store, clock) -> None:
    peer = ClaimPeer(k_dev=OLDEST.key)
    peer.busy_replies = 4  # more than MAX_TRY

    async with opendisplay.connect(transport=peer, key_store=store) as dev:
        assert dev.security.sec2_session_open

    assert clock.sleeps == [10.0] * 4
    assert peer.handshake_starts == 4 + 3  # every pending key still got its turn
    assert store.confirmed(SLOT) == OLDEST.key
    assert [record.key for record in store.pending_claims(UID)] == [NEWEST.key, MIDDLE.key]


async def test_busy_past_the_deadline_leaves_the_pass_where_it_was(store, clock) -> None:
    peer = ClaimPeer(k_dev=NEWEST.key)
    peer.busy_replies = 99

    await _refused(peer, store, Sec2BusyError)

    assert peer.handshake_starts <= 6 and sum(clock.sleeps) <= 60.0
    assert _pass(store)["cursor"] == 0 and "paused" not in _pass(store)
    assert len(store.pending_claims(UID)) == 3

    peer.busy_replies = 0
    async with opendisplay.connect(transport=peer, key_store=JsonFileKeyStore(store.path)) as dev:
        assert dev.security.sec2_session_open


async def test_rate_limited_recovery_is_never_retried(store, clock) -> None:
    peer = ClaimPeer(k_dev=NEWEST.key)
    peer.busy_replies, peer.refusal = 1, wire.SecErr.RATE_LIMITED

    await _refused(peer, store, RateLimitedError)

    assert peer.handshake_starts == 1 and not clock.sleeps
    assert _pass(store)["cursor"] == 0


async def test_uncorrelated_refusal_after_busy_still_pauses(store, clock) -> None:
    class Uncorrelated(ClaimPeer):
        def _error(self, cmd_lo, sub, err):
            super()._error(cmd_lo, 0 if err == wire.SecErr.AUTH_FAILED else sub, err)

    peer = Uncorrelated(k_dev=OLDEST.key)
    peer.busy_replies = 1

    await _refused(peer, store, Sec2UncorrelatedRefusal)

    assert clock.sleeps == [10.0] and peer.handshake_starts == 2
    assert _pass(store)["cursor"] == 0 and _pass(store)["paused"] is True


async def test_no_retry_on_a_link_that_changed_during_the_wait(store, clock) -> None:
    peer = ClaimPeer(k_dev=NEWEST.key)
    peer.link_identity = "first"
    peer.busy_replies = 1
    clock.on_sleep = lambda: setattr(peer, "link_identity", "second")

    await _refused(peer, store, OpenDisplayConnectionError)

    assert peer.handshake_starts == 1
    assert _pass(store)["cursor"] == 0 and "paused" not in _pass(store)


async def test_no_retry_after_the_claim_selection_ended(store, clock, monkeypatch) -> None:
    peer = ClaimPeer(k_dev=NEWEST.key)
    for module in (claim, api):
        monkeypatch.setattr(module, "claim_time", lambda: peer.now)
    peer.busy_replies = 1
    clock.on_sleep = lambda: peer.advance(180)

    await _refused(peer, store, Sec2Error, claim_selected_at=peer.now)

    assert clock.sleeps == [10.0] and peer.handshake_starts == 1
    assert _pass(store)["cursor"] == 0
