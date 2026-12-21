"""CMD_DEEP_SLEEP (0x0053): the fire-and-forget short form, and the extended form with a cycle; CMD_POWER_OFF (0x0052).

The extended form (protocol 2.7) is ESP32 firmware from 3.3.0 on (Firmware_Unified 3036d93). That
release implements it but reports protocol minor 5, so the firmware version decides, not
READ_IDENT. A BG22 refuses it (EM4 has no timer wake) and nRF targets have no deep sleep.
"""

from __future__ import annotations

import logging
from typing import Final

from ..exceptions import (
    DeepSleepCycleNotSupportedError,
    DeepSleepCycleUnconfirmedError,
    DeepSleepRefusedError,
    OpenDisplayConnectionError,
    OpenDisplayTimeoutError,
    ProtocolError,
)
from ..models.config import GlobalConfig
from ..models.deep_sleep import DeepSleepCycle
from ..models.enums import ICType
from ..models.firmware import FirmwareVersion
from ..protocol import CommandCode, build_deep_sleep_command, build_power_off_command, validate_ack_response
from ..protocol.responses import parse_deep_sleep_answer, unpack_command_code
from .channel import SecureChannel

_LOGGER = logging.getLogger(__name__)

_CYCLE_IC_TYPES: Final = frozenset({ICType.ESP32_S3, ICType.ESP32_C3, ICType.ESP32_C6})
_CYCLE_FIRMWARE: Final = (3, 3)


def require_deep_sleep_cycle(
    config: GlobalConfig | None, firmware: FirmwareVersion, *, third_party: bool = False
) -> None:
    """Raise unless this device takes the extended CMD_DEEP_SLEEP (an ESP32 on firmware 3.3.0 on).

    A third-party display (READ_IDENT ``fw_target`` 0x80) is refused: its 0x0043 version is its
    own, so it says nothing about the extended form, and the standard defines no other signal.
    """
    if third_party:
        raise DeepSleepCycleNotSupportedError(
            "A deep-sleep cycle needs OpenDisplay firmware 3.3.0 or later; this display runs third-party firmware"
        )
    if config is None or config.system.ic_type not in _CYCLE_IC_TYPES:
        raise DeepSleepCycleNotSupportedError(
            "A deep-sleep cycle needs an ESP32 device: others have no timed wake from deep sleep"
        )
    if (firmware["major"], firmware["minor"]) < _CYCLE_FIRMWARE:
        raise DeepSleepCycleNotSupportedError(
            "A deep-sleep cycle needs firmware 3.3.0 or later, "
            f"this device runs {firmware['major']}.{firmware['minor']}"
        )


async def deep_sleep_short(channel: SecureChannel, duration_seconds: int | None, *, ack_timeout: float) -> None:
    """The short form: fire-and-forget, so a drop or a missing ACK is success.

    - ESP32 with a D-FF power latch: firmware ACKs 0x0053, then powers off after ~100 ms.
    - ESP32 without a power latch: enters deep sleep at once, tearing down BLE with no ACK.
    - Silabs Flex: ACKs 0x0053, then closes the connection and enters EM4.

    Raises:
        DeepSleepRefusedError: The device answered with a 0xFF53 refusal.
    """
    try:
        await channel.write_last(build_deep_sleep_command(duration_seconds))
    except (OpenDisplayConnectionError, OpenDisplayTimeoutError) as exc:
        # An ESP32 without a power latch tears down BLE synchronously as it enters deep sleep, so
        # the write-with-response confirmation can fail (e.g. a GATT/disconnect error over a
        # Bluetooth proxy) or never arrive, even though the command was delivered.
        _LOGGER.debug("Deep sleep write did not confirm (expected: the device sleeps first): %s", exc)
        return
    try:
        response = await channel.read(ack_timeout)
    except (OpenDisplayConnectionError, OpenDisplayTimeoutError) as exc:
        _LOGGER.debug("No deep sleep ACK (expected: the device dropped the link or sleeps silently): %s", exc)
        return
    if len(response) >= 2 and unpack_command_code(response) == 0xFF53:
        raise DeepSleepRefusedError(response[2] if len(response) >= 3 else 0x00)
    validate_ack_response(response, CommandCode.DEEP_SLEEP)


async def power_off(channel: SecureChannel, *, ack_timeout: float) -> None:
    """Cut power through the board's D-FF latch: the device ACKs and drops the link, or drops it first.

    Raises:
        ProtocolError: The device has no power latch (0xFF52).
    """
    try:
        await channel.write_last(build_power_off_command())
    except (OpenDisplayConnectionError, OpenDisplayTimeoutError) as exc:
        _LOGGER.debug("Power off write did not confirm (expected: the device powers off first): %s", exc)
        return
    try:
        response = await channel.read(ack_timeout)
    except (OpenDisplayConnectionError, OpenDisplayTimeoutError) as exc:
        _LOGGER.debug("No power off ACK (expected: the device dropped the link): %s", exc)
        return
    if len(response) >= 2 and unpack_command_code(response) == 0xFF52:
        raise ProtocolError("Device reported it has no power latch (command 0x0052)")
    validate_ack_response(response, CommandCode.POWER_OFF)


async def deep_sleep_cycle(channel: SecureChannel, command: bytes, *, ack_timeout: float) -> DeepSleepCycle:
    """The extended form: the device ACKs the cycle in force before it sleeps.

    Raises:
        DeepSleepRefusedError: The device refused; unless ``code`` is 0x00 it is still awake.
        DeepSleepCycleUnconfirmedError: No answer, or the 2-byte ACK of a device that ignored the
            extended form's tail and slept the one-shot.
    """
    try:
        await channel.write_last(command)
        response = await channel.read(ack_timeout)
    except (OpenDisplayConnectionError, OpenDisplayTimeoutError) as exc:
        raise DeepSleepCycleUnconfirmedError(
            "The device gave no answer to the deep-sleep cycle; it may be asleep without it"
        ) from exc
    answer = parse_deep_sleep_answer(response)
    if answer is None:
        raise DeepSleepCycleUnconfirmedError(
            "The device ignored the deep-sleep cycle and slept once; its firmware does not know it"
        )
    return answer
