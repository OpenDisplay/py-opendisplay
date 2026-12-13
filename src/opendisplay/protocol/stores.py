"""Wire framing for qualified image stores (OpenDisplay protocol sections 13 and 14)."""

from enum import IntEnum
from struct import Struct

from ..exceptions import (
    AuthenticationRequiredError,
    ClaimModeError,
    FrameTooLongError,
    IntegrityCheckError,
    InvalidResponseError,
    StoreNotSupportedError,
    StoreRefusedError,
)
from ..models.slots import FlashSlot, FlashSlotDetail, FlashSlotState
from ..models.stores import (
    STORE_BINDING_SIZE,
    ZERO_STORE_BINDING,
    SlideshowCursor,
    SlideshowGlass,
    SlideshowMode,
    SlideshowPreference,
    SlideshowStatus,
    StoreBackend,
    StoreCapability,
    StoreCommand,
    StoreFlag,
    StoreGuard,
    StoreInfo,
    StoreListPage,
    StoreLocation,
    StoreRef,
    StoreResetFlag,
    StoreResetOutcome,
    StoreResetRecord,
    StoreResetReportPage,
    StoreState,
)
from ..sec2.errors import Sec2RecordError
from ..sec2.wire import Refusal
from .commands import (
    DEFAULT_MAX_FRAME,
    DRIVE_WRITE_FLAG_COMPRESSED,
    DRIVE_WRITE_FLAG_STORE_ONLY,
    PIPE_FLAG_COMPRESSED,
    PIPE_FRAME_OVERHEAD,
    PIPE_VERSION,
    CommandCode,
)
from .slots import (
    FLASH_SLOT_COUNT_MAX,
    build_named_store_start_command,
    parse_flash_list,
    parse_flash_slot_detail,
    validate_named_store_start_response,
    validate_slot_index,
)

STORE_MIN_PROTO_MINOR = 14
STORE_PAGE_MAX = 32
STORE_LIST_END = 0xFF
STORE_REPORT_END = 0xFFFF
STORE_CONFIRM_WINDOW_S = 30

_ACK = CommandCode.STORE.to_bytes(2, "big")
_NACK = bytes([0xFF, CommandCode.STORE])
_REF_SIZE = 1 + STORE_BINDING_SIZE
_LIST_PAGE = Struct("<HBB")
_INFO = Struct("<BBBHBIIII8s")
_SLOT_DETAIL_SIZE = 18
_WRITE_GUARD = Struct("<BBII")
_PIPE_START = Struct("<BBBBHI")
_PIPE_ACK = Struct("<BBBHB")
_DK = Struct("<II")
_SLIDESHOW_CURSOR = 0x01
_SLIDESHOW_GLASS = 0x02
_SLIDESHOW_SLOT_SIZE = _REF_SIZE + 1
_REPORT_REQUEST = Struct("<HB")
_REPORT_PAGE = Struct("<QBHB")
_REPORT_ENTRY = Struct("<BBB")
_REPORT_CONTROL = Struct("<QH")

_MEDIA_WRITES = (
    StoreFlag.WRITE_DIRECT | StoreFlag.WRITE_PIPE | StoreFlag.WRITE_NAMED | StoreFlag.ERASE | StoreFlag.ERASE_ALL
)
_UNAVAILABLE_STATES = (StoreState.ABSENT, StoreState.UNKNOWN, StoreState.QUARANTINED)
_UNUSABLE_LAYOUTS = (StoreState.BLANK, StoreState.FOREIGN, StoreState.INCOMPATIBLE)
_RECORD_REFUSALS = (Refusal.ENGINE_FAULT, Refusal.RECORD, Refusal.REPLAY, Refusal.INTEGRITY)


def _request(command: StoreCommand, body: bytes) -> bytes:
    return _ACK + bytes([command]) + body


def _invalid(command: StoreCommand, reason: str) -> InvalidResponseError:
    return InvalidResponseError(f"Invalid STORE {command.name} response ({reason})")


def _check_gate_reply(data: bytes, command: StoreCommand) -> None:
    if data == _ACK + b"\xfe":
        raise AuthenticationRequiredError("A session is required for STORE")
    if data == _ACK + b"\xff":
        raise IntegrityCheckError("The device rejected STORE during decryption")
    if len(data) == 3 and data[:2] == _NACK:
        code = data[2]
        if code == Refusal.CLAIM_MODE:
            raise ClaimModeError(CommandCode.STORE)
        if code == Refusal.OVERSIZE:
            raise FrameTooLongError(CommandCode.STORE)
        if code in _RECORD_REFUSALS:
            raise Sec2RecordError(f"The device rejected the STORE record (0x{code:02x})")
    if data == _NACK and command is StoreCommand.LIST:
        raise StoreNotSupportedError("The device refused CMD_STORE")


