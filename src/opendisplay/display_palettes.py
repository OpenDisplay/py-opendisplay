"""Palettes and panel capability data for e-paper displays.

epaper-dithering 7 ships no palettes, so py-opendisplay owns them, as ``epaper-palette`` files
in ``opendisplay/palettes/``: an idealised palette per colour scheme, plus measured palettes
for panels that have been measured. Entry order is the palette-index order the encoders expect.
"""

from __future__ import annotations

from functools import cache
from importlib.resources import files

from epaper_dithering import Palette

from .models.enums import ColorScheme

# Panel IDs that support 4-gray mode (from firmware mapEpd)
PANELS_4GRAY: frozenset[int] = frozenset(
    {
        0x0008,  # EP295_128x296_4GRAY
        0x0015,  # EP75_800x480_4GRAY
        0x0016,  # EP75_800x480_4GRAY_V2
        0x0018,  # EP29_128x296_4GRAY
        0x0028,  # EP426_800x480_4GRAY
        0x002F,  # EP29Z_128x296_4GRAY
        0x0031,  # EP213Z_122x250_4GRAY
        0x003C,  # EP75_800x480_4GRAY_GEN2
        0x0043,  # newer 4-gray panel
        0x0044,  # newer 4-gray panel
        0x0046,  # newer 4-gray panel
        0x0048,  # EP368_792x528_4GRAY
        0x004C,  # newer 4-gray panel
    }
)

# Per-panel 4-gray code tables, mirroring bb_epaper's pColorLookup (bb_ep.inl). They are the
# standard's GRAY4 fallback (§ 11.6) when the 0xB1 does not set panel_flags bit 2 (GRAY4_MAP).
# Maps dither level (0=black .. 3=white) -> the 2-bit code stored in the panel's
# two controller planes; plane0 = code bit0, plane1 = code bit1 (bbepSetPixel4Gray).
# Both endpoints map black->3 and white->0; only EP426 swaps the mid-grays (v2).
_GRAY4_CODES_BASE: tuple[int, int, int, int] = (3, 1, 2, 0)  # u8Colors_4gray
_GRAY4_CODES_V2: tuple[int, int, int, int] = (3, 2, 1, 0)  # u8Colors_4gray_v2
_GRAY4_CODES_BY_PANEL: dict[int, tuple[int, int, int, int]] = {
    0x0028: _GRAY4_CODES_V2,  # EP426_800x480_4GRAY
    0x0048: _GRAY4_CODES_V2,  # EP368_792x528_4GRAY
}


def get_gray4_codes(panel_ic_type: int | None) -> tuple[int, int, int, int]:
    """Return the 4-gray level->stored-code table for a panel (bb_epaper parity)."""
    if panel_ic_type is None:
        return _GRAY4_CODES_BASE
    return _GRAY4_CODES_BY_PANEL.get(panel_ic_type, _GRAY4_CODES_BASE)


# BWRY has no per-panel table: the code is the 0xB1 code_map's, or the palette index itself
# (opendisplay_protocol.h § 11.6). bb_epaper lists 0x001D/0x001E with u8Colors_4clr (yellow and red
# swapped), but that table is wrong for the glass: 0x001E on a Solum M3, firmware 2.3.0 (#161), and
# 0x001D on a Seeed EE04, Firmware_Unified 3.0.0 (its preset's code_map), both take identity.


# Idealised palette per colour scheme.
IDEAL_PALETTE_FILES: dict[ColorScheme, str] = {
    ColorScheme.MONO: "ideal_mono.json",
    ColorScheme.BWR: "ideal_bwr.json",
    ColorScheme.BWY: "ideal_bwy.json",
    ColorScheme.BWRY: "ideal_bwry.json",
    ColorScheme.BWGBRY: "ideal_bwgbry.json",
    ColorScheme.BWGBRY_SPLIT: "ideal_bwgbry.json",  # BWGBRY in two halves: the same inks
    ColorScheme.SEVEN_COLOR: "ideal_seven_color.json",
    ColorScheme.GRAYSCALE_4: "ideal_grayscale_4.json",
    ColorScheme.GRAYSCALE_16: "ideal_grayscale_16.json",
}

# Measured palettes by (panel_ic_type, colour scheme).
MEASURED_PALETTE_FILES: dict[tuple[int, ColorScheme], str] = {
    # Spectra 6 7.3" (ep73_spectra_800x480).
    (35, ColorScheme.BWGBRY): "spectra6_7in3_v2.json",
    # Spectra 6 13.3" dual-controller (T133A01, Seeed reTerminal E1004).
    (66, ColorScheme.BWGBRY): "spectra6_13in3.json",
    # 3.97" BWRY (ep397yr_800x480).
    (55, ColorScheme.BWRY): "ep397yr_bwry.json",
}

# The same for a smaller panel that shares its panel_ic_type with one above but has other inks. It
# is known by the longer side of its active area.
SMALL_PANEL_MAX_MM = 200
MEASURED_PALETTE_FILES_SMALL: dict[tuple[int, ColorScheme], str] = {
    # Spectra 6 7.09" (GDEB0709E01), 108 x 144 mm; the 13.3" is 203 x 271 mm.
    (66, ColorScheme.BWGBRY): "spectra6_7in09.json",
}


@cache
def load_palette_file(name: str) -> Palette:
    """Load one of the palette files shipped in ``opendisplay/palettes/``."""
    return Palette.from_json(files("opendisplay").joinpath("palettes", name).read_text(encoding="utf-8"))


def get_palette_for_display(
    panel_ic_type: int | None,
    color_scheme: ColorScheme | int,
    use_measured: bool = True,
    *,
    size_mm: tuple[int, int] | None = None,
) -> Palette:
    """Return the palette to dither to for a display.

    A measured palette for the panel and scheme when one exists (and ``use_measured``),
    otherwise the scheme's idealised palette. Either way, the scheme's pure inks are named,
    so colours that request them come out solid.

    ``size_mm`` is the panel's active width and height from its config. It tells apart panels
    that share a panel ID; without it (or with both zero) the larger one is assumed.

    Raises:
        ValueError: ``color_scheme`` is not a known wire value.
    """
    scheme = ColorScheme.from_value(int(color_scheme))
    if scheme == ColorScheme.BWGBRY_SPLIT:  # BWGBRY in two halves: the same inks and measurements
        scheme = ColorScheme.BWGBRY
    if use_measured and panel_ic_type is not None:
        key = (panel_ic_type, scheme)
        measured = MEASURED_PALETTE_FILES.get(key)
        if size_mm is not None and 0 < max(size_mm) < SMALL_PANEL_MAX_MM:
            measured = MEASURED_PALETTE_FILES_SMALL.get(key, measured)
        if measured is not None:
            return load_palette_file(measured)
    return load_palette_file(IDEAL_PALETTE_FILES[scheme])
