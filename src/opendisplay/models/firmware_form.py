"""The form of a config a given firmware takes: colour scheme 8 versus BWGBRY + frame_split HALVES.

A dual-controller Spectra 6 panel's frame is BWGBRY sent in two halves. Firmware 2.x and
Firmware_Unified 3.0/3.1 say so with colour scheme 8 (BWGBRY_SPLIT) and route the halves by it;
they ignore the 0x20 frame layout bytes. Firmware 3.2 (protocol structs 2.5) says it with scheme
4 + ``frame_split`` HALVES and refuses scheme 8. Both forms are the same frame, so the library
writes whichever the device's firmware takes (``config_for_firmware``) and reads either. No I/O.
"""

from __future__ import annotations

import dataclasses
from typing import Final

from .config import DisplayConfig, GlobalConfig
from .enums import ColorScheme, FrameSplit
from .firmware import FirmwareVersion
from .frame_layout import FrameLayout

__all__ = ["FRAME_LAYOUT_FIRMWARE", "config_for_firmware", "knows_frame_layout"]

FRAME_LAYOUT_FIRMWARE: Final = (3, 2)  # Firmware_Unified 3.2.0 reads the 0x20 frame layout
_HALVES: Final = FrameLayout(frame_split=FrameSplit.HALVES)


def knows_frame_layout(firmware: FirmwareVersion) -> bool:
    """The firmware reads the 0x20 frame layout and refuses colour scheme 8 (3.2 on)."""
    return (firmware["major"], firmware["minor"]) >= FRAME_LAYOUT_FIRMWARE


def _with_layout(display: DisplayConfig, scheme: int, layout: FrameLayout) -> DisplayConfig:
    return dataclasses.replace(
        display,
        color_scheme=scheme,
        frame_split=layout.frame_split,
        frame_scan=layout.frame_scan,
        part_width=layout.part_width,
        part_stride=layout.part_stride,
        plane_invert=layout.plane_invert,
        pixel_pack=layout.pixel_pack,
        row_order=layout.row_order,
        reserved=layout.reserved,
    )


def _display_for(display: DisplayConfig, layout_aware: bool) -> DisplayConfig:
    if layout_aware and display.color_scheme == ColorScheme.BWGBRY_SPLIT and display.frame_layout.is_default:
        return _with_layout(display, ColorScheme.BWGBRY, _HALVES)
    if not layout_aware and display.color_scheme == ColorScheme.BWGBRY and display.frame_layout == _HALVES:
        return _with_layout(display, ColorScheme.BWGBRY_SPLIT, FrameLayout())
    return display


def config_for_firmware(config: GlobalConfig, firmware: FirmwareVersion) -> GlobalConfig:
    """``config`` in the form ``firmware`` takes; ``config`` itself when nothing changes.

    On 3.2 and later scheme 8 becomes scheme 4 + HALVES; before 3.2, scheme 4 + HALVES becomes
    scheme 8. Any other display, layout or packet is left as it is.
    """
    aware = knows_frame_layout(firmware)
    displays = [_display_for(d, aware) for d in config.displays]
    if all(new is old for new, old in zip(displays, config.displays, strict=True)):
        return config
    return dataclasses.replace(config, displays=displays)
