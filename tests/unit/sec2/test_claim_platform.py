"""Sleep-inclusive claim deadline tests."""

import time
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from opendisplay.exceptions import OpenDisplayTimeoutError
from opendisplay.sec2 import claim
from opendisplay.sec2.errors import Sec2Error


def test_host_clock():
    before = claim.claim_time()
    time.sleep(0.01)
    assert 0 <= before < claim.claim_time()
    flow = claim.ClaimFlow(
        Mock(max_frame=244),
        Mock(),
        None,
        require_link=Mock(),
        transaction=Mock(),
        on_session=Mock(),
        selected_at=before,
    )
    assert 0 < flow.remaining < 180


@pytest.mark.parametrize("platform", ["linux", "darwin", "win32"])
def test_suspend_consumes_original_budget(monkeypatch, platform):
    now = 1000.0
    clock = SimpleNamespace()
    if platform == "win32":
        clock.monotonic = lambda: now
    else:
        clock_id = 7 if platform == "linux" else 4
        setattr(clock, "CLOCK_BOOTTIME" if platform == "linux" else "CLOCK_MONOTONIC_RAW", clock_id)
        clock.clock_gettime = lambda key: {clock_id: now}[key]
    monkeypatch.setattr(claim, "sys", SimpleNamespace(platform=platform))
    monkeypatch.setattr(claim, "time", clock)
    deadline = claim.claim_time() + 180
    now += 179
    assert claim._remaining(deadline) == 1
    now += 1
    with pytest.raises(OpenDisplayTimeoutError):
        claim._remaining(deadline)


def test_missing_clock_fails_closed(monkeypatch):
    monkeypatch.setattr(claim, "time", SimpleNamespace())
    with pytest.raises(Sec2Error, match="sleep-inclusive"):
        claim.claim_time()
