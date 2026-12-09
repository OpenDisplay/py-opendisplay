"""Encoding a multi-pass frame for a named drive mode (piece 3b, Task 5a).

Each pass frame is an ordinary 2 bit-per-pixel frame (4 pixels per byte, first pixel in the high
bits, rows padded to a byte); a pixel's code in pass p is bits [2p+1:2p] of its palette entry's
``codes``, and the pass frames are concatenated (Firmware_Unified f6d3a83 protocol header,
structs 0xB0; design note 2026-11-16-v3-3b-drive-modes-design.md).
"""

from __future__ import annotations

import numpy as np
import pytest
from epaper_dithering import DitherMode
from PIL import Image

from opendisplay.encoding.multipass import encode_multipass, mode_palette
from opendisplay.exceptions import ImageEncodingError
from opendisplay.models.panel_drive import CalibrationEntry, DisplayCalibration


def _entry(p0: int, p1: int, p2: int, lab: tuple[float, float, float]) -> CalibrationEntry:
    return CalibrationEntry(codes=p0 | (p1 << 2) | (p2 << 4), lab_l=lab[0], lab_a=lab[1], lab_b=lab[2])


# A hand-made 3-pass palette of four colours. Entry i uses code i in pass 0, code (3 - i) in
# pass 1 and code 1 in pass 2, so every pass is easy to read off by hand.
CALIBRATION = DisplayCalibration(
    instance_number=0,
    mode_index=1,
    flags=0,
    entries=(
        _entry(0, 3, 1, (10.0, 0.0, 0.0)),  # black
        _entry(1, 2, 1, (95.0, 0.0, 2.0)),  # white
        _entry(2, 1, 1, (85.0, -5.0, 80.0)),  # yellow
        _entry(3, 0, 1, (50.0, 60.0, 40.0)),  # red
    ),
)

# 5x2 indices: the fifth pixel of a row starts a second byte, which is padded with zeros.
INDICES = np.array([[0, 1, 2, 3, 1], [3, 2, 1, 0, 2]], dtype=np.uint8)


def test_exact_bytes_of_a_three_pass_frame() -> None:
    data = encode_multipass(INDICES, CALIBRATION, passes=3)

    pass0 = bytes([0b00_01_10_11, 0b01_00_00_00, 0b11_10_01_00, 0b10_00_00_00])
    pass1 = bytes([0b11_10_01_00, 0b10_00_00_00, 0b00_01_10_11, 0b01_00_00_00])
    pass2 = bytes([0b01_01_01_01, 0b01_00_00_00, 0b01_01_01_01, 0b01_00_00_00])
    assert data == pass0 + pass1 + pass2


def test_length_is_passes_times_rows_times_padded_row_bytes() -> None:
    assert len(encode_multipass(INDICES, CALIBRATION, passes=3)) == 3 * 2 * 2
    assert len(encode_multipass(np.zeros((4, 9), dtype=np.uint8), CALIBRATION, passes=2)) == 2 * 4 * 3


def test_a_pass_whose_codes_are_all_zero_is_an_all_zero_frame() -> None:
    calibration = DisplayCalibration(0, 1, 0, tuple(_entry(i, 0, 0, (50.0, 0.0, 0.0)) for i in range(4)))

    data = encode_multipass(INDICES, calibration, passes=2)

    assert data[4:] == bytes(4)
    assert data[:4] != bytes(4)


def test_codes_are_not_remapped_by_index_order() -> None:
    # Panel codes come from the entry, never from the index: an entry list in another order
    # gives the same codes for the same colours.
    reordered = DisplayCalibration(0, 1, 0, CALIBRATION.entries[::-1])
    flipped = (3 - INDICES).astype(np.uint8)

    assert encode_multipass(flipped, reordered, passes=3) == encode_multipass(INDICES, CALIBRATION, passes=3)


def test_an_index_outside_the_palette_raises() -> None:
    with pytest.raises(ImageEncodingError, match="palette"):
        encode_multipass(np.array([[4]], dtype=np.uint8), CALIBRATION, passes=3)


def test_more_passes_than_the_codes_hold_raises() -> None:
    with pytest.raises(ImageEncodingError, match="passes"):
        encode_multipass(INDICES, CALIBRATION, passes=9)


def test_mode_palette_keeps_the_media_relative_entries_in_order() -> None:
    """Structs 2.13: the entries are relative to the stock refresh's paper white; never renormalised."""
    palette = mode_palette(CALIBRATION)

    lightness = [entry.appearance[0] for entry in palette.entries]
    assert len(lightness) == 4
    assert lightness[0] < lightness[3] < lightness[2] < lightness[1]  # entry order kept
    assert lightness[1] == pytest.approx(95.0, abs=0.05)  # paper white below 100 is not stretched
    assert palette.measured is False