def _response(data: bytes, command: StoreCommand) -> bytes:
    _check_gate_reply(data, command)
    if len(data) == 4 and data[:2] == _NACK and data[3] == command:
        raise StoreRefusedError(command, data[2])
    if not data.startswith(_request(command, b"")):
        raise _invalid(command, "wrong status, opcode or subcommand")
    return data[3:]


def _exact_response(data: bytes, command: StoreCommand, echo: bytes, extra: int = 0) -> bytes:
    body = _response(data, command)
    if len(body) != len(echo) + extra or not body.startswith(echo):
        raise _invalid(command, "wrong echo or length")
    return body[len(echo) :]


def _ref_bytes(ref: StoreRef) -> bytes:
    return bytes([ref.id]) + ref.binding


def _store_id(store_id: int) -> bytes:
    if not 0 <= store_id < STORE_LIST_END:
        raise ValueError("Store ID must be between 0 and 254")
    return bytes([store_id])


def _slot_byte(slot: int) -> bytes:
    validate_slot_index(slot)
    return bytes([slot])


def _page_limit(limit: int) -> None:
    if not 1 <= limit <= STORE_PAGE_MAX:
        raise ValueError(f"Store page limit must be between 1 and {STORE_PAGE_MAX}")


def _nonzero_token(token: bytes) -> bool:
    return isinstance(token, bytes) and len(token) == 8 and any(token)


def _known_value[T: IntEnum](enum: type[T], value: int) -> T | int:
    try:
        return enum(value)
    except ValueError:
        return value


def build_store_list_command(start: int, limit: int) -> bytes:
    """Build an inventory page request. A start of 0xFF requests the terminal page."""
    _page_limit(limit)
    return _request(StoreCommand.LIST, bytes([start, limit]))


def parse_store_list(data: bytes, start: int, limit: int) -> StoreListPage:
    """Parse inventory capabilities, ordered IDs and the continuation cursor."""
    command = StoreCommand.LIST
    body = _response(data, command)
    if len(body) < _LIST_PAGE.size:
        raise _invalid(command, "short page")
    capability_bits, next_start, count = _LIST_PAGE.unpack_from(body)
    ids = tuple(body[_LIST_PAGE.size :])
    capabilities = StoreCapability(capability_bits)
    if len(ids) != count or count > limit or count > STORE_PAGE_MAX:
        raise _invalid(command, "wrong page count")
    if any(not start <= store_id < STORE_LIST_END for store_id in ids) or ids != tuple(sorted(set(ids))):
        raise _invalid(command, "bad inventory order or ID")
    if next_start != STORE_LIST_END and (not ids or next_start != ids[-1] + 1):
        raise _invalid(command, "wrong inventory cursor")
    if capabilities & (StoreCapability.RESET_RETRY | StoreCapability.RETIRE) and not (
        capabilities & StoreCapability.RESET_REPORT
    ):
        raise _invalid(command, "recovery controls require reporting")
    return StoreListPage(capabilities, next_start, ids)


def build_store_slideshow_info_command() -> bytes:
    """Read the saved source order and known draw status."""
    return _request(StoreCommand.SLIDESHOW_INFO, b"")


def _slideshow_preference_bytes(preference: SlideshowPreference) -> bytes:
    return bytes([preference.mode, len(preference.ids), *preference.ids])


def build_store_slideshow_config_command(preference: SlideshowPreference) -> bytes:
    """Request atomic publication of an owner preference."""
    return _request(StoreCommand.SLIDESHOW_CONFIG, _slideshow_preference_bytes(preference))


def parse_store_slideshow_config(data: bytes, preference: SlideshowPreference) -> SlideshowPreference:
    """Check the exact echo confirming publication of the source preference."""
    _exact_response(data, StoreCommand.SLIDESHOW_CONFIG, _slideshow_preference_bytes(preference))
    return preference


def _parse_slideshow_slot(body: bytes) -> SlideshowCursor:
    ref = StoreRef(body[0], body[1:_REF_SIZE])
    slot = body[_REF_SIZE]
    validate_slot_index(slot)
    return SlideshowCursor(ref, slot)


