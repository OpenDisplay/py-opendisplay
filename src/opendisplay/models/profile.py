"""One description of a connected device, built from data already read.

``build_profile`` is pure: it combines the firmware version, the stored config (if any) and the
identity (if the device answered READ_IDENT) into a ``DeviceProfile``. It performs no I/O.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
from typing import Final

from .config import FW_FLAG_CONFIG_READ_ONLY, FW_FLAG_THIRD_PARTY, DisplayConfig, GlobalConfig
from .enums import ColorScheme, ICType
from .firmware import FirmwareVersion
from .ident import DeviceIdent, FirmwareTarget
from .panel_drive import COLOR_SCHEME_INHERIT, NATIVE_LOAD_STATE, DisplayMode
from .permissions import OPEN, Permissions, flags_apply, permissions_for

DEFAULT_MAX_CONFIG: Final = 4096  # config size limit assumed when the identity does not state one
PARTIAL_MODE_NAME: Final = "partial"  # reserved mode name that enables partial updates on 3.0
# Modes a caller does not name: each is reached another way.
_RESERVED_MODES: Final = {
    "fast": "'fast' is reached with refresh_mode=RefreshMode.FAST",
    PARTIAL_MODE_NAME: "'partial' is reached with a PartialState (partial updates)",
}

# The 3.0 partial rules below mirror Firmware_Unified f6d3a83 (2026-11-15); re-check them there.
_PARTIAL_GEOMETRY_SCHEMES: Final = frozenset({ColorScheme.MONO})  # shared/core/od_color.c direct geometry
# targets/esp32-idf/src/od_controller_esp.cpp from_packet(): a 0xB3 body the firmware accepts.
_CONTROLLER_BODY_MIN: Final = 12
_CONTROLLER_VERSION: Final = 0
_CONTROLLER_IT8951: Final = 1
_CONTROLLER_PARALLEL: Final = 2
_PARALLEL_PANELS: Final = range(1, 4)  # Inkplate 5 V2, Inkplate 10, PaperS3
_NATIVE_NO_PARTIAL_SCHEME: Final = 9  # GRAY8 (od_color.h), not a ColorScheme member
_NO_FASTEPD_IC_TYPES: Final = frozenset({ICType.ESP32_C3, ICType.ESP32_C6})  # builds without FastEPD

_TARGET_BY_IC_TYPE: Final[dict[int, FirmwareTarget]] = {
    ICType.NRF52840: FirmwareTarget.NRF52840,
    ICType.ESP32_S3: FirmwareTarget.ESP32,
    ICType.ESP32_C3: FirmwareTarget.ESP32,
    ICType.ESP32_C6: FirmwareTarget.ESP32,
    ICType.NRF52811: FirmwareTarget.NRF52811,
    ICType.EFR32BG22: FirmwareTarget.EFR32BG22,
}


class Generation(Enum):
    """Firmware generation, decided by the firmware major version alone."""

    V2 = "2.x"  # firmware major below 3
    V3 = "3.x"  # firmware major 3 and up: config-driven, SEC2


@dataclass(frozen=True)
class ProfileMode:
    """One drive mode of display 0, as declared by a 0xAE packet.

    Attributes:
        mode_index: The id a host names when starting a transfer in this mode.
        name: The mode name, e.g. ``"full"``, ``"fast"``, ``"partial"``, ``"colour16"``.
        color_scheme: The raw scheme value the mode renders, or ``None`` when it inherits the
            display's (0x20) scheme. Mode-level schemes such as BWRY16 (10) live only here.
        passes: Frames one transfer in this mode streams.
    """

    mode_index: int
    name: str
    color_scheme: int | None
    passes: int


@dataclass(frozen=True)
class DeviceProfile:  # pylint: disable=too-many-instance-attributes
    """What the library knows about a connected device.

    Attributes:
        generation: Firmware generation, from the firmware major version.
        firmware: The firmware version as read.
        target: Firmware family, from the identity; else mapped from the config's ``ic_type``;
            else ``None``.
        ident: The identity; ``None`` when it was not asked (2.x) or not answered.
        ident_missing: A 3.x device did not answer READ_IDENT.
        configured: A config with at least one display is stored.
        needs_migration: 3.x only: the identity says so, or (without an identity tail) a
            configured display has no drive packets.
        width: Display 0 of the config, else display record 0 of the identity, else ``None``.
        height: As ``width``.
        color_scheme: As ``width``; the enum when known, the raw value when not. On 3.0 this is
            the base scheme: the pixel format of mode 0, which every upload without a named
            mode uses. A mode may render another scheme; see ``drive_modes``.
        rotation: Display 0 of the config, else ``None``.
        max_config: Largest config the device stores: the identity's value, else 4096.
        supports_partial: Display 0 supports partial (0x76) updates. On 2.x, from the display's
            0x20 flag. On 3.0, as the firmware decides it, without the 0x20 flag: on an ESP32
            with a native controller driver (0xB3 IT8951 or parallel), any scheme but GRAY8;
            otherwise a mode named "partial", no pending migration, a scheme with partial
            geometry (MONO), and not an EFR32BG22. Not modelled: the "partial" mode's
            temperature window. The device's refusal of a partial START stays authoritative.
        supports_pipe: Display 0 advertises PIPE_WRITE.
        supports_compression: Display 0 accepts compressed uploads (ZIP or streaming).
        drive_modes: Display 0's drive modes (0xAE), in ``mode_index`` order; the first packet
            per ``mode_index`` wins. A built-in controller's load-state modes are left out: no
            caller names one, ``show()`` sends one itself when the controller asks.
        code_map: Logical colour index to panel code, from display 0's first 0xB1 packet.
        third_party: The display runs third-party firmware (READ_IDENT ``fw_target`` 0x80): its
            vendor is the config's ``manufacturer_id`` and its version 0x0043, which says nothing
            about the protocol (opendisplay_protocol.h § 11.7).
        config_read_only: The stored config's ``firmware_flags`` say it cannot be written.
        copied_third_party_flag: OpenDisplay firmware whose config carries a THIRD_PARTY flag, copied
            from a third-party display. It is ignored, and a config write clears it.
        permissions: What may be offered for this display (§ 11.7): config writes, presets,
            firmware updates, factory reset.
    """

    generation: Generation
    firmware: FirmwareVersion
    target: FirmwareTarget | int | None
    ident: DeviceIdent | None
    ident_missing: bool
    configured: bool
    needs_migration: bool
    width: int | None
    height: int | None
    color_scheme: ColorScheme | int | None
    rotation: int | None
    max_config: int
    supports_partial: bool
    supports_pipe: bool
    supports_compression: bool
    drive_modes: tuple[ProfileMode, ...]
    code_map: tuple[int, int, int, int] | None
    third_party: bool = False
    config_read_only: bool = False
    copied_third_party_flag: bool = False
    permissions: Permissions = OPEN

    @property
    def drive_mode_names(self) -> tuple[str, ...]:
        """The names of ``drive_modes``, in the same order."""
        return tuple(mode.name for mode in self.drive_modes)


def _color_scheme(raw: int) -> ColorScheme | int:
    try:
        return ColorScheme.from_value(raw)
    except ValueError:
        return raw


def _target(config: GlobalConfig | None, ident: DeviceIdent | None) -> FirmwareTarget | int | None:
    if ident is not None:
        return ident.fw_target
    if config is None:
        return None
    return _TARGET_BY_IC_TYPE.get(config.system.ic_type)


def _needs_migration(generation: Generation, config: GlobalConfig | None, ident: DeviceIdent | None) -> bool:
    if generation is Generation.V2:
        return False
    if ident is not None and ident.needs_migration is not None:
        return ident.needs_migration
    if config is None or not config.displays:
        return False
    return not config.display_modes and not config.display_controllers


def _drive_modes(config: GlobalConfig | None, display: DisplayConfig | None) -> tuple[ProfileMode, ...]:
    if config is None or display is None:
        return ()
    first: dict[int, ProfileMode] = {}
    for mode in config.display_modes:
        if mode.instance_number != display.instance_number or mode.mode_index in first:
            continue
        if not mode.sequence and mode.lut_slots[:1] == (NATIVE_LOAD_STATE,):
            continue  # a built-in controller's load-state mode: show() sends it when the controller asks
        scheme = None if mode.color_scheme == COLOR_SCHEME_INHERIT else mode.color_scheme
        first[mode.mode_index] = ProfileMode(mode.mode_index, mode.name, scheme, mode.passes)
    return tuple(first[index] for index in sorted(first))


def find_drive_mode(config: GlobalConfig | None, name: str) -> DisplayMode:
    """Display 0's drive mode called ``name`` (case-insensitive), as ``config`` declares it. No I/O.

    The modes are those of ``DeviceProfile.drive_modes`` built from the same config.

    Raises:
        ValueError: ``name`` is "fast" or "partial" (reached through the refresh mode or a
            PartialState), or a name the config does not declare.
    """
    key = name.lower()
    if key in _RESERVED_MODES:
        raise ValueError(f"{_RESERVED_MODES[key]}; mode= names a drive mode such as 'colour16'")
    display = config.displays[0] if config is not None and config.displays else None
    modes = _drive_modes(config, display)
    known = {m.name.lower(): m for m in modes}
    if config is None or display is None or key not in known:
        names = ", ".join(m.name for m in modes) or "none"
        raise ValueError(f"Unknown drive mode '{name}'; the device has: {names}")
    index, instance = known[key].mode_index, display.instance_number
    return next(m for m in config.display_modes if m.mode_index == index and m.instance_number == instance)


def _native_controller(config: GlobalConfig, display: DisplayConfig) -> bool:
    """Whether display 0 is driven by a built-in controller driver the firmware accepts."""
    if config.system.ic_type in _NO_FASTEPD_IC_TYPES:
        return False
    body = next((p.body for p in config.display_controllers if p.body[:1] == bytes([display.instance_number])), None)
    if body is None or len(body) < _CONTROLLER_BODY_MIN or body[1] != _CONTROLLER_VERSION:
        return False
    if body[2] == _CONTROLLER_PARALLEL:
        return body[7] in _PARALLEL_PANELS
    return body[2] == _CONTROLLER_IT8951


def _supports_partial(  # pylint: disable=too-many-arguments
    generation: Generation,
    config: GlobalConfig | None,
    display: DisplayConfig | None,
    modes: tuple[ProfileMode, ...],
    target: FirmwareTarget | int | None,
    needs_migration: bool,
) -> bool:
    if config is None or display is None:
        return False
    if generation is Generation.V2:
        return bool(display.partial_update_support)
    # targets/esp32-idf/src/display_service.cpp od_xfer_app_panel_info(): a native driver enables
    # partial whatever the modes say; otherwise partial_enabled needs a usable "partial" mode and
    # no pending migration, and the geometry must allow partial. efr32bg22-slc never enables it.
    if target == FirmwareTarget.ESP32 and _native_controller(config, display):
        return display.color_scheme != _NATIVE_NO_PARTIAL_SCHEME
    return (
        any(mode.name.lower() == PARTIAL_MODE_NAME for mode in modes)
        and not needs_migration
        and display.color_scheme in _PARTIAL_GEOMETRY_SCHEMES
        and target != FirmwareTarget.EFR32BG22
    )


def build_profile(
    firmware: FirmwareVersion,
    config: GlobalConfig | None,
    ident: DeviceIdent | None,
    *,
    ident_missing: bool = False,
) -> DeviceProfile:
    """Describe a device from its firmware version, stored config and identity. No I/O.

    Args:
        firmware: Firmware version as read from the device.
        config: Stored config, or ``None`` when the device has none.
        ident: Identity, or ``None`` when not asked or not answered.
        ident_missing: The device was asked for its identity and did not answer.
    """
    generation = Generation.V3 if firmware["major"] >= 3 else Generation.V2
    display: DisplayConfig | None = config.displays[0] if config is not None and config.displays else None

    width: int | None = None
    height: int | None = None
    color_scheme: ColorScheme | int | None = None
    if display is not None:
        width, height = display.pixel_width, display.pixel_height
        color_scheme = _color_scheme(display.color_scheme)
    elif ident is not None and ident.displays:
        record = ident.displays[0]
        width, height = record.pixel_width, record.pixel_height
        color_scheme = _color_scheme(record.color_scheme)

    code_map: tuple[int, int, int, int] | None = None
    if config is not None and display is not None:
        code_map = next(
            (p.code_map for p in config.display_panels if p.instance_number == display.instance_number), None
        )

    drive_modes = _drive_modes(config, display)
    target = _target(config, ident)
    needs_migration = _needs_migration(generation, config, ident)
    third_party = ident is not None and ident.third_party
    flags = config.manufacturer.firmware_flags if config is not None and flags_apply(firmware, ident) else 0
    return DeviceProfile(
        generation=generation,
        firmware=firmware,
        target=target,
        ident=ident,
        ident_missing=ident_missing,
        configured=display is not None,
        needs_migration=needs_migration,
        width=width,
        height=height,
        color_scheme=color_scheme,
        rotation=display.rotation if display is not None else None,
        max_config=ident.max_config if ident is not None and ident.max_config is not None else DEFAULT_MAX_CONFIG,
        supports_partial=_supports_partial(generation, config, display, drive_modes, target, needs_migration),
        supports_pipe=display.supports_pipe_write if display is not None else False,
        supports_compression=(
            display.supports_zip or display.supports_streaming_decompression if display is not None else False
        ),
        drive_modes=drive_modes,
        code_map=code_map,
        third_party=third_party,
        config_read_only=bool(flags & FW_FLAG_CONFIG_READ_ONLY),
        copied_third_party_flag=not third_party and bool(flags & FW_FLAG_THIRD_PARTY),
        permissions=permissions_for(firmware, config, ident),
    )
