"""GRAY4 level -> panel code under the OpenDisplay standard (opendisplay_protocol.h § 11.6).

The 0xB1 code_map maps GRAY4 levels only when panel_flags bit 2 (GRAY4_MAP, structs 2.15) is set.
Without it: (3,2,1,0) for panel_ic 0x0028 / 0x0048, (3,1,2,0) for every other panel. Every 0xB1
written before 2.15 holds the BWRY default 00 01 02 03, which must not reach a GRAY4 frame.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from epaper_dithering import DitherMode
from PIL import Image
from test_profile import _config, _display

from opendisplay.device.imaging import _capabilities_from_config, prepare_image
from opendisplay.encoding import encode_gray4_bitplanes
from opendisplay.exceptions import ImageEncodingError
from opendisplay.models.config import GlobalConfig
from opendisplay.models.enums import ColorScheme
from opendisplay.models.panel_drive import DisplayPanel, LengthPrefixedPacket
from opendisplay.protocol.config_parser import parse_config_response

ALPHA = parse_config_response(
    (Path(__file__).parent.parent / "fixtures" / "configs" / "bg22_alpha_drive_packets.bin").read_bytes()
)
_PANEL_BODY = next(p.body for p in ALPHA.length_prefixed_packets if p.packet_type == 0xB1)
GRAY4_MAP = 0x04


def _panel(code_map: tuple[int, int, int, int], *, flags: int) -> LengthPrefixedPacket:
    body = bytearray(_PANEL_BODY)
    body[0] = 0  # instance
    body[1] = flags
    body[7:11] = bytes(code_map)
    return LengthPrefixedPacket(number=0, packet_type=0xB1, body=bytes(body))


def _gray4(panel_ic_type: int, packets: list[LengthPrefixedPacket] | None = None) -> GlobalConfig:
    display = _display(
        panel_ic_type=panel_ic_type, pixel_width=8, pixel_height=1, color_scheme=ColorScheme.GRAYSCALE_4, rotation=0
    )
    return _config(displays=[display], length_prefixed_packets=packets or [])


def _levels_image() -> Image.Image:
    """Levels 0..3 (black .. white), each twice, as grey pixels."""
    image = Image.new("RGB", (8, 1))
    for x in range(8):
        v = (0, 0x55, 0xAA, 0xFF)[x // 2]
        image.putpixel((x, 0), (v, v, v))
    return image


def _encode(config: GlobalConfig) -> bytes:
    data, _, _ = prepare_image(
        _levels_image(),
        config=config,
        dither_mode=DitherMode.NONE,
        compress=False,
        use_measured_palettes=False,
    )
    return data


def _expected(codes: tuple[int, int, int, int]) -> bytes:
    levels = Image.new("P", (8, 1))
    levels.putdata([x // 2 for x in range(8)])
    return b"".join(encode_gray4_bitplanes(levels, codes))


def test_the_flag_is_panel_flags_bit_2() -> None:
    assert DisplayPanel.from_body(_panel((3, 2, 1, 0), flags=GRAY4_MAP).body).gray4_map is True
    assert DisplayPanel.from_body(_panel((3, 2, 1, 0), flags=0x03).body).gray4_map is False


@pytest.mark.parametrize(
    ("panel_ic_type", "fallback"), [(0x0028, (3, 2, 1, 0)), (0x0048, (3, 2, 1, 0)), (0x0018, (3, 1, 2, 0))]
)
def test_a_pre_2_15_panel_packet_keeps_the_built_in_table(panel_ic_type: int, fallback: tuple[int, ...]) -> None:
    """The BWRY default 00 01 02 03 without GRAY4_MAP: the per-panel fallback, not the code_map."""
    config = _gray4(panel_ic_type, [_panel((0, 1, 2, 3), flags=0x01)])

    assert _capabilities_from_config(config).gray4_codes is None
    assert _encode(config) == _encode(_gray4(panel_ic_type)) == _expected(fallback)


def test_with_gray4_map_the_code_map_is_used() -> None:
    config = _gray4(0x0018, [_panel((3, 0, 1, 2), flags=GRAY4_MAP)])

    assert _capabilities_from_config(config).gray4_codes == (3, 0, 1, 2)
    assert _encode(config) == _expected((3, 0, 1, 2))
    assert _encode(config) != _encode(_gray4(0x0018))


def test_a_gray4_code_map_that_is_not_a_permutation_raises() -> None:
    with pytest.raises(ImageEncodingError, match="code_map"):
        _encode(_gray4(0x0018, [_panel((3, 3, 1, 0), flags=GRAY4_MAP)]))
