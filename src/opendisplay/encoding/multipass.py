"""Encoding one image for a multi-pass drive mode (firmware 3.0, packet 0xAE with passes > 1).

A multi-pass mode drives the panel several times per upload. Its renderable colours come from
the mode's calibration packet (0xB0): each entry has a CIELAB value and, per pass, the panel
code that pass sends, 2, 3 or 4 bits wide by the packet's flags. The image is dithered against
those colours, then every pass gets an ordinary frame, laid out by the display's frame layout
(``encoding.layout``), and the frames are concatenated: 2 bpp frames for BWRY16, the display's
own 4 bpp BWGBRY frames for Spectra 6 (3-bit codes; Firmware_Unified ``docs/REFRESH_MODES.md``,
"Multi-pass Spectra 6"). Firmware_Unified protocol header and structs; design note
``2026-11-16-v3-3b-drive-modes-design.md``. No I/O.
"""

from __future__ import annotations

from typing import Final

import numpy as np
from epaper_dithering import Palette, PaletteEntry

from ..exceptions import ImageEncodingError
from ..models.enums import ColorScheme
from ..models.panel_drive import DisplayCalibration
from .layout import IDENTITY, FrameLayout, lay_out_plane

# Schemes whose single-pass frame code is the palette index, with the code width a 0xB0 names it in.
# BWRY goes through the panel's code_map and BWGBRY skips code 4, so their palettes stay built in.
_SINGLE_PASS_CODES: Final = {ColorScheme.MONO: (2, 2), ColorScheme.GRAYSCALE_16: (16, 4)}
MAX_PASSES: Final = 8  # CalibrationEntry.codes holds 2-bit codes for up to 8 passes (3-bit: 5, 4-bit: 4)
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
    # The paper white tail (cal_flags bit3) is for previews, not quantising: such a palette is used as it is.
    count, bits = expected if expected is not None else (0, 0)
    if expected is None or calibration.code_bits != bits or list(calibration.codes_for_pass(0)) != list(range(count)):
        return None
    return mode_palette(calibration)


def encode_multipass(  # pylint: disable=too-many-arguments
    indices: np.ndarray,
    calibration: DisplayCalibration,
    passes: int,
    *,
    bits: int = 2,
    layout: FrameLayout = IDENTITY,
    white: int | None = None,
) -> bytes:
    """Encode palette indices (one per pixel, rows x columns) into ``passes`` concatenated frames.

    In pass ``p`` a pixel sends its palette entry's code for that pass, at the calibration's code
    width: panel codes, to which ``code_map`` is never applied. Each frame packs ``bits`` per pixel
    (2 for BWRY16, 4 for a BWGBRY display's frames) and is laid out by ``layout``; ``white`` is the
    code sent for columns past the panel's edge (default: the scheme's white, 1).

    Raises:
        ImageEncodingError: Calibration flags this library does not know, codes wider than
            ``bits``, an index outside the palette, or more passes than the codes hold.
        FrameLayoutError: A layout these frames cannot take.
    """
    code_bits = calibration.code_bits
    if code_bits is None:
        raise ImageEncodingError(
            f"The calibration of drive mode {calibration.mode_index} has cal_flags 0x{calibration.flags:02x}, "
            "which this library does not know; its palette must not be used"
        )
    if code_bits > bits:
        raise ImageEncodingError(f"{code_bits}-bit panel codes do not fit a {bits} bit-per-pixel frame")
    limit = min(MAX_PASSES, calibration.max_passes)
    if not 1 <= passes <= limit:
        raise ImageEncodingError(f"A drive mode with {code_bits}-bit codes has 1 to {limit} passes, not {passes}")
    if indices.size and int(indices.max()) >= len(calibration.entries):
        raise ImageEncodingError(
            f"Palette index {int(indices.max())} is outside the mode's {len(calibration.entries)}-colour palette"
        )
    pad = 1 if white is None else white
    frames = []
    for pass_index in range(passes):
        table = np.array(calibration.codes_for_pass(pass_index), dtype=np.uint8)
        frames.append(lay_out_plane(table[indices], bits, layout, white=pad))
    return b"".join(frames)