def parse_store_slideshow_info(data: bytes) -> SlideshowStatus:
    """Parse one coherent status snapshot, including independent optional identities."""
    command = StoreCommand.SLIDESHOW_INFO
    body = _response(data, command)
    if len(body) < 3 or len(body) < 3 + body[1]:
        raise _invalid(command, "short preference or missing flags")
    end = 2 + body[1]
    flags, identities = body[end], body[end + 1 :]
    if flags & ~(_SLIDESHOW_CURSOR | _SLIDESHOW_GLASS):
        raise _invalid(command, "unknown status flags")
    cursor_size = _SLIDESHOW_SLOT_SIZE if flags & _SLIDESHOW_CURSOR else 0
    glass_size = _SLIDESHOW_SLOT_SIZE + _DK.size if flags & _SLIDESHOW_GLASS else 0
    if len(identities) != cursor_size + glass_size:
        raise _invalid(command, "wrong status length")
    try:
        preference = SlideshowPreference(SlideshowMode(body[0]), tuple(body[2:end]))
        cursor = _parse_slideshow_slot(identities) if cursor_size else None
        glass = None
        if glass_size:
            slot = _parse_slideshow_slot(identities[cursor_size:])
            digest, fingerprint = _DK.unpack_from(identities, cursor_size + _SLIDESHOW_SLOT_SIZE)
            glass = SlideshowGlass(slot.ref, slot.slot, digest, fingerprint)
    except ValueError as err:
        raise _invalid(command, str(err)) from err
    return SlideshowStatus(preference, cursor, glass)


def build_store_info_command(store_id: int) -> bytes:
    """Build an INFO request for one configured endpoint."""
    return _request(StoreCommand.INFO, _store_id(store_id))


def parse_store_info(data: bytes, store_id: int) -> StoreInfo:
    """Parse one store's geometry and validate its advertised operations."""
    body = _exact_response(data, StoreCommand.INFO, _store_id(store_id), _INFO.size)
    backend, location, state, flags, slots, frame, stride, region, erase, binding = _INFO.unpack(body)
    info = StoreInfo(
        store_id,
        _known_value(StoreBackend, backend),
        _known_value(StoreLocation, location),
        _known_value(StoreState, state),
        StoreFlag(flags),
        slots,
        frame,
        stride,
        region,
        erase,
        binding,
    )
    _validate_info(info)
    return info


def _validate_info(info: StoreInfo) -> None:
    state = info.state
    flags = info.flags
    adopted = bool(flags & StoreFlag.ADOPTED)
    if info.slot_count > FLASH_SLOT_COUNT_MAX:
        raise _invalid(StoreCommand.INFO, "slot count above 240")
    if (info.binding == ZERO_STORE_BINDING or state in _UNAVAILABLE_STATES) and int(flags) & ~int(StoreFlag.LEGACY):
        raise _invalid(StoreCommand.INFO, "unavailable store advertised qualified operations")
    # A previous adoption does not prove adoption of the current incompatible layout.
    if state in _UNUSABLE_LAYOUTS and int(flags) & ~int(StoreFlag.LEGACY | StoreFlag.INITIALIZE):
        raise _invalid(StoreCommand.INFO, "unusable layout advertised image operations")
    if state is StoreState.AVAILABLE and not adopted:
        raise _invalid(StoreCommand.INFO, "available store requires adoption")
    if state is StoreState.READ_ONLY and flags & _MEDIA_WRITES:
        raise _invalid(StoreCommand.INFO, "read-only store advertised writes")
    if not adopted and flags & (_MEDIA_WRITES | StoreFlag.DISPLAY):
        raise _invalid(StoreCommand.INFO, "unadopted store advertised qualified image operations")
    raw_geometry = (info.stride_bytes, info.region_bytes, info.erase_bytes)
    if info.backend is StoreBackend.SD and (any(raw_geometry) or flags & StoreFlag.INITIALIZE):
        raise _invalid(StoreCommand.INFO, "SD store advertised raw geometry or initialization")
    if flags & StoreFlag.INITIALIZE and (
        not info.region_bytes or not info.erase_bytes or info.region_bytes % info.erase_bytes
    ):
        raise _invalid(StoreCommand.INFO, "initialization requires a whole number of raw erase units")
    if state is StoreState.ABSENT and (
        info.binding != ZERO_STORE_BINDING or any((info.slot_count, info.frame_bytes, *raw_geometry))
    ):
        raise _invalid(StoreCommand.INFO, "absent store advertised binding or geometry")


