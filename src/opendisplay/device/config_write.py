"""Warnings shared by device writes and install-time config writes."""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Final

if TYPE_CHECKING:
    from ..models.config import GlobalConfig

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
