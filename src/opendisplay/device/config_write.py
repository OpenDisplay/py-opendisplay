"""Config write helpers for device and install-time configuration."""

from __future__ import annotations

import logging
from collections.abc import Callable, Sequence
from contextlib import nullcontext
from typing import TYPE_CHECKING, Final

from ..exceptions import IdentNotSupportedError, InvalidResponseError, OpenDisplayTimeoutError
from ..models.config import FW_FLAG_THIRD_PARTY
from ..models.firmware import FirmwareVersion
from ..models.ident import IDENT_MIN_MAJOR
from ..models.panel_drive import LENGTH_PREFIXED_MIN_TYPE
from ..models.permissions import check_config_write, flags_for_write
from ..protocol.actions import added_store_action_steps, edit_action_packets, serialize_action_config
from ..protocol.config_crc import config_crc_needs_uid
from ..protocol.config_parser import PACKET_TYPE_MANUFACTURER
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


async def _apply_action_permissions(device: OpenDisplayDevice, packets: list[bytes]) -> None:
    """Apply the same write policy to action edits as to full configs (§ 11.7)."""
    # pylint: disable=protected-access
    # Action edits leave every manufacturer packet intact, even on incomplete configs.
    # The last 0x02 controls read-only status, but a copied flag must be cleared in every 0x02.
    manufacturers = [
        (i, packet[_FLAGS_OFFSET]) for i, packet in enumerate(packets) if packet[1] == PACKET_TYPE_MANUFACTURER
    ]
    stored = manufacturers[-1][1] if manufacturers else 0
    # The action runner answered, and only firmware 3.x has one, so an unread version is not needed.
    firmware = device._fw_version or FirmwareVersion(major=IDENT_MIN_MAJOR, minor=0, sha="", patch=0)
    # Third-party firmware reports major >= 3 and sets its flag on every read (§ 11.1(13)).
    # READ_IDENT distinguishes a copied flag. On 2.x the byte is reserved.
    if (
        any(flags & FW_FLAG_THIRD_PARTY for _, flags in manufacturers)
        and firmware["major"] >= IDENT_MIN_MAJOR
        and not device._ident_answered
    ):
        try:
            await device.read_ident()
        except IdentNotSupportedError as err:
            if err.timed_out:
                raise IdentNotSupportedError(
                    "READ_IDENT timed out, so nothing was written. Retry the edit.", timed_out=True
                ) from err

    plain = all(packet[1] < LENGTH_PREFIXED_MIN_TYPE for packet in packets)
    check_config_write(stored, firmware, device._ident, plain=plain)
    for i, flags in manufacturers:
        allowed = flags_for_write(flags, flags, firmware, device._ident)
        if allowed != flags:
            packet = packets[i]
            packets[i] = packet[:_FLAGS_OFFSET] + bytes([allowed]) + packet[_FLAGS_OFFSET + 1 :]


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
    packets = edit_action_packets(raw, capture_qualified_steps, uid=uid)
    if packets is None:
        return raw
    await _apply_action_permissions(device, packets)
    updated = serialize_action_config(raw, packets)
    # pylint: disable=protected-access
    guard = device.stores._qualified_action_write(qualified_steps) if qualified_steps else nullcontext()
    async with guard:
        await device._write_config_bytes(updated, previous=raw)
    return updated
