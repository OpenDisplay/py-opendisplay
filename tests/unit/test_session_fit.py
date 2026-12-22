"""One upload estimate, and how it compares with an aged and with a new session."""

from __future__ import annotations

import time

import pytest
from test_device_slots import _KEY_D2H, _KEY_H2D

from opendisplay import AuthenticationRequiredError
from opendisplay.device.budget import upload_seconds
from opendisplay.device.channel import LegacySession, SecureChannel, SessionFit
from opendisplay.sec2.session import Sec2Session


def _channel(transport, kind: str, *, lifetime: int, age: float) -> SecureChannel:
    # A 2.x session has no lifetime of its own; the channel reads it from the config.
    channel = SecureChannel(transport, session_timeout=lambda: lifetime if kind == "legacy" else 1)
    started = time.monotonic() - age
    if kind == "legacy":
        channel.session = LegacySession(bytes(16), bytes(8), established_at=started)
    else:
        channel.session = Sec2Session(_KEY_H2D, _KEY_D2H, established_at=started, timeout_s=lifetime)
    return channel


@pytest.mark.parametrize("kind", ["sec2", "legacy"])
@pytest.mark.parametrize(
    ("lifetime", "age", "needed", "fit"),
    [
        (3600, 0, 400, SessionFit.FITS),
        (3600, 2800, 400, SessionFit.FITS),
        (3600, 2900, 400, SessionFit.AGED),
        (3600, 0, 3300, SessionFit.TOO_SHORT),
        (3600, 2900, 3300, SessionFit.TOO_SHORT),
        # Fits, but only if nothing at all comes between the handshake and START.
        (3600, 0, 3200, SessionFit.FITS),
        (3600, 100, 3200, SessionFit.TOO_SHORT),
        (0, 100_000, 100_000, SessionFit.FITS),
    ],
)
def test_session_fit_tells_an_aged_session_from_a_short_one(fake_transport, kind, lifetime, age, needed, fit) -> None:
    channel = _channel(fake_transport(), kind, lifetime=lifetime, age=age)
    assert channel.session_fit(needed) is fit
    if fit is SessionFit.FITS:
        channel.require_session_budget(needed)
    else:
        with pytest.raises(AuthenticationRequiredError):
            channel.require_session_budget(needed)


def test_plaintext_connection_has_no_session_to_outlive(fake_transport) -> None:
    assert SecureChannel(fake_transport(), session_timeout=lambda: 60).session_fit(100_000) is SessionFit.FITS


def test_estimate_counts_chunks_and_the_erases_that_start_does_not_cover() -> None:
    fixed = upload_seconds(1, 154, 20.0) - 0.2
    assert fixed == pytest.approx(20 + 90 + 90 + 130 + 5)
    assert upload_seconds(154 * 1000 + 1, 154, 20.0) == pytest.approx(fixed + 1001 * 0.2)
    # Erases within the 90 s DATA stall add nothing; 800 sectors take 340 s.
    assert upload_seconds(1, 154, 20.0, later_erase_bytes=94 * 4096) == pytest.approx(fixed + 0.2)
    assert upload_seconds(1, 154, 20.0, later_erase_bytes=800 * 4096) == pytest.approx(fixed + 0.2 + 340 - 90)