def test_a_state_lighter_than_paper_white_stays_lighter() -> None:
    k, w, lit = (10.0, 0.0, 0.0), (100.0, 0.0, 0.0), (101.5, 0.0, 0.0)
    calibration = DisplayCalibration(0, 1, 0, (_entry(0, 0, 0, k), _entry(1, 1, 1, w), _entry(1, 2, 1, lit)))

    lightness = [entry.appearance[0] for entry in mode_palette(calibration).entries]

    assert lightness == pytest.approx([10.0, 100.0, 101.5], abs=1e-6)


def test_mode_palette_adapts_d50_to_d65_with_bradford() -> None:
    """sRGB red: Lab (54.29, 80.81, 69.89) under D50 (Bradford) is (53.24, 80.09, 67.20) under D65."""
    red = _entry(3, 0, 1, (54.2917, 80.8125, 69.8851))
    calibration = DisplayCalibration(0, 1, 0, (CALIBRATION.entries[0], red))

    assert mode_palette(calibration).entries[1].appearance == pytest.approx((53.2408, 80.0925, 67.2032), abs=0.05)


def test_a_measured_calibration_gives_a_measured_palette() -> None:
    calibration = DisplayCalibration(0, 1, 0x01, CALIBRATION.entries)

    assert mode_palette(calibration).measured is True


def test_mode_palette_dithers_each_swatch_to_its_entry() -> None:
    from epaper_dithering import DitherMode, DitherOptions, dither_image

    palette = mode_palette(CALIBRATION)
    swatches = Image.new("RGB", (4, 1))
    for x, entry in enumerate(palette.entries):
        swatches.putpixel((x, 0), _lab_to_rgb(entry.appearance))

    indices = np.asarray(dither_image(swatches, palette, DitherOptions(mode=DitherMode.NONE)))

    assert indices.tolist() == [[0, 1, 2, 3]]


def test_an_empty_calibration_has_no_palette() -> None:
    with pytest.raises(ImageEncodingError, match="calibration"):
        mode_palette(DisplayCalibration(0, 1, 0, ()))


def _lab_to_rgb(lab: tuple[float, float, float]) -> tuple[int, int, int]:
    """CIELAB (D65) to 8-bit sRGB, clipped; enough to land a swatch on its own palette entry."""
    l_, a, b = lab
    fy = (l_ + 16) / 116
    fx, fz = fy + a / 500, fy - b / 200

    def f_inv(t: float) -> float:
        return t**3 if t**3 > 0.008856 else (t - 16 / 116) / 7.787

    x, y, z = 0.95047 * f_inv(fx), 1.0 * f_inv(fy), 1.08883 * f_inv(fz)
    rgb = (
        3.2406 * x - 1.5372 * y - 0.4986 * z,
        -0.9689 * x + 1.8758 * y + 0.0415 * z,
        0.0557 * x - 0.2040 * y + 1.0570 * z,
    )

    def gamma(c: float) -> int:
        c = max(0.0, min(1.0, c))
        c = 12.92 * c if c <= 0.0031308 else 1.055 * c ** (1 / 2.4) - 0.055
        return round(255 * c)

    return (gamma(rgb[0]), gamma(rgb[1]), gamma(rgb[2]))


# ── prepare_multipass: rotate -> fit -> dither against the mode's palette -> frames ─────────────

from pathlib import Path  # noqa: E402

from opendisplay.device.imaging import prepare_image, prepare_multipass  # noqa: E402
from opendisplay.protocol.config_parser import parse_config_response  # noqa: E402

ALPHA = parse_config_response(
    (Path(__file__).parent.parent / "fixtures" / "configs" / "bg22_alpha_drive_packets.bin").read_bytes()
)
COLOUR16 = next(m for m in ALPHA.display_modes if m.name == "colour16")
FULL = next(m for m in ALPHA.display_modes if m.name == "full")


def _photo(size: tuple[int, int] = (184, 360)) -> Image.Image:
    image = Image.new("RGB", size)
    for x in range(size[0]):
        for y in range(size[1]):
            image.putpixel((x, y), ((x * 7) % 256, (y * 3) % 256, ((x + y) * 5) % 256))
    return image