def build_store_slot_list_command(ref: StoreRef, start: int, limit: int) -> bytes:
    """Build a qualified SLOT_LIST request."""
    _page_limit(limit)
    return _request(StoreCommand.SLOT_LIST, _ref_bytes(ref) + bytes([start, limit]))


def parse_store_slot_list(data: bytes, ref: StoreRef, start: int, limit: int, slot_count: int) -> list[FlashSlot]:
    """Parse consecutive slot records within the count from INFO."""
    command = StoreCommand.SLOT_LIST
    body = _response(data, command)
    echo = _ref_bytes(ref) + bytes([start])
    if len(body) <= len(echo) or not body.startswith(echo):
        raise _invalid(command, "wrong reference, start or length")
    page = body[len(echo) :]
    count = page[0]
    if count > min(limit, max(0, slot_count - start)) or (count == 0 and start < slot_count):
        raise _invalid(command, "invalid count for the requested range")
    slots = parse_flash_list(b"\x00\x48" + page)
    if any(slot.index != start + offset for offset, slot in enumerate(slots)):
        raise _invalid(command, "nonconsecutive slot indexes")
    return slots


def build_store_slot_detail_command(ref: StoreRef, slot: int) -> bytes:
    """Build an indexed qualified SLOT_DETAIL request."""
    return _request(StoreCommand.SLOT_DETAIL, _ref_bytes(ref) + _slot_byte(slot))


def parse_store_slot_detail(data: bytes, ref: StoreRef, slot: int) -> FlashSlotDetail:
    """Validate the qualified echo and parse indexed detail."""
    echo = _ref_bytes(ref) + _slot_byte(slot)
    detail = _exact_response(data, StoreCommand.SLOT_DETAIL, echo, _SLOT_DETAIL_SIZE - 1)
    return parse_flash_slot_detail(b"\x00\x4e" + bytes([slot]) + detail, slot)


def _parse_new_ref(data: bytes, command: StoreCommand, ref: StoreRef) -> StoreRef:
    binding = _exact_response(data, command, bytes([ref.id]), STORE_BINDING_SIZE)
    if binding in (ref.binding, ZERO_STORE_BINDING):
        raise _invalid(command, "new binding required")
    return StoreRef(ref.id, binding)


def build_store_adopt_command(ref: StoreRef) -> bytes:
    """Build an ADOPT request for an evaluated reference."""
    return _request(StoreCommand.ADOPT, _ref_bytes(ref))


def parse_store_adopt(data: bytes, ref: StoreRef) -> StoreRef:
    """Return the new binding for the adopted medium."""
    return _parse_new_ref(data, StoreCommand.ADOPT, ref)


def build_store_initialize_prepare_command(ref: StoreRef) -> bytes:
    """Build an INITIALIZE_PREPARE request."""
    return _request(StoreCommand.INITIALIZE_PREPARE, _ref_bytes(ref))


def parse_store_initialize_prepare(data: bytes, ref: StoreRef) -> bytes:
    """Return a nonzero eight-byte token addressed to the current reference."""
    command = StoreCommand.INITIALIZE_PREPARE
    token = _exact_response(data, command, _ref_bytes(ref), 8)
    if not _nonzero_token(token):
        raise _invalid(command, "empty preparation token")
    return token


def build_store_initialize_confirm_command(ref: StoreRef, token: bytes) -> bytes:
    """Build INITIALIZE_CONFIRM after explicit consent for this prepared store."""
    if not _nonzero_token(token):
        raise ValueError("Store initialization requires a nonzero eight-byte token")
    return _request(StoreCommand.INITIALIZE_CONFIRM, _ref_bytes(ref) + token)


def parse_store_initialize_confirm(data: bytes, ref: StoreRef) -> StoreRef:
    """Return the fresh reference after verified initialization."""
    return _parse_new_ref(data, StoreCommand.INITIALIZE_CONFIRM, ref)


