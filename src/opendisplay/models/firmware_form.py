"""The form of a config a given firmware takes: colour scheme 8 versus BWGBRY + frame_split HALVES.

A dual-controller Spectra 6 panel's frame is BWGBRY sent in two halves. Firmware 2.x and
Firmware_Unified 3.0/3.1 say so with colour scheme 8 (BWGBRY_SPLIT) and route the halves by it;
they ignore the 0x20 frame layout bytes. Firmware 3.2 (protocol structs 2.5) says it with scheme
4 + ``frame_split`` HALVES and refuses scheme 8. Both forms are the same frame, so the library
writes whichever the device's firmware takes (``config_for_firmware``) and reads either. No I/O.

A drive mode (0xAE) names its own scheme, and 3.2 counts a display as having drive data only when
mode 0's scheme is the display's or "inherit" (``od_cfg_has_drive_data``). So the display's modes
that carry the old scheme change with it.
"""

from __future__ import annotations

import dataclasses
from collections.abc import Awaitable, Callable
from contextlib import suppress
from typing import Final

from ..exceptions import IdentNotSupportedError, InvalidResponseError, NotPermittedError
from .config import DisplayConfig, GlobalConfig
from .enums import ColorScheme, FrameSplit
from .firmware import FirmwareVersion
from .frame_layout import FrameLayout
from .ident import DeviceIdent
from .panel_drive import PACKET_TYPE_DISPLAY_MODE, LengthPrefixedPacket

__all__ = [
    "FRAME_LAYOUT_FIRMWARE",
    "checked_wifi_password",
    "config_for_firmware",
    "honours_frame_layout",
    "knows_frame_layout",
]

FRAME_LAYOUT_FIRMWARE: Final = (3, 2)  # Firmware_Unified 3.2.0 reads the 0x20 frame layout
_LONG_PASSWORD_LEVEL: Final = 11  # READ_IDENT proto_minor (protocol 4.2) of a display that reads password_ext
_HALVES: Final = FrameLayout(frame_split=FrameSplit.HALVES)
_MODE_SCHEME_OFFSET: Final = 14  # display_mode body: instance, index, name[12], then color_scheme


def knows_frame_layout(firmware: FirmwareVersion) -> bool:
    """The firmware reads the 0x20 frame layout and refuses colour scheme 8 (3.2 on)."""
    return (firmware["major"], firmware["minor"]) >= FRAME_LAYOUT_FIRMWARE


def honours_frame_layout(firmware: FirmwareVersion | None, ident: DeviceIdent | None) -> bool:
    """Whether the display applies a frame layout that reorders pixels (opendisplay_protocol.h § 11.3).

    It does when it reports the standard (READ_IDENT ``proto_minor`` >= 9), or runs OpenDisplay
    firmware (``fw_target`` 0x01-0x06) whose 0x0043 reports 3.2 or later. Anything else, a display
    that did not answer READ_IDENT included, does not, and a client refuses to send it such a frame.
    """
    if ident is None:
        return False
    if ident.conforms:
        return True
    return ident.opendisplay_firmware and firmware is not None and knows_frame_layout(firmware)


async def checked_wifi_password(
    config: GlobalConfig, ident: DeviceIdent | None, read_ident: Callable[[], Awaitable[DeviceIdent]]
) -> GlobalConfig:
    """``config``, unless the display would only read a part of its WiFi password.

    Raises:
        NotPermittedError: The password has more than 32 bytes and the display does not take that.
    """
    wifi = config.wifi_config
    if wifi is None or not any(wifi.password[32:]):
        return config
    if ident is None:
        with suppress(IdentNotSupportedError, InvalidResponseError):
            ident = await read_ident()
    if ident is None or ident.proto_minor < _LONG_PASSWORD_LEVEL:
        raise NotPermittedError(
            "This display takes a WiFi password of at most 32 bytes. Update its firmware for a longer one; "
            "nothing was sent."
        )
    return config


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


def _mode_for(packet: LengthPrefixedPacket, schemes: dict[int, tuple[int, int]]) -> LengthPrefixedPacket:
    """A display_mode packet with the scheme its display changed from replaced by the new one."""
    body = packet.body
    if packet.packet_type != PACKET_TYPE_DISPLAY_MODE or len(body) <= _MODE_SCHEME_OFFSET or body[0] not in schemes:
        return packet
    old, new = schemes[body[0]]
    if body[_MODE_SCHEME_OFFSET] != old:
        return packet  # inherit (0xFF), or a mode that renders a scheme of its own
    patched = body[:_MODE_SCHEME_OFFSET] + bytes([new]) + body[_MODE_SCHEME_OFFSET + 1 :]
    return dataclasses.replace(packet, body=patched)


def config_for_firmware(
    config: GlobalConfig, firmware: FirmwareVersion, ident: DeviceIdent | None = None
) -> GlobalConfig:
    """``config`` in the form ``firmware`` takes; ``config`` itself when nothing changes.

    On 3.2 and later scheme 8 becomes scheme 4 + HALVES; before 3.2, scheme 4 + HALVES becomes
    scheme 8. The display's drive modes that name the old scheme follow it. Any other display,
    layout or packet is left as it is.

    A third-party display (``ident.third_party``) is never given scheme 8, which the standard
    retires, whatever its 0x0043 version says: that version is its own (§ 11.2(4)).
    """
    aware = (ident is not None and ident.third_party) or knows_frame_layout(firmware)
    displays = [_display_for(d, aware) for d in config.displays]
    if all(new is old for new, old in zip(displays, config.displays, strict=True)):
        return config
    schemes = {
        new.instance_number: (old.color_scheme, new.color_scheme)
        for new, old in zip(displays, config.displays, strict=True)
        if new is not old
    }
    packets = [_mode_for(p, schemes) for p in config.length_prefixed_packets]
    return dataclasses.replace(config, displays=displays, length_prefixed_packets=packets)
