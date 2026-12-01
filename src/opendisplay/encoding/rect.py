"""Drive-mode rectangles (CMD_DRIVE_WRITE_START flag RECT): which part of a frame changed.

A mode whose 0xAE tail declares AREA or FAST takes a rectangle of the panel instead of the whole
frame. The rectangle's frame is the scheme's linear packing of just those pixels (the firmware's
``od_color_direct_geometry`` at the rectangle's size), plane after plane, so for a linear frame
layout it is a crop of the full frame's rows. Its x and width are multiples of the mode's
``rect_align``, which must cover whole bytes. No I/O.
"""

from __future__ import annotations

from typing import NamedTuple

import numpy as np


class Rect(NamedTuple):
    """A rectangle of the panel, in frame pixels."""

    x: int
    y: int
    w: int
    h: int


def _row_bytes(width: int, bits: int) -> int:
    return (width * bits + 7) // 8


def _planes(frame: bytes, *, width: int, height: int, bits: int, planes: int) -> np.ndarray:
    row = _row_bytes(width, bits)
    if len(frame) != planes * height * row:
        raise ValueError(f"a {len(frame)} B frame is not {planes} planes of {height} rows of {row} bytes")
    return np.frombuffer(frame, dtype=np.uint8).reshape(planes, height, row)


def changed_rect(  # pylint: disable=too-many-arguments
    frame: bytes, prior: bytes, *, width: int, height: int, bits: int, planes: int, align: int
) -> Rect | None:
    """The smallest aligned rectangle outside which ``frame`` equals ``prior``; ``None`` if equal.

    Args:
        bits: Bits per pixel in one plane (1, 2, 4 or 8).
        planes: Planes the frame carries one after the other.
        align: The mode's ``rect_align``: x and width are multiples of it.

    Raises:
        ValueError: The frames are not of this geometry, ``align`` does not cover whole bytes,
            or the change reaches columns no aligned rectangle inside the panel covers.
    """
    if align <= 0 or (align * bits) % 8:
        raise ValueError(f"rect_align {align} does not cover whole bytes at {bits} bits per pixel")
    new = _planes(frame, width=width, height=height, bits=bits, planes=planes)
    old = _planes(prior, width=width, height=height, bits=bits, planes=planes)
    diff = (new != old).any(axis=0)  # rows x row bytes
    rows = np.flatnonzero(diff.any(axis=1))
    if rows.size == 0:
        return None
    cols = np.flatnonzero(diff.any(axis=0))
    per_byte = 8 // bits if bits < 8 else 1
    first_px = int(cols[0]) * per_byte
    last_px = min((int(cols[-1]) + 1) * per_byte, width)  # exclusive
    x = first_px - first_px % align
    end = -(-last_px // align) * align
    if end > width:
        raise ValueError(f"the change reaches column {last_px - 1}, past the last aligned rectangle edge")
    return Rect(x, int(rows[0]), end - x, int(rows[-1]) - int(rows[0]) + 1)


def crop_rect(frame: bytes, rect: Rect, *, width: int, height: int, bits: int, planes: int) -> bytes:
    """The bytes of ``rect`` in ``frame``, plane after plane, as a RECT write streams them.

    ``rect.x`` and ``rect.w`` must cover whole bytes (``changed_rect`` makes them so).
    """
    if (rect.x * bits) % 8 or (rect.w * bits) % 8:
        raise ValueError(f"{rect} does not start and end on whole bytes")
    data = _planes(frame, width=width, height=height, bits=bits, planes=planes)
    first = rect.x * bits // 8
    part = data[:, rect.y : rect.y + rect.h, first : first + rect.w * bits // 8]
    return part.tobytes()


def paste_rect(  # pylint: disable=too-many-arguments
    prior: bytes, frame: bytes, rect: Rect, *, width: int, height: int, bits: int, planes: int
) -> bytes:
    """``prior`` with the pixels of ``rect`` taken from ``frame``, to the pixel, in every plane.

    Pixels are packed most significant bits first (the linear frame layout).

    Raises:
        ValueError: ``rect`` is empty or not inside the panel, or the frames are not of this geometry.
    """
    x, y, w, h = rect
    if not (0 <= x < x + w <= width and 0 <= y < y + h <= height):
        raise ValueError(f"{rect} is not inside the {width}x{height} panel")
    old = _planes(prior, width=width, height=height, bits=bits, planes=planes)
    new = _planes(frame, width=width, height=height, bits=bits, planes=planes)
    per_byte = 8 // bits
    pixel = np.arange(old.shape[2] * per_byte)
    inside = ((pixel >= x) & (pixel < x + w)).reshape(-1, per_byte)
    weights = ((1 << bits) - 1) << (bits * np.arange(per_byte - 1, -1, -1))
    mask = (inside * weights).sum(axis=1).astype(np.uint8)  # per row byte: the bits rect covers
    out = old.copy()
    out[:, y : y + h] = (old[:, y : y + h] & ~mask) | (new[:, y : y + h] & mask)
    return out.tobytes()