def test_colour16_frame_has_three_passes_of_the_display_size() -> None:
    data, preview = prepare_multipass(_photo(), ALPHA, COLOUR16)

    assert COLOUR16.passes == 3
    assert len(data) == 3 * 360 * 46  # 184 px = 46 bytes per row
    assert preview.size == (184, 360)


def test_a_multi_pass_mode_without_its_calibration_raises() -> None:
    config = ALPHA.__class__(
        **{
            **ALPHA.__dict__,
            "length_prefixed_packets": [p for p in ALPHA.length_prefixed_packets if p.packet_type != 0xB0],
        }
    )

    with pytest.raises(ImageEncodingError, match="0xB0"):
        prepare_multipass(_photo(), config, COLOUR16)


def test_a_single_pass_mode_is_the_normal_frame() -> None:
    data, _ = prepare_multipass(_photo(), ALPHA, FULL)
    normal, _, _ = prepare_image(_photo(), config=ALPHA, compress=False)

    assert data == normal


def test_the_source_is_rotated_and_fitted_as_for_a_normal_upload() -> None:
    wide = _photo((360, 184))  # landscape source on a portrait panel: fitted, not rejected

    data, preview = prepare_multipass(wide, ALPHA, COLOUR16)

    assert len(data) == 3 * 360 * 46 and preview.size == (184, 360)


def test_a_calibration_of_another_mode_is_not_used() -> None:
    from opendisplay.models.panel_drive import LengthPrefixedPacket

    packets = []
    for p in ALPHA.length_prefixed_packets:
        if p.packet_type == 0xB0:
            body = bytearray(p.body)
            body[1] = 7  # mode_index of a mode that does not exist
            p = LengthPrefixedPacket(number=p.number, packet_type=0xB0, body=bytes(body))
        packets.append(p)
    config = ALPHA.__class__(**{**ALPHA.__dict__, "length_prefixed_packets": packets})

    with pytest.raises(ImageEncodingError, match="0xB0"):
        prepare_multipass(_photo(), config, COLOUR16)


def test_a_multi_pass_mode_with_a_scheme_other_than_bwry16_raises() -> None:  # review M2
    import dataclasses

    with pytest.raises(ImageEncodingError, match="scheme"):
        prepare_multipass(_photo(), ALPHA, dataclasses.replace(COLOUR16, color_scheme=3))


def test_a_single_pass_mode_with_an_unknown_scheme_raises() -> None:  # review M2
    import dataclasses

    with pytest.raises(ImageEncodingError, match="scheme"):
        prepare_multipass(_photo(), ALPHA, dataclasses.replace(FULL, color_scheme=99))
    # Inheriting (0xFF), the display's own scheme (BWRY, 3) or another known one (test_mode_scheme) is fine.
    prepare_multipass(_photo(), ALPHA, dataclasses.replace(FULL, color_scheme=3))


def test_code_map_applies_to_a_single_pass_mode_but_never_to_multi_pass_codes() -> None:  # review I3
    import dataclasses

    from opendisplay.models.panel_drive import LengthPrefixedPacket

    def with_code_map(code_map: tuple[int, int, int, int]):  # noqa: ANN202
        packets = []
        for p in ALPHA.length_prefixed_packets:
            if p.packet_type == 0xB1:
                body = bytearray(p.body)
                body[7:11] = bytes(code_map)
                p = LengthPrefixedPacket(number=p.number, packet_type=0xB1, body=bytes(body))
            packets.append(p)
        return dataclasses.replace(ALPHA, length_prefixed_packets=packets)

    plain, swapped = with_code_map((0, 1, 2, 3)), with_code_map((0, 1, 3, 2))
    red_yellow = Image.new("RGB", (184, 360), (255, 0, 0))
    red_yellow.paste((255, 255, 0), (0, 180, 184, 360))

    full_plain, _ = prepare_multipass(red_yellow, plain, FULL, dither_mode=DitherMode.NONE)
    full_swapped, _ = prepare_multipass(red_yellow, swapped, FULL, dither_mode=DitherMode.NONE)
    assert full_plain != full_swapped  # single pass: the device's code_map is applied

    c16_plain, _ = prepare_multipass(red_yellow, plain, COLOUR16, dither_mode=DitherMode.NONE)
    c16_swapped, _ = prepare_multipass(red_yellow, swapped, COLOUR16, dither_mode=DitherMode.NONE)
    assert c16_plain == c16_swapped  # multi-pass codes are panel codes: code_map never applies