def _validate_start_body(start_command: CommandCode, body: bytes, slot: int) -> None:
    if start_command == CommandCode.DIRECT_WRITE_START:
        if body and (len(body) != 4 or not any(body)):
            raise ValueError("Qualified Direct START requires an empty body or a positive size")
    elif start_command == CommandCode.PIPE_WRITE_START:
        if len(body) != _PIPE_START.size:
            raise ValueError("Qualified PIPE START requires a ten-byte full-frame body")
        version, flags, window, cadence, frame, size = _PIPE_START.unpack(body)
        if flags & ~PIPE_FLAG_COMPRESSED or not size or not _valid_pipe_parameters(version, window, cadence, frame):
            raise ValueError("Invalid qualified PIPE START parameters")
    elif start_command == CommandCode.DRIVE_WRITE_START:
        if len(body) not in (9, 13) or not body[2] & DRIVE_WRITE_FLAG_STORE_ONLY:
            raise ValueError("Qualified Drive START requires a marked named image")
        mode, _, flags, _, passes = body[:5]
        size = int.from_bytes(body[5:9], "little") if flags & DRIVE_WRITE_FLAG_COMPRESSED else None
        digest = int.from_bytes(body[-4:], "little")
        if body != build_named_store_start_command(slot, mode, passes, digest, uncompressed_size=size)[2:]:
            raise ValueError("Invalid qualified named START fields")
    else:
        raise ValueError("Store WRITE_START requires Direct, full-frame PIPE or marked Drive START")


def _valid_pipe_parameters(version: int, window: int, cadence: int, frame: int) -> bool:
    return (
        version == PIPE_VERSION
        and 1 <= window <= 32
        and 1 <= cadence <= 32
        and PIPE_FRAME_OVERHEAD < frame <= DEFAULT_MAX_FRAME
    )


def build_store_write_start_command(
    ref: StoreRef,
    slot: int,
    guard: StoreGuard,
    old_digest: int,
    old_fingerprint: int,
    start_command: CommandCode,
    start_body: bytes,
) -> bytes:
    """Build a guarded qualified START around an ordinary transfer family."""
    validate_slot_index(slot)
    guard = StoreGuard(guard)
    _validate_start_body(start_command, start_body, slot)
    named = start_command == CommandCode.DRIVE_WRITE_START
    if guard == StoreGuard.EMPTY and (old_digest or old_fingerprint):
        raise ValueError("EMPTY guard requires zero old digest and fingerprint")
    if guard == StoreGuard.EXACT and (named or old_fingerprint):
        raise ValueError("EXACT guard requires ordinary storage and zero fingerprint")
    if guard == StoreGuard.RESTART and (not named or old_digest):
        raise ValueError("RESTART guard requires named storage and zero old digest")
    body = _WRITE_GUARD.pack(slot, guard, old_digest, old_fingerprint)
    return _request(StoreCommand.WRITE_START, _ref_bytes(ref) + body + start_command.to_bytes(2, "big") + start_body)


def _validate_pipe_ack(ack: bytes) -> None:
    # The legacy parser tolerates extensions. The qualified envelope has an exact length.
    if len(ack) != _PIPE_ACK.size:
        raise _invalid(StoreCommand.WRITE_START, "wrong PIPE ACK length")
    version, window, cadence, frame, flags = _PIPE_ACK.unpack(ack)
    if flags & ~1 or not _valid_pipe_parameters(version, window, cadence, frame):
        raise _invalid(StoreCommand.WRITE_START, "invalid PIPE ACK parameters")


def parse_store_write_start(
    data: bytes, ref: StoreRef, slot: int, start_command: CommandCode, start_body: bytes
) -> bytes:
    """Validate the qualified and nested ACK and return its legacy ACK body."""
    _validate_start_body(start_command, start_body, slot)
    command = StoreCommand.WRITE_START
    body = _response(data, command)
    echo = _ref_bytes(ref) + _slot_byte(slot) + start_command.to_bytes(2, "big")
    if not body.startswith(echo):
        raise _invalid(command, "wrong reference, slot or transfer family")
    ack = body[len(echo) :]
    if start_command == CommandCode.DIRECT_WRITE_START and ack:
        raise _invalid(command, "unexpected Direct ACK body")
    if start_command == CommandCode.PIPE_WRITE_START:
        _validate_pipe_ack(ack)
    if start_command == CommandCode.DRIVE_WRITE_START:
        validate_named_store_start_response(b"\x00\x85" + ack, start_body[0], start_body[4])
    return ack


def build_store_display_command(ref: StoreRef, slot: int, digest: int, fingerprint: int) -> bytes:
    """Build a DISPLAY request with the observed slot digest and fingerprint."""
    return _request(StoreCommand.DISPLAY, _ref_bytes(ref) + _slot_byte(slot) + _DK.pack(digest, fingerprint))


