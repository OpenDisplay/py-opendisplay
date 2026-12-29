"""SEC2 wire layer: errors, whole values, SEC_STATUS (SECURITY_V2.md § 3, § 5.1)."""

from __future__ import annotations

import pytest

from opendisplay.sec2 import wire
from opendisplay.sec2.errors import Sec2FragmentError
from opendisplay.sec2.wire import SecErr, SecState, parse_sec_error, parse_sec_status

_h = bytes.fromhex


@pytest.mark.parametrize("frame", ["00560100aa", "00560181aa", "00560180", "00560180aabb", "00560280aa", "00550180aa"])
def test_whole_value_only(frame):
    with pytest.raises(Sec2FragmentError):
        wire.reply(_h(frame), 0x56, {1: 1})


def test_parse_sec_error() -> None:
    assert parse_sec_error(bytes([0xFF, 0x55, 0x01, 0x04])) == (0x55, 0x01, SecErr.NOT_IN_CLAIM_MODE)
    assert parse_sec_error(bytes([0xFF, 0x70, 0x01, 0x04])) is None  # not a SEC opcode
    assert parse_sec_error(bytes([0xFF, 0x55, 0x01])) is None


def test_sec_status_of_the_e1002_in_fresh_claim_mode() -> None:
    # Real frame: E1002 OD4064C9, Firmware_Unified 3.0.2, no config, fresh claim mode
    # (scratch/captures-OD4064C9-fw3.0.2.md). Decoded by hand against § 5.1.
    status = parse_sec_status(_h("005402002135020000441bf6c96440100e0803"))

    assert status.sec_ver == 2
    assert status.state is SecState.UNCLAIMED
    assert status.claim_mode and status.claim_mode_fresh and not status.session_active
    assert (status.window_s, status.timeout_s, status.renders_left) == (565, 3600, 3)
    assert status.uid == _h("0000441bf6c96440")  # 00 00 + the board's MAC
    assert status.dflags == 0x08 and not status.has_panel


def test_a_short_or_foreign_status_frame_raises() -> None:
    from opendisplay.exceptions import InvalidResponseError

    with pytest.raises(InvalidResponseError):
        parse_sec_status(_h("0054020021"))
    with pytest.raises(InvalidResponseError):
        parse_sec_status(_h("0043") + bytes(17))


def test_record_nonce() -> None:
    assert wire.record_nonce(wire.DIR_H2D, 1) == b"H" + (1).to_bytes(4, "little") + bytes(8)
    assert wire.record_nonce(wire.DIR_D2H, 0x01020304) == b"D" + bytes([4, 3, 2, 1]) + bytes(8)


def test_the_plaintext_set() -> None:
    assert wire.is_plaintext_opcode(0x0054) and wire.is_plaintext_opcode(0x0046)
    assert not wire.is_plaintext_opcode(0x0057) and not wire.is_plaintext_opcode(0x0070)
