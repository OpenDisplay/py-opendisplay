"""The frame layout packer against the firmware's own vectors, byte for byte.

``tests/fixtures/frame_layout.inc`` is Firmware_Unified ``tests/vectors/frame_layout.inc``
(upstream/main 217b029, structs 2.5), which the firmware's frame walker is tested against
(``tests/host/color_test.c``). Every case packs the raster ``_code`` below.
"""

from __future__ import annotations

import re
from pathlib import Path

import numpy as np
import pytest

from opendisplay.encoding.layout import lay_out_plane
from opendisplay.models.frame_layout import FrameLayout

_INC = Path(__file__).resolve().parents[1] / "fixtures" / "frame_layout.inc"
_TWO_PLANE_SCHEMES = {1, 2, 5}  # BWR, BWY, GRAY4


def _code(x: int, y: int, plane: int, bits: int) -> int:
    return ((x * 7 + y * 13 + plane * 5) ^ (x >> 2)) & ((1 << bits) - 1)


def _cases() -> list[tuple[str, list[int], bytes]]:
    text = _INC.read_text()
    arrays = {
        name: bytes(int(v, 16) for v in re.findall(r"0x([0-9A-F]{2})", body))
        for name, body in re.findall(r"static const uint8_t (k_fl_\d+_\d+)\[\d+\] = \{(.*?)\};", text, re.S)
    }
    rows = re.findall(r'\{ "(.*?)", ([\du, ]+?), (k_fl_\d+_\d+), (\d+)u \}', text)
    cases = []
    for label, numbers, name, size in rows:
        values = [int(v) for v in re.findall(r"(\d+)u", numbers)]
        assert len(arrays[name]) == int(size), label
        cases.append((label, values, arrays[name]))
    return cases


CASES = _cases()


def test_every_firmware_case_was_read() -> None:
    assert len(CASES) == 16


@pytest.mark.parametrize(("label", "values", "expected"), CASES, ids=[c[0] for c in CASES])
def test_matches_the_firmware_vector(label: str, values: list[int], expected: bytes) -> None:
    del label
    scheme, bits, plane, white, width, height = values[:6]
    frame_split, frame_scan, plane_invert, pixel_pack, row_order, part_width, part_stride = values[6:]
    layout = FrameLayout.from_mapping(
        {
            "frame_split": frame_split,
            "frame_scan": frame_scan,
            "plane_invert": plane_invert,
            "pixel_pack": pixel_pack,
            "row_order": row_order,
            "part_width": part_width,
            "part_stride": part_stride,
        }
    )
    codes = np.array([[_code(x, y, plane, bits) for x in range(width)] for y in range(height)], dtype=np.uint8)
    planes = 2 if scheme in _TWO_PLANE_SCHEMES else 1

    assert lay_out_plane(codes, bits, layout, white=white, plane=plane, planes=planes) == expected
