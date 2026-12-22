"""Config write helpers for device and install-time configuration."""

from __future__ import annotations

import logging
from collections.abc import Callable, Sequence
from typing import TYPE_CHECKING, Final

from ..exceptions import InvalidResponseError, OpenDisplayTimeoutError
from ..protocol.actions import added_store_action_steps, edit_action_table_config
from ..protocol.config_crc import config_crc_needs_uid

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


async def uid_for_config_crc(device: OpenDisplayDevice, raw: bytes) -> bytes | None:
    """The display's uid if the CRC of its config cannot be checked without it, and the display tells."""
    if not config_crc_needs_uid(raw):
        return None
    for _ in range(2):  # a proxy may repeat a config frame ahead of the first answer
        try:
            return (await device.read_sec_status()).uid
        except InvalidResponseError as err:
            _LOGGER.debug("No uid from %s: %s", device.mac_address, err)
        except OpenDisplayTimeoutError as err:  # firmware 2.x has no SEC_STATUS
            _LOGGER.debug("No uid from %s: %s", device.mac_address, err)
            break
    return None


async def write_action_config(
    device: OpenDisplayDevice,
    raw: bytes,
    edit: Callable[[tuple[ActionEntry, ...] | None], Sequence[ActionEntry] | None],
) -> bytes:
    """Commit an action edit, checking qualified support for newly authored store steps."""
    qualified_steps: tuple[ActionStep, ...] = ()

    def capture_qualified_steps(entries: tuple[ActionEntry, ...] | None) -> Sequence[ActionEntry] | None:
        nonlocal qualified_steps
        updated = edit(entries)
        qualified_steps = added_store_action_steps(entries or (), updated or ())
        return updated

    uid = await uid_for_config_crc(device, raw)
    updated = edit_action_table_config(raw, capture_qualified_steps, uid=uid)
    if updated != raw:
        if qualified_steps:
            async with device.stores._qualified_action_write(raw, qualified_steps):  # pylint: disable=protected-access
                await device._write_config_bytes(updated, previous=raw)  # pylint: disable=protected-access
        else:
            await device._write_config_bytes(updated, previous=raw)  # pylint: disable=protected-access
    return updated
