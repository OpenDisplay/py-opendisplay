"""Drive-mode rectangles (CMD_DRIVE_WRITE_START flag RECT): the changed area of a frame and its bytes."""

from __future__ import annotations

import numpy as np
import pytest

from opendisplay.encoding.rect import Rect, changed_rect, crop_rect, paste_rect


def _mono(width: int, height: int, *, black: list[tuple[int, int]] = ()) -> bytes:  # type: ignore[assignment]
    """A 1-bit frame, rows of width/8 bytes MSB first, 1 = white; ``black`` pixels as (x, y)."""
    pixels = np.ones((height, width), dtype=np.uint8)
    for x, y in black:
        pixels[y, x] = 0
    return np.packbits(pixels, axis=1).tobytes()


def test_no_change_has_no_rectangle() -> None:
    frame = _mono(32, 4)
    assert changed_rect(frame, frame, width=32, height=4, bits=1, planes=1, align=8) is None


def test_one_pixel_grows_to_the_alignment() -> None:
    old, new = _mono(32, 4), _mono(32, 4, black=[(13, 2)])

    assert changed_rect(new, old, width=32, height=4, bits=1, planes=1, align=8) == Rect(8, 2, 8, 1)


def test_changes_far_apart_share_one_rectangle() -> None:
    old, new = _mono(32, 4), _mono(32, 4, black=[(1, 0), (30, 3)])

    assert changed_rect(new, old, width=32, height=4, bits=1, planes=1, align=8) == Rect(0, 0, 32, 4)


def test_a_wider_alignment_widens_the_rectangle() -> None:
    old, new = _mono(64, 2), _mono(64, 2, black=[(17, 1)])

    assert changed_rect(new, old, width=64, height=2, bits=1, planes=1, align=32) == Rect(0, 1, 32, 1)


def test_a_16_gray_frame_aligns_to_two_pixels() -> None:
    old = bytes(8)  # 16 pixels at 4 bits, one row
    new = bytearray(old)
    new[3] = 0x0F  # pixel 7

    assert changed_rect(bytes(new), old, width=16, height=1, bits=4, planes=1, align=2) == Rect(6, 0, 2, 1)


def test_an_alignment_finer_than_a_byte_takes_no_rectangle() -> None:
    old, new = _mono(32, 4), _mono(32, 4, black=[(13, 2)])

    with pytest.raises(ValueError, match="byte"):
        changed_rect(new, old, width=32, height=4, bits=1, planes=1, align=2)


def test_a_rectangle_past_the_last_whole_column_group_is_none() -> None:
    # 36 columns (rows of 5 bytes), align 8: a change in columns 32-35 needs a rectangle to 40.
    old, new = _mono(40, 1), _mono(40, 1, black=[(33, 0)])

    with pytest.raises(ValueError, match="edge"):
        changed_rect(new, old, width=36, height=1, bits=1, planes=1, align=8)


def test_two_plane_changes_are_one_rectangle() -> None:
    plane = _mono(16, 2)
    old = plane + plane
    new = plane + _mono(16, 2, black=[(9, 1)])

    assert changed_rect(new, old, width=16, height=2, bits=1, planes=2, align=8) == Rect(8, 1, 8, 1)


def test_crop_takes_the_rectangle_of_each_plane() -> None:
    width, height = 16, 3
    frame = bytes(range(12))  # two planes of 3 rows x 2 bytes
    rect = Rect(8, 1, 8, 2)

    assert crop_rect(frame, rect, width=width, height=height, bits=1, planes=2) == bytes([3, 5, 9, 11])


def test_frame_of_the_wrong_size_is_refused() -> None:
    with pytest.raises(ValueError, match="bytes"):
        changed_rect(bytes(3), bytes(3), width=32, height=4, bits=1, planes=1, align=8)


def test_paste_takes_the_frame_inside_the_rectangle_to_the_pixel() -> None:
    everywhere = [(x, y) for x in range(32) for y in range(4)]
    old, new = _mono(32, 4), _mono(32, 4, black=everywhere)

    pasted = paste_rect(old, new, Rect(3, 1, 10, 2), width=32, height=4, bits=1, planes=1)

    inside = [(x, y) for x in range(3, 13) for y in (1, 2)]
    assert pasted == _mono(32, 4, black=inside)


def test_paste_keeps_nibbles_outside_the_rectangle() -> None:
    old, new = bytes([0x11] * 8), bytes([0xEE] * 8)  # 16 pixels at 4 bits, one row

    pasted = paste_rect(old, new, Rect(3, 0, 4, 1), width=16, height=1, bits=4, planes=1)

    assert pasted == bytes([0x11, 0x1E, 0xEE, 0xE1, 0x11, 0x11, 0x11, 0x11])


def test_paste_covers_every_plane() -> None:
    old, new = bytes(4), bytes([0xFF] * 4)  # two planes of one row of 16 pixels

    pasted = paste_rect(old, new, Rect(4, 0, 8, 1), width=16, height=1, bits=1, planes=2)

    assert pasted == bytes([0x0F, 0xF0, 0x0F, 0xF0])


@pytest.mark.parametrize("rect", [Rect(0, 0, 0, 1), Rect(0, 0, 33, 1), Rect(-1, 0, 4, 1), Rect(0, 3, 8, 2)])
def test_paste_refuses_a_rectangle_outside_the_panel(rect: Rect) -> None:
    with pytest.raises(ValueError, match="panel"):
        paste_rect(_mono(32, 4), _mono(32, 4), rect, width=32, height=4, bits=1, planes=1)
