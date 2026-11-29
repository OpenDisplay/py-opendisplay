"""Hold codes: send only the pixels that changed (structs 2.9 display_mode tail hold_mask / held_k_code)."""

from __future__ import annotations

import pytest

from opendisplay.encoding.hold import PriorConflictError, hold_unchanged
from opendisplay.models.panel_drive import DriveModeExt, DriveModeFlags


def _ext(hold_mask: int, held_k_code: int | None = None) -> DriveModeExt:
    return DriveModeExt(
        flags=DriveModeFlags(0),
        budget_cost=1,
        scrub_before=None,
        hold_mask=hold_mask,
        held_k_code=held_k_code,
        rect_align=8,
    )


def _nibbles(*codes: int) -> bytes:
    return bytes((codes[i] << 4) | codes[i + 1] for i in range(0, len(codes), 2))


def test_unchanged_pixels_get_the_lowest_hold_code_and_changed_ones_keep_theirs() -> None:
    """EE02 fast_bw: hold_mask 0x90 = codes 4 and 7 hold; 4 is the lowest."""
    prior = _nibbles(0, 1, 1, 0)
    frame = _nibbles(0, 0, 1, 1)

    masked = hold_unchanged(frame, prior, _ext(0x90), cells=4)

    assert masked.frame == _nibbles(4, 0, 4, 1)
    assert masked.changed == 2


def test_an_unchanged_black_pixel_gets_held_k_code() -> None:
    """2.66in BWRY partial_bw: hold code 3, held_k_code 2 for a pixel whose prior code is 0."""
    prior = bytes([0b00_01_00_01])
    frame = bytes([0b00_01_01_01])  # 2-bit cells: only the third changed (0 -> 1)

    masked = hold_unchanged(frame, prior, _ext(0x08, held_k_code=2), cells=4)

    assert masked.frame == bytes([0b10_11_01_11])
    assert masked.changed == 1


def test_a_changed_pixel_that_needs_a_hold_code_is_refused() -> None:
    """The mode holds that code, so it cannot draw it."""
    with pytest.raises(PriorConflictError, match="1 changed pixel"):
        hold_unchanged(_nibbles(4, 0), _nibbles(1, 0), _ext(0x90), cells=2)


def test_a_mode_without_hold_codes_is_refused() -> None:
    with pytest.raises(ValueError, match="no hold codes"):
        hold_unchanged(_nibbles(0, 0), _nibbles(0, 0), _ext(0x00), cells=2)


def test_frames_of_different_sizes_are_refused() -> None:
    with pytest.raises(ValueError, match="2 B but the prior is 1 B"):
        hold_unchanged(_nibbles(0, 0, 0, 0), _nibbles(0, 0), _ext(0x90), cells=4)
