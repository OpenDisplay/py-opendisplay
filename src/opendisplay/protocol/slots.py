"""Wire framing for image slot commands and guarded multi-pass image storage."""

from struct import Struct

from ..exceptions import (
    FlashNamedPreloadError,
    FlashNamedPreloadReason,
    InvalidResponseError,
    NamedStoreCommitError,
    NamedStoreStartError,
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
    FlashStoreDiagnostic,
    FlashStoreStatus,
    FlashTemperatureSource,
)
from .commands import DRIVE_WRITE_FLAG_COMPRESSED, DRIVE_WRITE_FLAG_STORE_ONLY, CommandCode

FLASH_ERASE_ALL = 0xFF
FLASH_PRELOAD_DISARM = 0xFF
FLASH_LIST_PAGE_SIZE = 32
FLASH_SLOT_COUNT_MAX = 240
FLASH_LIST_HEADER_SIZE = 3
FLASH_INFO_MIN_PROTO_MINOR = 4
FLASH_NAMED_MIN_PROTO_MINOR = 13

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


def build_flash_named_preload_command(slot: int, mode: int, *, restart: bool = False) -> bytes:
    """Build a guarded FLASH_PRELOAD, optionally for an unfinished SD reservation."""
    validate_slot_index(slot)
    _validate_named_mode(mode)
    request = bytes([0, CommandCode.FLASH_PRELOAD, slot, mode])
    return request + b"\x01" if restart else request


def validate_flash_named_preload_response(
    data: bytes, slot: int, mode: int, passes: int, *, restart: bool = False
) -> None:
    """Require the exact ACK or an admitted refusal for the requested slot and mode."""
    ack = bytes([0, CommandCode.FLASH_PRELOAD, slot, mode, passes])
    if data == (ack + b"\x01" if restart else ack):
        return
    nack = bytes([0xFF, CommandCode.FLASH_PRELOAD])
    if data == nack:
        raise ProtocolError("Device refused FLASH_PRELOAD for multi-pass image storage")
    if len(data) == 5 and data[:4] == nack + bytes([slot, mode]):
        try:
            reason = FlashNamedPreloadReason(data[4])
        except ValueError:
            raise InvalidResponseError(
                f"Unrecognized FLASH_PRELOAD reason for multi-pass image storage: {data[4]:02x}"
            ) from None
        raise FlashNamedPreloadError(slot, mode, reason)
    raise InvalidResponseError(f"Invalid FLASH_PRELOAD response for multi-pass image storage: {data.hex(' ')}")


def build_flash_slot_detail_command(slot: int | None = None) -> bytes:
    """Build an indexed FLASH_SLOT_DETAIL request or a backend diagnostic query."""
    if slot is not None:
        validate_slot_index(slot)
    return bytes([0, CommandCode.FLASH_SLOT_DETAIL, 0xFF if slot is None else slot])


def parse_flash_slot_detail(data: bytes, slot: int) -> FlashSlotDetail:
    """Parse the exact indexed detail reply for the requested slot."""
    validate_slot_index(slot)
    _validate_flash_extension_response(data, build_flash_slot_detail_command(slot), 3 + _DETAIL.size)
    state_byte, flags, head, mode, passes, scheme, status, digest, fingerprint, low, high = _DETAIL.unpack_from(data, 3)
    if flags & 0x3C or flags & 3 == 3:
        raise InvalidResponseError(f"Invalid FLASH_SLOT_DETAIL role flags: {flags:02x}")
    if low > high or (low == 0x7F) != (high == 0x7F):
        raise InvalidResponseError(f"Invalid FLASH_SLOT_DETAIL sensor bounds: {low}, {high}")
    role = FlashSlotRole(flags & 3)
    state = _parse_slot_record(slot, state_byte, digest).state
    _validate_detail_role(slot, state, role, head, mode, passes)
    try:
        availability = FlashSlotAvailability(status)
    except ValueError:
        raise InvalidResponseError(f"Unknown FLASH_SLOT_DETAIL availability: {status:02x}") from None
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
        raise InvalidResponseError("Invalid FLASH_SLOT_DETAIL multi-pass mode or pass count")
    if role is FlashSlotRole.MEMBER:
        if state is not FlashSlotState.MEMBER or not head < slot < head + passes <= FLASH_SLOT_COUNT_MAX:
            raise InvalidResponseError("Inconsistent FLASH_SLOT_DETAIL member")
    elif head != slot or state is FlashSlotState.MEMBER:
        raise InvalidResponseError("Inconsistent FLASH_SLOT_DETAIL head index")
    elif role is FlashSlotRole.HEAD and state not in (FlashSlotState.VALID, FlashSlotState.BAD):
        raise InvalidResponseError("Inconsistent FLASH_SLOT_DETAIL head state")