# ── Spectra 6: 3-bit codes (structs 2.4 cal_flags bit1), each pass a BWGBRY frame ──────────────
# Firmware_Unified docs/REFRESH_MODES.md "Multi-pass Spectra 6": pass frames are ordinary frames of
# the display's scheme (mode color_scheme 0xFF), codes K0 W1 Y2 R3 B5 G6, 4 and 7 hold.

import dataclasses  # noqa: E402
import struct  # noqa: E402

from opendisplay.encoding.layout import SPLIT_LAYOUT  # noqa: E402
from opendisplay.models.config import FrameLayout  # noqa: E402
from opendisplay.models.panel_drive import LengthPrefixedPacket  # noqa: E402

FLAG_3BIT, FLAG_4BIT = 0x02, 0x04


def _s6(codes: tuple[int, ...], lab: tuple[float, float, float]) -> CalibrationEntry:
    return CalibrationEntry(
        codes=sum(c << (3 * p) for p, c in enumerate(codes)), lab_l=lab[0], lab_a=lab[1], lab_b=lab[2]
    )


# Entry 0 = K then hold, 1 = W then B, 2 = Y then G, 3 = R then hold.
S6 = DisplayCalibration(
    instance_number=0,
    mode_index=1,
    flags=FLAG_3BIT,
    entries=(
        _s6((0, 4), (12.0, 9.0, -6.0)),
        _s6((1, 5), (45.0, 5.0, -30.0)),
        _s6((2, 6), (60.0, -20.0, 40.0)),
        _s6((3, 4), (35.0, 40.0, 25.0)),
    ),
)
S6_INDICES = np.array([[0, 1, 2, 3], [3, 2, 1, 0]], dtype=np.uint8)


@pytest.mark.parametrize(("flags", "bits"), [(0, 2), (0x01, 2), (FLAG_3BIT, 3), (FLAG_4BIT, 4), (0x08 | FLAG_3BIT, 3)])
def test_the_flags_name_the_code_width(flags: int, bits: int) -> None:
    calibration = dataclasses.replace(S6, flags=flags)

    assert calibration.code_bits == bits
    assert calibration.max_passes == 16 // bits


@pytest.mark.parametrize("flags", [FLAG_3BIT | FLAG_4BIT, 0x10, 0x80 | FLAG_3BIT])
def test_flags_this_library_does_not_know_leave_no_code_width(flags: int) -> None:
    """Structs: a host that does not know a cal_flags bit MUST NOT use the palette."""
    calibration = dataclasses.replace(S6, flags=flags)

    assert calibration.code_bits is None
    with pytest.raises(ImageEncodingError, match="flags"):
        encode_multipass(S6_INDICES, calibration, passes=2, bits=4)


def test_three_bit_codes_read_three_bits_per_pass() -> None:
    entry = _s6((6, 5, 7), (50.0, 0.0, 0.0))

    assert [entry.code_for_pass(p, code_bits=3) for p in range(3)] == [6, 5, 7]


def test_a_parsed_three_bit_calibration_reads_its_codes() -> None:
    body = bytes([0, 5, FLAG_3BIT | 0x01, 1]) + struct.pack("<Hhhh", 2 | (6 << 3), 6000, -2000, 4000)

    calibration = DisplayCalibration.from_body(body)

    assert calibration.code_bits == 3 and calibration.measured
    assert calibration.codes_for_pass(0) == (2,) and calibration.codes_for_pass(1) == (6,)


def test_exact_bytes_of_a_two_pass_spectra_frame() -> None:
    data = encode_multipass(S6_INDICES, S6, passes=2, bits=4, white=1)

    # Per pass, 4 bpp nibbles, first pixel in the high nibble, rows one after the other.
    assert data == bytes([0x01, 0x23, 0x32, 0x10]) + bytes([0x45, 0x64, 0x46, 0x54])


def test_a_split_layout_sends_each_pass_as_two_halves() -> None:
    data = encode_multipass(S6_INDICES, S6, passes=2, bits=4, layout=SPLIT_LAYOUT, white=1)

    # Per pass: the left halves of both rows, then the right halves.
    assert data == bytes([0x01, 0x32, 0x23, 0x10]) + bytes([0x45, 0x46, 0x64, 0x54])


def test_three_bit_codes_hold_at_most_five_passes() -> None:
    with pytest.raises(ImageEncodingError, match="1 to 5 passes"):
        encode_multipass(np.zeros((1, 2), dtype=np.uint8), S6, passes=6, bits=4)


def test_codes_wider_than_the_frame_pixel_are_refused() -> None:
    with pytest.raises(ImageEncodingError, match="3-bit"):
        encode_multipass(S6_INDICES, S6, passes=2, bits=2)


