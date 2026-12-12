"""Byte-level image store tests, including the Firmware_Unified host vectors."""

import pytest

from opendisplay import FlashInfo, FlashSlot, FlashSlotState, SlotStoreNotSupportedError, SlotStoreStartError
from opendisplay.exceptions import InvalidResponseError, ProtocolError
from opendisplay.partial import parse_nack
from opendisplay.protocol import (
    CommandCode,
    build_flash_display_command,
    build_flash_erase_command,
    build_flash_info_command,
    build_flash_list_command,
    build_flash_preload_command,
    parse_flash_info,
    parse_flash_list,
    parse_pipe_start_response,
    validate_flash_slot_response,
)
from opendisplay.protocol.responses import raise_for_upload_start_refusal

# Firmware_Unified tests/host/flash_cmd_test.c: mounted Nordic INFO, unmounted INFO,
# full LIST of freshly erased slots, and the failed-open START replies.
RAW_INFO = bytes.fromhex("00 47 01 20 00 10 00 00 00 10 02 00")
UNMOUNTED_INFO = bytes.fromhex("00 47 00 00 00 00 00 00 00 00 00 00")
FULL_PAGE = bytes.fromhex("00 48 20") + b"".join(bytes([i]) + bytes.fromhex("ff 00 00 00 00") for i in range(32))
DIRECT_STORE_REFUSAL = bytes.fromhex("ff 70 0a 00")
PIPE_STORE_REFUSAL = bytes.fromhex("ff 80 0a 00")
# Firmware_Unified tests/host/esp32_imgstore_test.cpp: configured SD store without a card.
UNMOUNTED_SD_INFO = UNMOUNTED_INFO + b"\x01"


def test_requests() -> None:
    assert build_flash_info_command() == bytes.fromhex("00 47")
    assert build_flash_list_command() == bytes.fromhex("00 48")
    assert build_flash_list_command(0) == bytes.fromhex("00 48 00")
    assert build_flash_list_command(32) == bytes.fromhex("00 48 20")
    assert build_flash_list_command(255) == bytes.fromhex("00 48 ff")
    assert build_flash_erase_command(3) == bytes.fromhex("00 49 03")
    assert build_flash_erase_command() == bytes.fromhex("00 49 ff")
    assert build_flash_preload_command(3) == bytes.fromhex("00 4a 03")
    assert build_flash_preload_command(None) == bytes.fromhex("00 4a ff")
    assert build_flash_display_command(5) == bytes.fromhex("00 4b 05")


@pytest.mark.parametrize("build", [build_flash_erase_command, build_flash_preload_command, build_flash_display_command])
def test_reserved_indices_are_not_slots(build) -> None:
    assert build(239)[-1] == 0xEF
    with pytest.raises(ValueError, match="Slot index"):
        build(240)
    with pytest.raises(ValueError, match="Slot index"):
        build(255)


@pytest.mark.parametrize(
    ("response", "expected"),
    [
        (RAW_INFO, FlashInfo(True, 32, 4096, 135168, None)),
        (UNMOUNTED_INFO, FlashInfo(False, 0, 0, 0, None)),
        (UNMOUNTED_SD_INFO, FlashInfo(False, 0, 0, 0, 1)),
        (bytes.fromhex("00 47 01 f0 00 c0 00 00 ff ff ff ff 01"), FlashInfo(True, 240, 49152, 2**32 - 1, 1)),
        (RAW_INFO + bytes.fromhex("fc 01 02"), FlashInfo(True, 32, 4096, 135168, 0xFC)),
    ],
)
def test_info_responses(response: bytes, expected: FlashInfo) -> None:
    assert parse_flash_info(response) == expected


@pytest.mark.parametrize("response", [RAW_INFO[:-1], b"\x00\x47\xfe", b"\xff\x47\xfd"])
def test_info_rejects_short_or_nonadmitted_responses(response: bytes) -> None:
    with pytest.raises(InvalidResponseError):
        parse_flash_info(response)


def test_bare_info_refusal_means_unsupported() -> None:
    with pytest.raises(SlotStoreNotSupportedError):
        parse_flash_info(bytes.fromhex("ff 47"))


def test_full_list_page() -> None:
    assert len(FULL_PAGE) == 195
    assert parse_flash_list(FULL_PAGE) == [FlashSlot(i, FlashSlotState.FREE, None) for i in range(32)]


def test_short_last_list_page_preserves_unknown_state_and_only_valid_digest() -> None:
    # The VALID CRC and WRITING wire digest are the flash_cmd_test.c LIST digest vectors.
    frame = bytes.fromhex("00 48 04 20 fc 38 ef a3 37 21 fe ff ff ff ff 22 00 00 00 00 00 23 fd 01 02 03 04")
    records = parse_flash_list(frame)
    assert records == [
        FlashSlot(32, FlashSlotState.VALID, 0x37A3EF38),
        FlashSlot(33, FlashSlotState.WRITING, None),
        FlashSlot(34, FlashSlotState.BAD, None),
        FlashSlot(35, 0xFD, None),
    ]
    assert type(records[-1].state) is int


def test_empty_list_page_and_refusal() -> None:
    assert parse_flash_list(bytes.fromhex("00 48 00")) == []
    with pytest.raises(ProtocolError, match="refused FLASH_LIST"):
        parse_flash_list(bytes.fromhex("ff 48"))


@pytest.mark.parametrize("frame", [FULL_PAGE[:-1], FULL_PAGE + b"\x00", b"\x00\x48\x21" + bytes(33 * 6)])
def test_list_checks_exact_length_and_maximum_count(frame: bytes) -> None:
    with pytest.raises(InvalidResponseError, match="FLASH_LIST length"):
        parse_flash_list(frame)


# ACKs and bare NACKs from flash_cmd_test.c. Indexed NACKs from the protocol family banner.
@pytest.mark.parametrize(
    ("command", "slot", "ack", "nacks"),
    [
        (CommandCode.FLASH_ERASE, 3, "00 49 03", ("ff 49", "ff 49 03")),
        (CommandCode.FLASH_ERASE, 255, "00 49 ff", ("ff 49", "ff 49 ff")),
        (CommandCode.FLASH_PRELOAD, 3, "00 4a 03", ("ff 4a",)),
        (CommandCode.FLASH_PRELOAD, None, "00 4a", ("ff 4a",)),
        (CommandCode.FLASH_DISPLAY, 5, "00 4b 05", ("ff 4b", "ff 4b 05", "ff 4b 00")),
    ],
)
def test_slot_ack_and_refusal_shapes(command: CommandCode, slot: int | None, ack: str, nacks: tuple[str, ...]) -> None:
    validate_flash_slot_response(bytes.fromhex(ack), command, slot)
    for nack in nacks:
        with pytest.raises(ProtocolError, match="refused"):
            validate_flash_slot_response(bytes.fromhex(nack), command, slot)
    with pytest.raises(InvalidResponseError):
        validate_flash_slot_response(bytes.fromhex(ack) + b"\x00", command, slot)


@pytest.mark.parametrize(("frame", "opcode"), [(DIRECT_STORE_REFUSAL, 0x70), (PIPE_STORE_REFUSAL, 0x80)])
def test_armed_start_refusals(frame: bytes, opcode: int) -> None:
    assert parse_nack(frame) == (opcode, 0x0A)
    with pytest.raises(SlotStoreStartError, match="Armed START"):
        raise_for_upload_start_refusal(opcode, frame[2], stored=True)
    if opcode == 0x80:
        assert parse_pipe_start_response(frame) == (False, 0x0A)
