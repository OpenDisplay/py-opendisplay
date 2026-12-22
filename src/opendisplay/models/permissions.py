"""What a client may offer for a display: third-party firmware and read-only configs (§ 11.7). No I/O.

opendisplay_protocol.h § 11.7 (protocol 2.9, structs 2.15). Who runs the display is decided by
READ_IDENT ``fw_target`` (the trust order): 0x80 is third-party firmware whatever 0x02 byte 16
says, and on OpenDisplay firmware (0x01-0x06) a THIRD_PARTY bit in byte 16 is a config copied from
a third-party display. ``firmware_flags`` bit 1 CONFIG_READ_ONLY makes the config read-only::

    display                          config   presets/  OD firmware factory
                                     write    drive     update      reset
    third-party, READ_ONLY set       no       no        no          no
    third-party, READ_ONLY clear     yes (1)  no        no          no
    OpenDisplay fw, READ_ONLY set    no       no        yes         yes (2)
    OpenDisplay fw, READ_ONLY clear  yes      yes       yes         yes
    (1) plain packets only, with a warning. (2) clears the lock.

Firmware 2.x is outside the standard and does not know byte 16, so its flags are ignored there.
"""

from __future__ import annotations

import dataclasses
import logging
from dataclasses import dataclass

from ..exceptions import ConfigReadOnlyError, NotPermittedError
from .config import FW_FLAG_CONFIG_READ_ONLY, FW_FLAG_THIRD_PARTY, GlobalConfig
from .firmware import FirmwareVersion
from .ident import DeviceIdent

__all__ = [
    "OPEN",
    "Permissions",
    "check_config_write",
    "config_for_write",
    "flags_apply",
    "flags_for_write",
    "permissions_for",
]

_LOGGER = logging.getLogger(__name__)

_FLAGS_MIN_MAJOR = 3  # 2.x firmware predates firmware_flags


@dataclass(frozen=True)
class Permissions:
    """What may be offered for a display (opendisplay_protocol.h § 11.7).

    Attributes:
        config_write: The config may be written (0x0041 / 0x0042 / 0x0045).
        plain_packets_only: Only the plain packets (0x01-0x2D) may be written: no presets or drive
            packets (0x80 and up). Set for third-party firmware, which also deserves a warning.
        presets: Presets and drive data may be written.
        firmware_update: OpenDisplay firmware may be installed (0x0051, SMP, AppLoader).
        factory_reset: Offering a factory reset makes sense (it clears a read-only lock).
    """

    config_write: bool
    plain_packets_only: bool
    presets: bool
    firmware_update: bool
    factory_reset: bool


#: Everything allowed: OpenDisplay firmware whose config is not read-only.
OPEN = Permissions(config_write=True, plain_packets_only=False, presets=True, firmware_update=True, factory_reset=True)


def flags_apply(firmware: FirmwareVersion, ident: DeviceIdent | None) -> bool:
    """Whether the display's ``firmware_flags`` mean anything.

    Third-party firmware always reports them; OpenDisplay firmware from 0x0043 major 3 on (2.x
    predates the field). A third-party display's 0x0043 is its own version and is not consulted.
    """
    return (ident is not None and ident.third_party) or firmware["major"] >= _FLAGS_MIN_MAJOR


def permissions_for(firmware: FirmwareVersion, config: GlobalConfig | None, ident: DeviceIdent | None) -> Permissions:
    """The § 11.7 matrix for a display, from its 0x0043 version, stored config and READ_IDENT answer.

    A display that did not answer READ_IDENT is taken for OpenDisplay firmware: third-party
    firmware must answer it (§ 11.1(13)).
    """
    return _permissions(firmware, config.manufacturer.firmware_flags if config is not None else 0, ident)


def _permissions(firmware: FirmwareVersion, stored_flags: int, ident: DeviceIdent | None) -> Permissions:
    third_party = ident is not None and ident.third_party
    read_only = flags_apply(firmware, ident) and bool(stored_flags & FW_FLAG_CONFIG_READ_ONLY)
    if third_party:
        return Permissions(
            config_write=not read_only,
            plain_packets_only=True,
            presets=False,
            firmware_update=False,
            factory_reset=False,
        )
    return Permissions(
        config_write=not read_only,
        plain_packets_only=False,
        presets=not read_only,
        firmware_update=True,
        factory_reset=True,
    )


def check_config_write(stored_flags: int, firmware: FirmwareVersion, ident: DeviceIdent | None, *, plain: bool) -> None:
    """Refuse a config write this display does not take (§ 11.7), and warn about third-party firmware.

    ``stored_flags`` is byte 16 of the 0x02 the display stores (0 when it has none); ``plain`` says
    the config to write has plain packets (0x01-0x2D) only.

    Raises:
        ConfigReadOnlyError: The stored config is read-only; nothing may be written.
        NotPermittedError: A third-party display and a config that is not plain.
    """
    permissions = _permissions(firmware, stored_flags, ident)
    if not permissions.config_write:
        raise ConfigReadOnlyError()
    if permissions.plain_packets_only:
        if not plain:
            raise NotPermittedError(
                "A third-party display takes plain config packets only (0x01-0x2D); this config carries "
                "presets, drive packets or an action table (0x80 and up)"
            )
        _LOGGER.warning(
            "Writing the config of a display that runs third-party firmware; that firmware decides what it uses"
        )


def flags_for_write(flags: int, stored_flags: int, firmware: FirmwareVersion, ident: DeviceIdent | None) -> int:
    """Byte 16 of 0x02 as it may be written to this display; see ``config_for_write``."""
    if not flags_apply(firmware, ident):
        return flags
    if ident is not None and ident.third_party:
        return stored_flags
    if flags & FW_FLAG_THIRD_PARTY:
        _LOGGER.info("Clearing a THIRD_PARTY flag copied into this config: the display runs OpenDisplay firmware")
        flags &= ~FW_FLAG_THIRD_PARTY
    if flags & FW_FLAG_CONFIG_READ_ONLY:
        _LOGGER.warning(
            "This config sets CONFIG_READ_ONLY: the display will refuse config writes until a factory reset "
            "(five quick power cycles) or a reflash"
        )
    return flags


def config_for_write(
    config: GlobalConfig, current: GlobalConfig | None, firmware: FirmwareVersion, ident: DeviceIdent | None
) -> GlobalConfig:
    """``config`` as it may be written to this display, or the reason it may not (§ 11.7).

    ``current`` is the config the display stores (``None`` when it has none). Byte 16 of 0x02
    (``firmware_flags``) is the display's state, not the config's content:

    - third-party firmware: plain packets only, with a warning; byte 16 is kept as read (the
      firmware reports its own flags whatever is written);
    - OpenDisplay firmware: a THIRD_PARTY bit (a config copied from a third-party display) is
      cleared, since OpenDisplay firmware from protocol 2.9 refuses such a write; setting
      CONFIG_READ_ONLY locks the config until a factory reset or a reflash, so it is warned about;
    - firmware 2.x: byte 16 is reserved there and written as given.

    Raises:
        ConfigReadOnlyError: The stored config is read-only; nothing may be written.
        NotPermittedError: A third-party display and a config with presets or drive packets.
    """
    stored = current.manufacturer.firmware_flags if current is not None else None
    check_config_write(stored or 0, firmware, ident, plain=not config.length_prefixed_packets)
    flags = config.manufacturer.firmware_flags
    flags = flags_for_write(flags, flags if stored is None else stored, firmware, ident)
    if flags == config.manufacturer.firmware_flags:
        return config
    return dataclasses.replace(config, manufacturer=dataclasses.replace(config.manufacturer, firmware_flags=flags))
