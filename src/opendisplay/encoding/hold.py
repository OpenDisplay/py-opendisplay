"""Hold codes: send only the pixels that changed (structs 2.9 display_mode tail).

A mode whose tail declares ``hold_mask`` leaves every pixel sent with one of those codes as it
is. Given the frame the panel shows now (the prior), every unchanged pixel is sent as the lowest
hold code, or as ``held_k_code`` where the prior code is 0 (black) and the mode names one, so
only the changed pixels are driven.

Works on one packed plane of 1, 2, 4 or 8 bits per code, as laid out for the wire. Both frames
must come from the same encoder (size, scheme and layout); the comparison is per code cell, so
the order of the cells does not matter. No I/O.
"""

from __future__ import annotations

from dataclasses import dataclass

import numpy as np

from ..models.panel_drive import DriveModeExt


class PriorConflictError(ValueError):
    """A changed pixel needs a code the mode holds, so the mode cannot draw the update."""


@dataclass(frozen=True)
class HeldFrame:
    """A frame with its unchanged pixels replaced by hold codes."""

    frame: bytes
    changed: int  # pixels that are driven


def _bits(frame_len: int, cells: int) -> int:
    for bits in (1, 2, 4, 8):
        if frame_len * 8 == cells * bits:
            return bits
    raise ValueError(f"a {frame_len} B frame is no packed frame of {cells} cells")


def _unpack(data: bytes, bits: int) -> np.ndarray:
    raw = np.frombuffer(data, dtype=np.uint8)
    if bits == 8:
        return raw.copy()
    shifts = np.arange(8 - bits, -1, -bits, dtype=np.uint8)
    return ((raw[:, None] >> shifts[None, :]) & ((1 << bits) - 1)).reshape(-1)


def _pack(codes: np.ndarray, bits: int) -> bytes:
    if bits == 8:
        return codes.astype(np.uint8).tobytes()
    shifts = np.arange(8 - bits, -1, -bits, dtype=np.uint8)
    grouped = codes.reshape(-1, 8 // bits).astype(np.uint8)
    packed: np.ndarray = np.bitwise_or.reduce(grouped << shifts[None, :], axis=1)
    return packed.astype(np.uint8).tobytes()


def hold_unchanged(frame: bytes, prior: bytes, ext: DriveModeExt, *, cells: int) -> HeldFrame:
    """Replace every pixel of ``frame`` that equals ``prior`` with a hold code.

    Args:
        cells: Code cells in one plane (``FrameGeometry.cells``, padding columns included).

    Raises:
        ValueError: The mode declares no hold codes, or the frames differ in size.
        PriorConflictError: A changed pixel's new code is one the mode holds.
    """
    hold = [code for code in range(8) if ext.hold_mask & (1 << code)]
    if not hold:
        raise ValueError("the mode declares no hold codes")
    if len(frame) != len(prior):
        raise ValueError(f"frame is {len(frame)} B but the prior is {len(prior)} B")
    bits = _bits(len(frame), cells)
    new, old = _unpack(frame, bits), _unpack(prior, bits)
    changed = new != old
    conflict = changed & np.isin(new, hold)
    if conflict.any():
        count = int(conflict.sum())
        codes = sorted({int(c) for c in new[conflict]})
        raise PriorConflictError(
            f"{count} changed pixel{' needs' if count == 1 else 's need'} codes {codes}, which this mode only holds"
        )
    held = np.full_like(new, hold[0])
    if ext.held_k_code is not None:
        held[old == 0] = ext.held_k_code
    return HeldFrame(frame=_pack(np.where(changed, new, held), bits), changed=int(changed.sum()))