def _spectra_config(
    scheme: int = 4, mode_scheme: int = 0xFF, flags: int = FLAG_3BIT, layout: FrameLayout | None = None
):  # noqa: ANN202
    """The alpha fixture as a Spectra 6 panel whose mode 1 is a 2-pass mode with S6's palette."""
    display = dataclasses.replace(ALPHA.displays[0], color_scheme=scheme)
    if layout is not None:
        display = dataclasses.replace(display, **{f.name: getattr(layout, f.name) for f in dataclasses.fields(layout)})
    packets = []
    for p in ALPHA.length_prefixed_packets:
        body = p.body
        if p.packet_type == 0xAE and body[1] == COLOUR16.mode_index:
            body = body[:14] + bytes([mode_scheme, 2]) + body[16:]
        if p.packet_type == 0xB0 and body[1] == COLOUR16.mode_index:
            entries = b"".join(
                struct.pack("<Hhhh", e.codes, round(e.lab_l * 100), round(e.lab_a * 100), round(e.lab_b * 100))
                for e in S6.entries
            )
            body = bytes([body[0], body[1], flags, len(S6.entries)]) + entries
        packets.append(LengthPrefixedPacket(number=p.number, packet_type=p.packet_type, body=body))
    config = dataclasses.replace(ALPHA, displays=[display], length_prefixed_packets=packets)
    return config, next(m for m in config.display_modes if m.mode_index == COLOUR16.mode_index)


def _codes(data: bytes) -> set[int]:
    return {b >> 4 for b in data} | {b & 15 for b in data}


def test_a_spectra_mode_encodes_one_bwgbry_frame_per_pass() -> None:
    config, mode = _spectra_config()

    data, preview = prepare_multipass(_photo(), config, mode)

    assert mode.passes == 2
    assert len(data) == 2 * 360 * 92  # 184 px at 2 px per byte
    assert _codes(data) <= {0, 1, 2, 3, 4, 5, 6}
    assert preview.size == (184, 360)


@pytest.mark.parametrize(
    ("scheme", "layout"),
    [(8, None), (4, SPLIT_LAYOUT)],
    ids=["scheme-8 (firmware 3.0/3.1)", "scheme-4 + HALVES (structs 2.5)"],
)
def test_a_dual_controller_spectra_mode_sends_halves(scheme: int, layout: FrameLayout | None) -> None:
    config, mode = _spectra_config(scheme=scheme, layout=layout)
    plain_config, plain_mode = _spectra_config()

    data, _ = prepare_multipass(_photo(), config, mode, dither_mode=DitherMode.NONE)
    plain, _ = prepare_multipass(_photo(), plain_config, plain_mode, dither_mode=DitherMode.NONE)

    assert len(data) == len(plain) and data != plain
    rows, row_bytes = 360, 92
    for pass_index in range(2):
        frame = plain[pass_index * rows * row_bytes : (pass_index + 1) * rows * row_bytes]
        left = b"".join(frame[r * row_bytes : r * row_bytes + 46] for r in range(rows))
        right = b"".join(frame[r * row_bytes + 46 : (r + 1) * row_bytes] for r in range(rows))
        assert data[pass_index * rows * row_bytes : (pass_index + 1) * rows * row_bytes] == left + right


def test_a_spectra_mode_naming_the_display_scheme_is_the_same_as_inheriting_it() -> None:
    inherit_config, inherit = _spectra_config()
    named_config, named = _spectra_config(mode_scheme=4)

    assert (
        prepare_multipass(_photo(), inherit_config, inherit, dither_mode=DitherMode.NONE)[0]
        == prepare_multipass(_photo(), named_config, named, dither_mode=DitherMode.NONE)[0]
    )


@pytest.mark.parametrize(
    ("kwargs", "match"),
    [
        ({"flags": 0}, "2-bit codes"),  # a Spectra panel's pass frames need 3-bit codes
        ({"scheme": 3}, "3-bit codes"),  # a BWRY panel cannot take 3-bit codes
        ({"flags": FLAG_4BIT}, "4-bit codes"),  # 4-bit codes are single-pass palettes
        ({"flags": FLAG_3BIT | 0x20}, "flags"),  # a cal_flags bit this library does not know
    ],
)
def test_a_multi_pass_mode_the_spec_does_not_define_is_refused(kwargs: dict, match: str) -> None:
    config, mode = _spectra_config(**kwargs)

    with pytest.raises(ImageEncodingError, match=match):
        prepare_multipass(_photo(), config, mode)