def parse_store_display(data: bytes, ref: StoreRef, slot: int) -> None:
    """Require the exact queued DISPLAY ACK."""
    _exact_response(data, StoreCommand.DISPLAY, _ref_bytes(ref) + _slot_byte(slot))


def build_store_erase_command(
    ref: StoreRef, slot: int, state: FlashSlotState | int, digest: int, fingerprint: int
) -> bytes:
    """Build an ERASE request guarded by the observed slot metadata."""
    return _request(
        StoreCommand.ERASE,
        _ref_bytes(ref) + _slot_byte(slot) + bytes([FlashSlotState(state)]) + _DK.pack(digest, fingerprint),
    )


def parse_store_erase(data: bytes, ref: StoreRef, slot: int) -> None:
    """Require the exact ERASE ACK."""
    _exact_response(data, StoreCommand.ERASE, _ref_bytes(ref) + _slot_byte(slot))


def build_store_erase_all_command(ref: StoreRef) -> bytes:
    """Build an ERASE_ALL request for one qualified store."""
    return _request(StoreCommand.ERASE_ALL, _ref_bytes(ref))


def parse_store_erase_all(data: bytes, ref: StoreRef) -> None:
    """Require the exact ERASE_ALL ACK."""
    _exact_response(data, StoreCommand.ERASE_ALL, _ref_bytes(ref))


def build_store_reset_report_command(start: int, limit: int) -> bytes:
    """Build a request for a page of the durable reset report."""
    if not 0 <= start < STORE_REPORT_END:
        raise ValueError("Reset report start must be between 0 and 65534")
    _page_limit(limit)
    return _request(StoreCommand.RESET_REPORT, _REPORT_REQUEST.pack(start, limit))


def parse_store_reset_report(data: bytes, start: int, limit: int) -> StoreResetReportPage:
    """Parse a reset report page. Entries are indexed in durable report order."""
    command = StoreCommand.RESET_REPORT
    body = _response(data, command)
    if len(body) < _REPORT_PAGE.size:
        raise _invalid(command, "short page")
    epoch, flags, next_start, count = _REPORT_PAGE.unpack_from(body)
    rows = body[_REPORT_PAGE.size :]
    if len(rows) != count * _REPORT_ENTRY.size or count > min(limit, STORE_PAGE_MAX, STORE_REPORT_END - start):
        raise _invalid(command, "wrong report record count")
    if next_start != STORE_REPORT_END and (not count or next_start != start + count):
        raise _invalid(command, "wrong report cursor")
    empty_report = epoch == 0 and flags == 0 and count == 0 and next_start == STORE_REPORT_END
    if (epoch == 0 or (start == 0 and not count)) and not empty_report:
        raise _invalid(command, "invalid empty report")
    records = tuple(
        StoreResetRecord(
            start + offset, store_id, _known_value(StoreBackend, backend), _known_value(StoreResetOutcome, outcome)
        )
        for offset, (store_id, backend, outcome) in enumerate(_REPORT_ENTRY.iter_unpack(rows))
    )
    if any(record.id == STORE_LIST_END for record in records):
        raise _invalid(command, "reserved store ID")
    return StoreResetReportPage(epoch, StoreResetFlag(flags), next_start, records)


def _report_control(epoch: int, entry: int) -> bytes:
    if not 0 < epoch <= 0xFFFFFFFFFFFFFFFF:
        raise ValueError("Reset report epoch must be a nonzero unsigned 64-bit value")
    if not 0 <= entry < STORE_REPORT_END:
        raise ValueError("Reset report entry must be between 0 and 65534")
    return _REPORT_CONTROL.pack(epoch, entry)


def build_store_reset_retry_command(epoch: int, entry: int) -> bytes:
    """Build a RESET_RETRY request for a physically confirmed report entry."""
    return _request(StoreCommand.RESET_RETRY, _report_control(epoch, entry))


def parse_store_reset_retry(data: bytes, epoch: int, entry: int) -> None:
    """Require an exact RESET_RETRY echo after durable result publication."""
    _exact_response(data, StoreCommand.RESET_RETRY, _report_control(epoch, entry))


def build_store_retire_command(epoch: int, entry: int) -> bytes:
    """Build a RETIRE request for a physically confirmed report entry."""
    return _request(StoreCommand.RETIRE, _report_control(epoch, entry))


def parse_store_retire(data: bytes, epoch: int, entry: int) -> None:
    """Require an exact RETIRE echo after durable result publication."""
    _exact_response(data, StoreCommand.RETIRE, _report_control(epoch, entry))
