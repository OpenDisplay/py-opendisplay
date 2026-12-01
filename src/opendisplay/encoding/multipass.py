"""Encoding one image for a multi-pass drive mode (firmware 3.0, packet 0xAE with passes > 1).

A multi-pass mode drives the panel several times per upload. Its renderable colours come from
the mode's calibration packet (0xB0): each entry has a CIELAB value and, per pass, the 2-bit
panel code that pass sends. The image is dithered against those colours, then every pass gets
an ordinary 2 bit-per-pixel frame, laid out by the display's frame layout (``encoding.layout``),
and the frames are concatenated (Firmware_Unified protocol header and structs; design note
``2026-11-16-v3-3b-drive-modes-design.md``). No I/O.
"""

from __future__ import annotations

from typing import Final

import numpy as np
from epaper_dithering import Palette, PaletteEntry

from ..exceptions import ImageEncodingError
from ..models.enums import ColorScheme
from ..models.panel_drive import DisplayCalibration
from .layout import IDENTITY, FrameLayout, lay_out_plane

_CODES_3BIT: Final = 0x02  # 0xB0 cal_flags bit1 (structs 2.4)
_CODES_4BIT: Final = 0x04  # 0xB0 cal_flags bit2 (structs 2.10)
_ABS_WHITE: Final = 0x08  # 0xB0 cal_flags bit3 (structs 2.13): paper white's absolute Lab after the entries
# The paper white tail is for previews, not quantising, so a palette carrying it is used as it is.
_KNOWN_CAL_FLAGS: Final = 0x01 | _CODES_3BIT | _CODES_4BIT | _ABS_WHITE
# Schemes whose single-pass frame code is the palette index, with the code width a 0xB0 names it in.
# BWRY goes through the panel's code_map and BWGBRY skips code 4, so their palettes stay built in.
_SINGLE_PASS_CODES: Final = {ColorScheme.MONO: (2, 2), ColorScheme.GRAYSCALE_16: (16, 4)}
MAX_PASSES: Final = 8  # CalibrationEntry.codes holds 2 bits for each of up to 8 passes
SCHEME_BWRY16: Final = 10  # the multi-pass scheme: 2 bpp per pass, colours from the 0xB0 palette


def mode_palette(calibration: DisplayCalibration) -> Palette:
    """The palette a mode renders, from its 0xB0 entries, in entry order.

    The entries are CIELAB under D50 with the 2 degree observer, media-relative: relative to the
    paper white of the mode's stock refresh, which need not be an entry (structs 2.13). They are
    adapted to D65 by epaper-dithering (``Palette.from_relative_lab``) and used as they are: a state lighter
    than paper white stays lighter, and nothing is renormalised to the lightest entry.
    ``measured`` follows the packet's "measured on this unit" flag.

    Raises:
        ImageEncodingError: The calibration has no entries.
    """
    if not calibration.entries:
        raise ImageEncodingError(f"The calibration of drive mode {calibration.mode_index} has no colours")
    entries = [PaletteEntry(appearance=(e.lab_l, e.lab_a, e.lab_b)) for e in calibration.entries]
    return Palette.from_relative_lab(entries, white_point="D50", measured=calibration.measured)


def single_pass_palette(calibration: DisplayCalibration, scheme: ColorScheme | int) -> Palette | None:
    """A single-pass mode's own palette (0xB0), when it can replace the built-in one for ``scheme``.

    Only when its entries are exactly the frame's codes in order, at the code width the flags
    name: MONO 0 and 1 as 2-bit codes, GRAYSCALE_16 0 to 15 as 4-bit codes (``CODES_4BIT``). Any
    other palette, or flags this library does not know, gives ``None``: use the panel's table.
    """
    try:
        expected = _SINGLE_PASS_CODES.get(ColorScheme.from_value(int(scheme)))
    except ValueError:
        return None
    flags = calibration.flags
    if expected is None or flags & ~_KNOWN_CAL_FLAGS or (flags & _CODES_3BIT and flags & _CODES_4BIT):
        return None
    count, bits = expected
    flag_bits = 4 if flags & _CODES_4BIT else 3 if flags & _CODES_3BIT else 2
    pass0 = [entry.codes & ((1 << flag_bits) - 1) for entry in calibration.entries]
    if flag_bits != bits or pass0 != list(range(count)):
        return None
    return mode_palette(calibration)


def encode_multipass(
    indices: np.ndarray,
    calibration: DisplayCalibration,
    passes: int,
    *,
    layout: FrameLayout = IDENTITY,
    white: int | None = None,
) -> bytes:
    """Encode palette indices (one per pixel, rows x columns) into ``passes`` concatenated frames.

    In pass ``p`` a pixel sends ``calibration.entries[index].code_for_pass(p)``: panel codes, to
    which ``code_map`` is never applied. Each 2 bpp frame is laid out by ``layout``; ``white`` is
    the code sent for columns past the panel's edge (default: the scheme's white, 1).

    Raises:
        ImageEncodingError: An index outside the palette, or more passes than the codes hold.
        FrameLayoutError: A layout these frames cannot take.
    """
    if not 1 <= passes <= MAX_PASSES:
        raise ImageEncodingError(f"A drive mode has 1 to {MAX_PASSES} passes, not {passes}")
    if indices.size and int(indices.max()) >= len(calibration.entries):
        raise ImageEncodingError(
            f"Palette index {int(indices.max())} is outside the mode's {len(calibration.entries)}-colour palette"
        )
    pad = 1 if white is None else white
    frames = []
    for pass_index in range(passes):
        table = np.array([e.code_for_pass(pass_index) for e in calibration.entries], dtype=np.uint8)
        frames.append(lay_out_plane(table[indices], 2, layout, white=pad))
    return b"".join(frames)
