"""The frame layout on odd panel widths, against Firmware_Unified's own layout code.

``tests/fixtures/frame_layout_firmware/vectors.json`` comes from the firmware's
``od_color.c`` (see ``generate.py`` there): whether it accepts each layout, the frame size and
the bytes its walker emits. The library must refuse what the firmware refuses, and pack the same
bytes at the same frame size for what it accepts (opendisplay_protocol.h § 11.5).

The vectors come from the firmware that conforms to the standard (Firmware_Unified PR #156,
READ_IDENT proto_minor 9), which also refuses INTERLEAVE with part_width x 2 % 8 != 0; older
firmware accepts it and sizes each row of a pair on its own.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import numpy as np
import pytest

from opendisplay.encoding.layout import frame_size, lay_out_plane
from opendisplay.exceptions import FrameLayoutError
from opendisplay.models.enums import RowOrder
from opendisplay.models.frame_layout import FrameLayout

_DOC = json.loads((Path(__file__).parents[1] / "fixtures" / "frame_layout_firmware" / "vectors.json").read_text())
CASES: list[dict[str, Any]] = [dict(zip(_DOC["fields"], row, strict=True)) for row in _DOC["cases"]]
_LAYOUT_FIELDS = ("frame_split", "frame_scan", "plane_invert", "pixel_pack", "row_order", "part_width", "part_stride")


def _codes(case: dict[str, Any]) -> np.ndarray:
    x = np.arange(case["width"])
    y = np.arange(case["height"])[:, None]
    return (((x * 7 + y * 13 + case["plane"] * 5) ^ (x >> 2)) & ((1 << case["bits"]) - 1)).astype(np.uint8)


def _lay(case: dict[str, Any]) -> bytes:
    layout = FrameLayout(**{f: case[f] for f in _LAYOUT_FIELDS})
    planes = 2 if case["scheme"] in (1, 2, 5) else 1
    return lay_out_plane(_codes(case), case["bits"], layout, white=case["white"], plane=case["plane"], planes=planes)


def test_the_vectors_cover_every_outcome() -> None:
    assert len(CASES) == 1100
    accepted = [c for c in CASES if c["firmware"] == "accepts"]
    assert len(accepted) == 402
    assert not [c for c in accepted if c["row_order"] == RowOrder.INTERLEAVE]  # no width here is a multiple of 4
    assert {c["width"] for c in accepted} == {1, 3, 6, 10, 13}


@pytest.mark.parametrize("case", CASES, ids=[c["label"] for c in CASES])
def test_matches_the_firmware(case: dict[str, Any]) -> None:
    if case["firmware"] == "refuses":
        with pytest.raises(FrameLayoutError):
            _lay(case)
        return
    assert _lay(case).hex() == case["hex"]
    layout = FrameLayout(**{f: case[f] for f in _LAYOUT_FIELDS if f != "plane_invert"})
    assert frame_size(layout, case["scheme"], case["width"], case["height"]) == case["frame_bytes"]
