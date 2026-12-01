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
from ..models.panel_drive import DisplayCalibration
from .layout import IDENTITY, FrameLayout, lay_out_plane

MAX_PASSES: Final = 8  # CalibrationEntry.codes holds 2 bits for each of up to 8 passes
SCHEME_BWRY16: Final = 10  # the multi-pass scheme: 2 bpp per pass, colours from the 0xB0 palette


# Bradford cone response matrix and the CIE 1931 2 degree whites (XYZ, Y = 1).
_BRADFORD: Final = np.array(
    [[0.8951, 0.2664, -0.1614], [-0.7502, 1.7135, 0.0367], [0.0389, -0.0685, 1.0296]], dtype=np.float64
)
_D50: Final = np.array([0.96422, 1.0, 0.82521], dtype=np.float64)
_D65: Final = np.array([0.95047, 1.0, 1.08883], dtype=np.float64)
_LAB_EPSILON: Final = 216 / 24389
_LAB_KAPPA: Final = 24389 / 27


def _bradford_d50_to_d65() -> np.ndarray:
    lms_src, lms_dst = _BRADFORD @ _D50, _BRADFORD @ _D65
    return np.linalg.inv(_BRADFORD) @ np.diag(lms_dst / lms_src) @ _BRADFORD


_D50_TO_D65: Final = _bradford_d50_to_d65()


def d50_lab_to_d65(lab: np.ndarray) -> np.ndarray:
    """Adapt CIELAB values (rows of L*, a*, b*) from the D50 white to the D65 white (Bradford).

    The D50 white maps to the D65 white, so media-relative values stay media-relative: paper
    white L* 100, a* 0, b* 0 stays exactly that.
    """
    lab = np.asarray(lab, dtype=np.float64).reshape(-1, 3)
    fy = (lab[:, 0] + 16) / 116
    f = np.stack([fy + lab[:, 1] / 500, fy, fy - lab[:, 2] / 200], axis=1)
    xyz = np.where(f**3 > _LAB_EPSILON, f**3, (116 * f - 16) / _LAB_KAPPA) * _D50
    t = (xyz @ _D50_TO_D65.T) / _D65
    g = np.where(t > _LAB_EPSILON, np.cbrt(t), (_LAB_KAPPA * t + 16) / 116)
    return np.stack([116 * g[:, 1] - 16, 500 * (g[:, 0] - g[:, 1]), 200 * (g[:, 1] - g[:, 2])], axis=1)


def mode_palette(calibration: DisplayCalibration) -> Palette:
    """The palette a mode renders, from its 0xB0 entries, in entry order.

    The entries are CIELAB under D50 with the 2 degree observer, media-relative: relative to the
    paper white of the mode's stock refresh, which need not be an entry (structs 2.13). They are
    adapted to D65, the white epaper-dithering works under, and used as they are: a state lighter
    than paper white stays lighter, and nothing is renormalised to the lightest entry.
    ``measured`` follows the packet's "measured on this unit" flag.

    Raises:
        ImageEncodingError: The calibration has no entries.
    """
    if not calibration.entries:
        raise ImageEncodingError(f"The calibration of drive mode {calibration.mode_index} has no colours")
    d65 = d50_lab_to_d65(np.array([(e.lab_l, e.lab_a, e.lab_b) for e in calibration.entries]))
    entries = [PaletteEntry(appearance=(float(row[0]), float(row[1]), float(row[2]))) for row in d65]
    return Palette(entries, measured=calibration.measured)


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
