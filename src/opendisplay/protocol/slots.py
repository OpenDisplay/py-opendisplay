"""Wire framing for the FLASH_INFO through FLASH_DISPLAY commands."""

from struct import Struct

from ..exceptions import InvalidResponseError, ProtocolError, SlotStoreNotSupportedError
from ..models.slots import FlashInfo, FlashSlot, FlashSlotState
from .commands import CommandCode

FLASH_ERASE_ALL = 0xFF
FLASH_PRELOAD_DISARM = 0xFF
FLASH_LIST_PAGE_SIZE = 32
FLASH_SLOT_COUNT_MAX = 240
FLASH_LIST_HEADER_SIZE = 3
FLASH_INFO_MIN_PROTO_MINOR = 4

_INFO = Struct("<BBII")
_SLOT = Struct("<BBI")
FLASH_SLOT_RECORD_SIZE = _SLOT.size


def build_flash_info_command() -> bytes:
    """Build a FLASH_INFO request."""
    return CommandCode.FLASH_INFO.to_bytes(2, "big")


def build_flash_list_command(start: int | None = None) -> bytes:
    """Build a FLASH_LIST request with an optional unsigned byte cursor."""
    opcode = CommandCode.FLASH_LIST.to_bytes(2, "big")
    return opcode if start is None else opcode + bytes([start])


def validate_slot_index(slot: int) -> None:
    """Validate the global slot index range before building an indexed command."""
    if not 0 <= slot < FLASH_SLOT_COUNT_MAX:
        raise ValueError(f"Slot index must be between 0 and {FLASH_SLOT_COUNT_MAX - 1}, got {slot}")


def build_flash_erase_command(slot: int | None = None) -> bytes:
    """Build a FLASH_ERASE request. None selects all slots."""
    if slot is not None:
        validate_slot_index(slot)
    return bytes([0, CommandCode.FLASH_ERASE, FLASH_ERASE_ALL if slot is None else slot])


def build_flash_preload_command(slot: int | None) -> bytes:
    """Build a FLASH_PRELOAD request. None disarms the pending preload."""
    if slot is not None:
        validate_slot_index(slot)
    return bytes([0, CommandCode.FLASH_PRELOAD, FLASH_PRELOAD_DISARM if slot is None else slot])


def build_flash_display_command(slot: int) -> bytes:
    """Build a FLASH_DISPLAY request."""
    validate_slot_index(slot)
    return bytes([0, CommandCode.FLASH_DISPLAY, slot])


def parse_flash_info(data: bytes) -> FlashInfo:
    """Parse an admitted INFO response, including optional backend and future extensions."""
    if data == b"\xff\x47":
        raise SlotStoreNotSupportedError("Image slot store is not supported (FLASH_INFO refused)")
    if data[:2] != b"\x00\x47" or len(data) < 2 + _INFO.size:
        raise InvalidResponseError(f"Invalid FLASH_INFO response: {data.hex(' ')}")
    mounted, count, stride, capacity = _INFO.unpack_from(data, 2)
    if mounted not in (0, 1) or (mounted and count > FLASH_SLOT_COUNT_MAX):
        raise InvalidResponseError(f"Invalid FLASH_INFO geometry: {data.hex(' ')}")
    backend_offset = 2 + _INFO.size
    backend = data[backend_offset] if len(data) > backend_offset else None
    return FlashInfo(bool(mounted), count, stride, capacity, backend)


def _parse_slot_record(index: int, state: int, digest: int) -> FlashSlot:
    try:
        slot_state = FlashSlotState(state)
    except ValueError:
        return FlashSlot(index, state, None)
    return FlashSlot(index, slot_state, digest if slot_state is FlashSlotState.VALID else None)


def parse_flash_list(data: bytes) -> list[FlashSlot]:
    """Parse an admitted LIST page. Its count describes the records actually read."""
    if data == b"\xff\x48":
        raise ProtocolError("Device refused FLASH_LIST")
    if len(data) < FLASH_LIST_HEADER_SIZE or data[:2] != b"\x00\x48":
        raise InvalidResponseError(f"Invalid FLASH_LIST response: {data[:3].hex(' ')}")
    count = data[2]
    if count > FLASH_LIST_PAGE_SIZE or len(data) != FLASH_LIST_HEADER_SIZE + count * _SLOT.size:
        raise InvalidResponseError(f"Invalid FLASH_LIST length: {len(data)} bytes for {count} records")
    return [_parse_slot_record(*record) for record in _SLOT.iter_unpack(data[FLASH_LIST_HEADER_SIZE:])]


def validate_flash_slot_response(data: bytes, command: CommandCode, slot: int | None) -> None:
    """Validate an admitted ERASE, PRELOAD or DISPLAY ACK or raise on refusal.

    The expected index is 0xFF for erase-all and None for the two-byte disarm ACK.
    """
    ack = command.to_bytes(2, "big") + (b"" if slot is None else bytes([slot]))
    if data == ack:
        return
    nack = bytes([0xFF, command])
    legacy_nack = command in (CommandCode.FLASH_ERASE, CommandCode.FLASH_DISPLAY) and len(data) == 3
    if data == nack or (legacy_nack and data.startswith(nack)):
        raise ProtocolError(f"Device refused {command.name}")
    raise InvalidResponseError(f"Invalid {command.name} response: {data.hex(' ')}")
