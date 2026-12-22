"""Config write helpers for device and install-time configuration."""

from __future__ import annotations

import logging
from collections.abc import Callable, Sequence
from typing import TYPE_CHECKING, Final

from ..exceptions import IdentNotSupportedError, InvalidResponseError, OpenDisplayTimeoutError
from ..models.config import FW_FLAG_THIRD_PARTY
from ..models.firmware import FirmwareVersion
from ..models.ident import IDENT_MIN_MAJOR
from ..models.panel_drive import LENGTH_PREFIXED_MIN_TYPE
from ..models.permissions import check_config_write, flags_for_write
from ..protocol.actions import added_store_action_steps, edit_action_table_config
from ..protocol.config_crc import config_crc_needs_uid
from ..protocol.config_parser import PACKET_TYPE_MANUFACTURER, iter_config_packets
from ..protocol.config_serializer import calculate_config_crc
from ..sec2.wire import CMD_SEC_STATUS, parse_sec_status

if TYPE_CHECKING:
    from ..models.actions import ActionEntry, ActionStep
    from ..models.config import GlobalConfig
    from .facade import OpenDisplayDevice

_LOGGER = logging.getLogger(__name__)
_SD_CARD_TYPE: Final = 1  # OD_FLASH_IC_SD_CARD
_FLAGS_OFFSET: Final = 2 + 16  # firmware_flags in a 0x02 packet, after its number and type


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
    conn = device._conn  # pylint: disable=protected-access
    try:
        # Asked once: a second answer would be taken for the reply to the config write. Read past other
        # frames instead, since a proxy may repeat one of the config read.
        await conn.write_command(CMD_SEC_STATUS.to_bytes(2, "big"))
        for _ in range(device.MAX_STRAY_CONFIG_FRAMES + 1):
            frame = await conn.read_response(timeout=device.TIMEOUT_IDENT)
            if frame[1:2] == CMD_SEC_STATUS.to_bytes() and frame[0] in (0x00, 0xFF):
                return parse_sec_status(frame).uid
    except (OpenDisplayTimeoutError, InvalidResponseError) as err:  # firmware 2.x has no SEC_STATUS
        _LOGGER.debug("No uid from %s: %s", device.mac_address, err)
    return None


async def _action_config_for_write(device: OpenDisplayDevice, raw: bytes, updated: bytes) -> bytes:
    """``config_for_write()`` for an edited config container, keeping every byte but 0x02 byte 16 (§ 11.7)."""
    # pylint: disable=protected-access
    # Read from the packets: a config too incomplete for a GlobalConfig still has its flags. Without
    # a 0x02 none is set, as in firmware; a short 0x02 never gets here (the edit cannot parse it).
    stored = [
        packet[_FLAGS_OFFSET]
        for packet_type, packet in iter_config_packets(raw[3:-2])
        if packet_type == PACKET_TYPE_MANUFACTURER
    ]
    # The action runner answered, and only firmware 3.x has one, so an unread version is not needed.
    firmware = device._fw_version or FirmwareVersion(major=IDENT_MIN_MAJOR, minor=0, sha="", patch=0)
    # Third-party firmware sets its flag on every config read. Only then is an unknown identity
    # worth a round trip: fw_target decides, since the flag can also be copied.
    if (
        any(flags & FW_FLAG_THIRD_PARTY for flags in stored)
        and firmware["major"] >= IDENT_MIN_MAJOR
        and not device._ident_asked
    ):
        try:
            await device.read_ident()
        except (IdentNotSupportedError, InvalidResponseError) as err:
            _LOGGER.debug("No identity from %s: %s", device.mac_address, err)

    packets = list(iter_config_packets(updated[3:-2]))
    plain = all(packet_type is None or packet_type < LENGTH_PREFIXED_MIN_TYPE for packet_type, _ in packets)
    # Firmware uses the last 0x02 for its own state, but refuses a write with THIRD_PARTY in any.
    check_config_write(stored[-1] if stored else 0, firmware, device._ident, plain=plain)
    data = bytearray(updated[:3])
    for packet_type, packet in packets:
        start = len(data)
        data += packet
        if packet_type == PACKET_TYPE_MANUFACTURER:
            flags = packet[_FLAGS_OFFSET]
            data[start + _FLAGS_OFFSET] = flags_for_write(flags, flags, firmware, device._ident)
    return bytes(data) + calculate_config_crc(bytes(data)).to_bytes(2, "little")


async def write_action_config(
    device: OpenDisplayDevice,
    raw: bytes,
    edit: Callable[[tuple[ActionEntry, ...] | None], Sequence[ActionEntry] | None],
) -> bytes:
    """Commit an action edit, once the display may take it, and return the config as written.

    Newly authored store steps also need qualified support.
    """
    qualified_steps: tuple[ActionStep, ...] = ()

    def capture_qualified_steps(entries: tuple[ActionEntry, ...] | None) -> Sequence[ActionEntry] | None:
        nonlocal qualified_steps
        updated = edit(entries)
        qualified_steps = added_store_action_steps(entries or (), updated or ())
        return updated

    uid = await uid_for_config_crc(device, raw)
    updated = edit_action_table_config(raw, capture_qualified_steps, uid=uid)
    if updated != raw:
        updated = await _action_config_for_write(device, raw, updated)
        if qualified_steps:
            async with device.stores._qualified_action_write(qualified_steps):  # pylint: disable=protected-access
                await device._write_config_bytes(updated, previous=raw)  # pylint: disable=protected-access
        else:
            await device._write_config_bytes(updated, previous=raw)  # pylint: disable=protected-access
    return updated
