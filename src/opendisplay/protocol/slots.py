"""Wire framing for image slot commands and guarded multi-pass image storage."""

from struct import Struct

from ..exceptions import (
    InvalidResponseError,
    ProtocolError,
    SlotStoreNotSupportedError,
)
from ..models.slots import (
    FlashInfo,
    FlashSlot,
    FlashSlotAvailability,
    FlashSlotDetail,
    FlashSlotRole,
    FlashSlotState,
    FlashTemperatureSource,
)
from .commands import DRIVE_WRITE_FLAG_COMPRESSED, DRIVE_WRITE_FLAG_STORE_ONLY, CommandCode

FLASH_ERASE_ALL = 0xFF
FLASH_PRELOAD_DISARM = 0xFF
FLASH_LIST_PAGE_SIZE = 32
FLASH_SLOT_COUNT_MAX = 240
FLASH_LIST_HEADER_SIZE = 3
FLASH_INFO_MIN_PROTO_MINOR = 4
FLASH_NAMED_MIN_PROTO_MINOR = 10

_INFO = Struct("<BBII")
_SLOT = Struct("<BBI")
_DETAIL = Struct("<BBBBBBBIIbb")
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


def parse_slot_detail_body(data: bytes, slot: int) -> FlashSlotDetail:
    """Parse the exact indexed detail reply for the requested slot."""
    validate_slot_index(slot)
    state_byte, flags, head, mode, passes, scheme, status, digest, fingerprint, low, high = _DETAIL.unpack(data)
    if flags & 0x3C or flags & 3 == 3:
        raise InvalidResponseError(f"Invalid STORE SLOT_DETAIL role flags: {flags:02x}")
    if low > high or (low == 0x7F) != (high == 0x7F):
        raise InvalidResponseError(f"Invalid STORE SLOT_DETAIL sensor bounds: {low}, {high}")
    role = FlashSlotRole(flags & 3)
    state = _parse_slot_record(slot, state_byte, digest).state
    _validate_detail_role(slot, state, role, head, mode, passes)
    try:
        availability = FlashSlotAvailability(status)
    except ValueError:
        raise InvalidResponseError(f"Unknown STORE SLOT_DETAIL availability: {status:02x}") from None
    return FlashSlotDetail(
        index=slot,
        state=state,
        role=role,
        temperature_source=FlashTemperatureSource(flags >> 6),
        head=head,
        mode=mode,
        passes=passes,
        scheme=scheme,
        availability=availability,
        digest=digest,
        fingerprint=fingerprint,
        sensor_min_c=None if low == 0x7F else low,
        sensor_max_c=None if high == 0x7F else high,
    )


def _validate_detail_role(
    slot: int, state: FlashSlotState | int, role: FlashSlotRole, head: int, mode: int, passes: int
) -> None:
    if role is not FlashSlotRole.UNGROUPED and (mode == 0 or not 2 <= passes <= 8):
        raise InvalidResponseError("Invalid STORE SLOT_DETAIL multi-pass mode or pass count")
    if role is FlashSlotRole.MEMBER:
        if state is not FlashSlotState.MEMBER or not head < slot < head + passes <= FLASH_SLOT_COUNT_MAX:
            raise InvalidResponseError("Inconsistent STORE SLOT_DETAIL member")
    elif head != slot or state is FlashSlotState.MEMBER:
        raise InvalidResponseError("Inconsistent STORE SLOT_DETAIL head index")
    elif role is FlashSlotRole.HEAD and state not in (FlashSlotState.VALID, FlashSlotState.BAD):
        raise InvalidResponseError("Inconsistent STORE SLOT_DETAIL head state")


def build_named_store_start_body(
    slot: int, mode: int, passes: int, digest: int, *, uncompressed_size: int | None = None
) -> bytes:
    """Build the nested STORE_ONLY body for STORE WRITE_START."""
    validate_slot_index(slot)
    _validate_named_mode(mode)
    if not 2 <= passes <= 8:
        raise ValueError("Multi-pass image storage requires between two and eight passes")
    if not 0 <= digest <= 0xFFFFFFFF:
        raise ValueError("Multi-pass image digest must fit in four unsigned bytes")
    if uncompressed_size is not None and not 0 < uncompressed_size <= 0xFFFFFFFF:
        raise ValueError("Multi-pass image size must fit in four unsigned bytes and be positive")
    flags = DRIVE_WRITE_FLAG_STORE_ONLY
    size_field = b""
    if uncompressed_size is not None:
        flags |= DRIVE_WRITE_FLAG_COMPRESSED
        size_field = uncompressed_size.to_bytes(4, "little")
    header = bytes([mode, 0, flags, slot, passes])
    return header + size_field + digest.to_bytes(4, "little")


def validate_named_store_data_response(data: bytes) -> None:
    """Require a two-byte DATA ACK, rejecting early END or completion."""
    _validate_flash_extension_response(data, b"\x00\x71", 2)


def validate_named_store_end_response(data: bytes) -> None:
    """Require a two-byte END ACK before the separate store completion."""
    _validate_flash_extension_response(data, b"\x00\x72", 2)


def _validate_flash_extension_response(data: bytes, prefix: bytes, size: int) -> None:
    if data == bytes([0xFF, prefix[1]]):
        raise ProtocolError(f"Device refused command 0x{prefix[1]:02x}")
    if len(data) != size or not data.startswith(prefix):
        raise InvalidResponseError(f"Invalid response to 0x{prefix[1]:02x}: {data.hex(' ')}")


def _validate_named_mode(mode: int) -> None:
    if not 1 <= mode <= 0xFF:
        raise ValueError("Multi-pass image storage requires a nonzero one-byte mode index")
