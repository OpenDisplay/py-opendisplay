"""Board-specific probes and alternate drive sets extracted from simple-config presets."""

from __future__ import annotations

import json
from functools import cache
from importlib.resources import files
from typing import TypedDict

from ..models.config import GlobalConfig
from ..models.panel_drive import (
    MODE_SEQ_LEN_MASK,
    PACKET_TYPE_DISPLAY_ALT,
    PACKET_TYPE_DISPLAY_CONTROLLER,
    PACKET_TYPE_DISPLAY_MODE,
    PACKET_TYPE_DISPLAY_PANEL,
    DisplayPanel,
    LengthPrefixedPacket,
)
from .database import _packets


class _Preset(TypedDict):
    board_index: int
    display_index: int
    manufacturer_id: int
    board_type: int
    board_revision: int
    ic_type: int
    drive_class: str
    panel_ic_type: int
    panel_ic_type_2x: int | None
    pixel_width: int
    pixel_height: int
    color_scheme: int
    packets: list[dict[str, int | str]]


@cache
def _presets() -> list[_Preset]:
    presets: list[_Preset] = json.loads(files(__package__).joinpath("panel_candidates.json").read_bytes())
    return presets


def _lookup(config: GlobalConfig, panel: int, drive_class: str) -> tuple[_Preset | None, str | None]:
    mfr, display = config.manufacturer, config.displays[0]
    matches = []
    mismatches: set[str] = set()
    for preset in _presets():
        if (mfr.manufacturer_id, mfr.board_type, panel) != (
            preset["manufacturer_id"],
            preset["board_type"],
            preset["panel_ic_type"],
        ):
            continue
        fields = {
            "board_revision": mfr.board_revision == preset["board_revision"],
            "simple_config_driver_index": mfr.simple_config_driver_index in (0, preset["board_index"]),
            "simple_config_display_index": mfr.simple_config_display_index in (0, preset["display_index"]),
            "ic_type": config.system.ic_type == preset["ic_type"],
            "drive class": drive_class == preset["drive_class"],
            "previous panel_ic_type": display.panel_ic_type in (panel, preset["panel_ic_type_2x"]),
            "pixel_width": display.pixel_width == preset["pixel_width"],
            "pixel_height": display.pixel_height == preset["pixel_height"],
            "color_scheme": display.color_scheme == preset["color_scheme"],
        }
        if all(fields.values()):
            matches.append(preset)
        mismatches.update(field for field, agrees in fields.items() if not agrees)
    if len(matches) == 1:
        return matches[0], None
    if matches:
        return None, "multiple alternate presets match"
    return None, f"the preset differs in {', '.join(sorted(mismatches))}" if mismatches else None


def _contract(packet_type: int, body: bytes) -> tuple[bool, tuple[int, ...]] | tuple[bytes, bytes]:
    if packet_type == PACKET_TYPE_DISPLAY_PANEL:
        panel = DisplayPanel.from_body(body)
        return panel.gray4_map, panel.code_map
    # Compare the wire tail, including unknown fields, without interpreting the alternate as a mode.
    head = 37
    end = head + (int.from_bytes(body[35:head], "little") & MODE_SEQ_LEN_MASK)
    if len(body) < end:
        raise ValueError("short display mode")
    return body[14:16], body[end:]  # stored color_scheme and passes, then the complete tail


def _compose_candidates(
    config: GlobalConfig, panel: int, drive_class: str, written: GlobalConfig
) -> tuple[tuple[LengthPrefixedPacket, ...], str | None]:
    preset, why = _lookup(config, panel, drive_class)
    if preset is None:
        return (), why
    packets = _packets(preset["packets"])
    owner = bytes([written.displays[0].instance_number])
    default: dict[tuple[int, bytes], bytes] = {}
    for p in written.length_prefixed_packets:
        if p.body[:1] == owner:
            sub = p.body[1:2] if p.packet_type == PACKET_TYPE_DISPLAY_MODE else b""
            default.setdefault((p.packet_type, sub), p.body)  # firmware uses the first copy
    if (PACKET_TYPE_DISPLAY_CONTROLLER, b"") in default:
        return (), "the display has a controller packet (0xB3)"
    mismatch = "the default drive data differs from the alternate's panel map or mode contract"
    try:
        for p in packets:
            if p.packet_type != PACKET_TYPE_DISPLAY_ALT:
                continue
            inner, body = p.body[1], p.body[2:]
            if inner in (PACKET_TYPE_DISPLAY_PANEL, PACKET_TYPE_DISPLAY_MODE):
                sub = body[1:2] if inner == PACKET_TYPE_DISPLAY_MODE else b""
                if _contract(inner, body) != _contract(inner, default[inner, sub]):
                    return (), mismatch
    except (IndexError, KeyError, ValueError):
        return (), mismatch
    return packets, None
