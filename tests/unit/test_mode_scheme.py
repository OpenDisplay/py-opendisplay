"""A single-pass drive mode packs its frame at its own scheme, dithered to its own 0xB0 palette.

The reTerminal E1003's IT8951 runs 1-bit modes (du, a2) and 16-gray modes (gl16, gray16) from one
config: the 0x20 display is MONO, and a 16-gray mode names scheme 6 in its 0xAE packet. Firmware
sizes and loads the frame from the mode's scheme (``od_cmd_drive.c``: the mode's, or the display's
when it inherits). A single-pass mode may carry a 0xB0 palette; it replaces the built-in one when
its entries are exactly the frame's codes in order (structs 2.10, ``CODES_4BIT`` for 16-gray).
"""

from __future__ import annotations

import dataclasses
import struct

import numpy as np
from PIL import Image
from test_profile import _config, _display

from opendisplay.device.drive_write import drive_frame_key, mode_scheme, plan_rect
from opendisplay.device.imaging import prepare_image, prepare_multipass
from opendisplay.encoding.multipass import single_pass_palette
from opendisplay.encoding.rect import Rect
from opendisplay.models.config import GlobalConfig
from opendisplay.models.enums import ColorScheme
from opendisplay.models.panel_drive import DisplayCalibration, DisplayMode, LengthPrefixedPacket

W, H = 64, 8
CODES_3BIT, CODES_4BIT = 0x02, 0x04


def _mode(index: int, name: str, scheme: int, slot: int) -> LengthPrefixedPacket:
    """A built-in controller mode (0xAE, no sequence), from the E1003 preset's du."""
    body = bytearray.fromhex("0004647500000000000000000000000100000001ffffffffffffff00000000000000000000010400ff00ff00")
    body[1] = index
    body[2:14] = name.encode().ljust(12, b"\x00")
    body[14] = scheme
    body[19] = slot
    return LengthPrefixedPacket(number=10 + index, packet_type=0xAE, body=bytes(body))


def _calibration_body(mode_index: int, flags: int, lightness: list[float], codes: list[int] | None = None) -> bytes:
    codes = list(range(len(lightness))) if codes is None else codes
    head = struct.pack("<BBBB", 0, mode_index, flags, len(lightness))
    return head + b"".join(struct.pack("<Hhhh", c, round(lab * 100), 0, 0) for c, lab in zip(codes, lightness))


# A 16-gray ramp unlike the built-in one: dark levels bunched near black.
RAMP = [20.0 + 5 * i * i / 15 for i in range(16)]


def _e1003(*b0: LengthPrefixedPacket) -> GlobalConfig:
    packets = [
        LengthPrefixedPacket(number=5, packet_type=0xB3, body=b"\x00\x01"),
        _mode(4, "du", 0, 1),
        _mode(7, "gl16", 6, 3),
        _mode(11, "load", 6, 0xFE),
        _mode(12, "loadbw", 0, 0xFE),
        *b0,
    ]
    display = _display(pixel_width=W, pixel_height=H, rotation=0, color_scheme=ColorScheme.MONO, panel_ic_type=3000)
    return _config(displays=[display], length_prefixed_packets=packets)


def _gl16_palette() -> LengthPrefixedPacket:
    return LengthPrefixedPacket(number=40, packet_type=0xB0, body=_calibration_body(7, CODES_4BIT, RAMP))


def _named(config: GlobalConfig, name: str) -> DisplayMode:
    return next(m for m in config.display_modes if m.name == name)


def _gray_photo() -> Image.Image:
    ramp = np.tile(np.linspace(0, 255, W, dtype=np.uint8), (H, 1))
    return Image.fromarray(np.stack([ramp] * 3, axis=-1), "RGB")


def _as_gray16(config: GlobalConfig) -> GlobalConfig:
    display = dataclasses.replace(config.displays[0], color_scheme=ColorScheme.GRAYSCALE_16)
    return dataclasses.replace(config, displays=[display])


def test_a_16_gray_mode_on_a_1_bit_display_packs_4_bits_per_pixel() -> None:
    config = _e1003()

    data, _ = prepare_multipass(_gray_photo(), config, _named(config, "gl16"), use_measured_palettes=False)
    normal, _, _ = prepare_image(_gray_photo(), config=_as_gray16(config), use_measured_palettes=False, compress=False)

    assert len(data) == W * H // 2
    assert data == normal


def test_a_1_bit_mode_on_the_same_display_still_packs_1_bit() -> None:
    config = _e1003()

    data, _ = prepare_multipass(_gray_photo(), config, _named(config, "du"))

    assert len(data) == W * H // 8