def parse_flash_store_diagnostic(data: bytes) -> FlashStoreDiagnostic:
    """Parse the exact diagnostic, rejecting unknown reasons and reserved arguments."""
    _validate_flash_extension_response(data, build_flash_slot_detail_command(), 5)
    try:
        status = FlashStoreStatus(data[3])
    except ValueError:
        raise InvalidResponseError(f"Unknown FLASH_SLOT_DETAIL diagnostic: {data[3]:02x}") from None
    arg = data[4]
    match status:
        case FlashStoreStatus.MAP_ONLY_CHANGE:
            valid = True
        case FlashStoreStatus.RECOVERY_BLOCKED:
            valid = 1 <= arg <= 5
        case FlashStoreStatus.UNKNOWN_VERSION:
            valid = arg == 0 or 3 <= arg <= 0xFE
        case _:
            valid = arg == 0
    if not valid:
        raise InvalidResponseError(f"Invalid FLASH_SLOT_DETAIL diagnostic argument: {data.hex(' ')}")
    return FlashStoreDiagnostic(status, arg)


def build_flash_reinitialize_prepare_command(diagnostic: FlashStoreDiagnostic) -> bytes:
    """Build prepare from a fresh diagnostic on the affected raw store.

    The caller must already hold a claimed device's sealed SEC2 BLE session.
    A prepare token is bound to that session and store evidence for 30 seconds.
    """
    status, arg = diagnostic.status, diagnostic.arg
    if not (
        (status is FlashStoreStatus.MAP_ONLY_CHANGE and 0 <= arg <= 0xFF)
        or (status is FlashStoreStatus.RECOVERY_BLOCKED and arg == 5)
        or (status is FlashStoreStatus.UNKNOWN_VERSION and (arg == 0 or 3 <= arg <= 0xFE))
    ):
        raise ValueError("Store diagnostic does not permit reinitialization")
    return bytes([0, CommandCode.FLASH_REINITIALIZE, 0, status, arg])


def parse_flash_reinitialize_prepare_response(data: bytes) -> bytes:
    """Return the opaque eight-byte token from the admitted prepare reply."""
    _validate_flash_extension_response(data, bytes([0, CommandCode.FLASH_REINITIALIZE, 0]), 11)
    return data[3:]


def build_flash_reinitialize_confirm_command(token: bytes) -> bytes:
    """Build confirmation after the owner authorizes loss of every image in this store.

    Send once on the session that prepared the token. A failed or lost reply
    can include data loss. Rediscover and obtain fresh consent before another attempt.
    """
    if len(token) != 8:
        raise ValueError("FLASH_REINITIALIZE requires an eight-byte token")
    return bytes([0, CommandCode.FLASH_REINITIALIZE, 1]) + token


def validate_flash_reinitialize_confirm_response(data: bytes) -> None:
    """Require the exact confirmation ACK."""
    _validate_flash_extension_response(data, bytes([0, CommandCode.FLASH_REINITIALIZE, 1]), 3)


def build_named_store_start_command(
    slot: int, mode: int, passes: int, digest: int, *, uncompressed_size: int | None = None
) -> bytes:
    """Build an exact STORE_ONLY 0x0085 START without inline pixel bytes."""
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
    header = bytes([0, CommandCode.DRIVE_WRITE_START, mode, 0, flags, slot, passes])
    return header + size_field + digest.to_bytes(4, "little")


def validate_named_store_start_response(data: bytes, mode: int, passes: int) -> None:
    """Require the exact STORE_ONLY ACK, with no sampled temperature."""
    if len(data) == 4 and data[:2] == b"\xff\x85" and data[3] == mode and data[2] in (1, 2, 3, 4, 5, 7, 8, 0x0B):
        raise NamedStoreStartError(data[2], mode)
    _validate_flash_extension_response(data, bytes([0, CommandCode.DRIVE_WRITE_START, mode, passes, 0x7F]), 5)


def validate_named_store_data_response(data: bytes) -> None:
    """Require a two-byte DATA ACK, rejecting early END or completion."""
    _validate_flash_extension_response(data, b"\x00\x71", 2)


def validate_named_store_end_response(data: bytes) -> None:
    """Require a two-byte END ACK before the separate store completion."""
    _validate_flash_extension_response(data, b"\x00\x72", 2)


def validate_named_store_completion(data: bytes) -> None:
    """Require a two-byte success frame after END acceptance."""
    if data in (b"\x00\x74", b"\xff\x72"):
        raise NamedStoreCommitError("Device accepted END and then reported a multi-pass image storage failure")
    _validate_flash_extension_response(data, b"\x00\x73", 2)


def _validate_flash_extension_response(data: bytes, prefix: bytes, size: int) -> None:
    if data == bytes([0xFF, prefix[1]]):
        raise ProtocolError(f"Device refused command 0x{prefix[1]:02x}")
    if len(data) != size or not data.startswith(prefix):
        raise InvalidResponseError(f"Invalid response to 0x{prefix[1]:02x}: {data.hex(' ')}")


def _validate_named_mode(mode: int) -> None:
    if not 1 <= mode <= 0xFF:
        raise ValueError("Multi-pass image storage requires a nonzero one-byte mode index")
