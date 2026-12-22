"""Config write helpers for device and install-time configuration."""

from __future__ import annotations

import logging
from collections.abc import Callable, Sequence
from typing import TYPE_CHECKING, Final

from ..exceptions import ConfigParseError, IdentNotSupportedError, InvalidResponseError
from ..models.firmware import FirmwareVersion
from ..models.ident import IDENT_MIN_MAJOR
from ..models.panel_drive import LENGTH_PREFIXED_MIN_TYPE
from ..models.permissions import check_config_write
from ..protocol.actions import added_store_action_steps, edit_action_table_config
from ..protocol.config_parser import iter_config_packets, parse_config_response

if TYPE_CHECKING:
    from ..models.actions import ActionEntry, ActionStep
    from ..models.config import GlobalConfig
    from .facade import OpenDisplayDevice

_LOGGER = logging.getLogger(__name__)
_SD_CARD_TYPE: Final = 1  # OD_FLASH_IC_SD_CARD


def warn_flash_config_counts(config: GlobalConfig) -> None:
    """Warn once for each FlashConfig writer limit exceeded."""
    total = len(config.flash_configs)
    if total > 2:
        _LOGGER.warning(
            "This config has %d flash and SD card records (maximum 2). The display keeps the first two "
            "and ignores the rest. Remove the extra records.",
            total,
        )

    sd_count = sum(flash.flash_ic_type == _SD_CARD_TYPE for flash in config.flash_configs)
    if sd_count > 1:
        _LOGGER.warning(
            "This config has %d SD cards, but only one is supported. The display uses at most one of them "
            "and may use none. Remove all but one.",
            sd_count,
        )


async def _check_action_write(device: OpenDisplayDevice, raw: bytes, updated: bytes) -> None:
    """Refuse an action edit as ``dev.config.write()`` would refuse the edited config (§ 11.7)."""
    # pylint: disable=protected-access
    try:
        current = parse_config_response(raw, require_display=False)
    except ConfigParseError:  # incomplete; it has no usable flags
        current = None
    # Third-party firmware sets its flag on every config read. Only then is an unknown identity
    # worth a round trip: fw_target decides, since the flag can also be copied.
    if current is not None and current.manufacturer.third_party_flag and not device._ident_asked:
        try:
            await device.read_ident()
        except (IdentNotSupportedError, InvalidResponseError) as err:
            _LOGGER.debug("No identity from %s: %s", device.mac_address, err)
    # The action runner answered, and only firmware 3.x has one, so an unread version is not needed.
    firmware = device._fw_version or FirmwareVersion(major=IDENT_MIN_MAJOR, minor=0, sha="", patch=0)
    plain = all(
        packet_type is None or packet_type < LENGTH_PREFIXED_MIN_TYPE
        for packet_type, _ in iter_config_packets(updated[3:-2])
    )
    check_config_write(current, firmware, device._ident, plain=plain)


async def write_action_config(
    device: OpenDisplayDevice,
    raw: bytes,
    edit: Callable[[tuple[ActionEntry, ...] | None], Sequence[ActionEntry] | None],
) -> bytes:
    """Commit an action edit, once the display may take it.

    Newly authored store steps also need qualified support.
    """
    qualified_steps: tuple[ActionStep, ...] = ()

    def capture_qualified_steps(entries: tuple[ActionEntry, ...] | None) -> Sequence[ActionEntry] | None:
        nonlocal qualified_steps
        updated = edit(entries)
        qualified_steps = added_store_action_steps(entries or (), updated or ())
        return updated

    updated = edit_action_table_config(raw, capture_qualified_steps)
    if updated != raw:
        await _check_action_write(device, raw, updated)
        if qualified_steps:
            async with device.stores._qualified_action_write(qualified_steps):  # pylint: disable=protected-access
                await device._write_config_bytes(updated, previous=raw)  # pylint: disable=protected-access
        else:
            await device._write_config_bytes(updated, previous=raw)  # pylint: disable=protected-access
    return updated