def test_a_16_gray_mode_dithers_to_its_own_palette() -> None:
    config = _e1003(_gl16_palette())
    calibration = config.display_calibrations[0]
    palette = single_pass_palette(calibration, ColorScheme.GRAYSCALE_16)
    assert palette is not None

    data, _ = prepare_multipass(_gray_photo(), config, _named(config, "gl16"))
    expected, _, _ = prepare_image(_gray_photo(), config=_as_gray16(config), palette=palette, compress=False)
    built_in, _, _ = prepare_image(_gray_photo(), config=_as_gray16(config), compress=False)

    assert data == expected
    assert data != built_in


def test_without_measured_palettes_the_mode_palette_is_not_used() -> None:
    config = _e1003(_gl16_palette())

    data, _ = prepare_multipass(_gray_photo(), config, _named(config, "gl16"), use_measured_palettes=False)
    built_in, _, _ = prepare_image(
        _gray_photo(), config=_as_gray16(config), use_measured_palettes=False, compress=False
    )

    assert data == built_in


def _calibration(flags: int, lightness: list[float], codes: list[int] | None = None) -> DisplayCalibration:
    return DisplayCalibration.from_body(_calibration_body(7, flags, lightness, codes))


def test_a_16_gray_palette_is_sixteen_4_bit_codes_in_order() -> None:
    palette = single_pass_palette(_calibration(CODES_4BIT, RAMP), ColorScheme.GRAYSCALE_16)

    assert palette is not None and len(palette.entries) == 16


def test_a_palette_whose_codes_are_not_the_frame_codes_is_not_used() -> None:
    shuffled = list(range(16))
    shuffled[3], shuffled[4] = shuffled[4], shuffled[3]

    assert single_pass_palette(_calibration(CODES_4BIT, RAMP, shuffled), ColorScheme.GRAYSCALE_16) is None
    assert single_pass_palette(_calibration(CODES_4BIT, RAMP[:15]), ColorScheme.GRAYSCALE_16) is None
    # 16-gray codes need 4 bits: 2-bit or 3-bit code words cannot name them.
    assert single_pass_palette(_calibration(0, RAMP), ColorScheme.GRAYSCALE_16) is None
    assert single_pass_palette(_calibration(CODES_3BIT, RAMP), ColorScheme.GRAYSCALE_16) is None
    # Both code widths at once is no layout at all.
    assert single_pass_palette(_calibration(CODES_3BIT | CODES_4BIT, RAMP), ColorScheme.GRAYSCALE_16) is None


def test_a_palette_with_the_paper_white_tail_is_used_as_it_is() -> None:
    """Structs 2.13: ABS_WHITE (bit 3) appends the paper white's absolute Lab, for previews only."""
    ABS_WHITE = 0x08
    tail = struct.pack("<hhh", 9150, -120, 310)
    plain = DisplayCalibration.from_body(_calibration_body(7, CODES_4BIT, RAMP))
    with_white = DisplayCalibration.from_body(_calibration_body(7, CODES_4BIT | ABS_WHITE, RAMP) + tail)

    palette = single_pass_palette(with_white, ColorScheme.GRAYSCALE_16)
    without = single_pass_palette(plain, ColorScheme.GRAYSCALE_16)

    assert palette is not None and without is not None
    assert palette.entries == without.entries


def test_a_1_bit_palette_is_black_and_white_as_2_bit_codes() -> None:
    assert single_pass_palette(_calibration(0, [40.3, 100.0]), ColorScheme.MONO) is not None
    assert single_pass_palette(_calibration(CODES_4BIT, [40.3, 100.0]), ColorScheme.MONO) is None


def test_a_scheme_whose_codes_are_not_its_indices_takes_no_mode_palette() -> None:
    # BWGBRY's frame codes skip 4, and BWRY goes through the panel's code_map.
    six = [10.0, 95.0, 85.0, 50.0, 40.0, 60.0]
    assert single_pass_palette(_calibration(CODES_3BIT, six), ColorScheme.BWGBRY) is None
    assert single_pass_palette(_calibration(0, six[:4]), ColorScheme.BWRY) is None


def test_the_frame_key_names_the_mode_scheme() -> None:
    config = _e1003()
    display = config.displays[0]

    du, gl16 = _named(config, "du"), _named(config, "gl16")

    assert (mode_scheme(du, display), mode_scheme(gl16, display)) == (0, 6)
    assert drive_frame_key(display, mode_scheme(du, display)) != drive_frame_key(display, mode_scheme(gl16, display))


def test_a_16_gray_rectangle_is_cut_at_4_bits_per_pixel() -> None:
    config = _e1003()
    display, gl16 = config.displays[0], _named(config, "gl16")
    prior = bytes([0xFF]) * (W * H // 2)
    frame = bytearray(prior)
    frame[2 * (W // 2) + 5] = 0x00  # row 2, pixels 10 and 11 go black

    write = plan_rect(gl16, display, bytes(frame), prior)

    assert write is not None
    assert write.rect == Rect(8, 2, 8, 1)  # rect_align 8
    assert write.data == bytes([0xFF, 0x00, 0xFF, 0xFF])
