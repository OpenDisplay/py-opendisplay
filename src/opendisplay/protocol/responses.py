"""BLE response validation and parsing."""

from __future__ import annotations

import re
import struct
from dataclasses import dataclass

from ..exceptions import (
    AuthenticationFailedError,
    AuthenticationRequiredError,
    AuthenticationSessionExistsError,
    ConfigKeyMismatchError,
    ConfigReadOnlyError,
    ConfigSecretNeedsClaimError,
    ConfigWriteBusyError,
    DeepSleepRefusedError,
    DriveEtagMismatchError,
    DriveModeTemperatureError,
    DriveModeUnavailableError,
    DriveRuntimeError,
    DriveSequenceUnsupportedError,
    InvalidResponseError,
    NeedsMigrationError,
    NfcWriteError,
    PanelBusyError,
    ProtocolError,
    Sec2RequiredError,
    SlotStoreStartError,
)
from ..models.deep_sleep import DeepSleepCycle, DeepSleepCycleStatus
from ..models.firmware import FirmwareVersion
from ..models.ident import SLIDESHOW_MIN_PROTO_MINOR, DeviceIdent, FirmwareTarget, IdentDisplay
from .commands import RESPONSE_HIGH_BIT_FLAG, CommandCode

# Status bytes returned in AUTHENTICATE responses
_AUTH_STATUS_OK = 0x00
_AUTH_STATUS_WRONG_KEY = 0x01
_AUTH_STATUS_ALREADY_AUTHENTICATED = 0x02
_AUTH_STATUS_ENCRYPTION_NOT_CONFIGURED = 0x03
_AUTH_STATUS_RATE_LIMITED = 0x04
_AUTH_STATUS_V2_REQUIRED = 0x05  # firmware 3.0, claimed: use SEC2 (SECURITY_V2.md § 3.1, provisional)

# Default device ID used by old firmware (pre-23-byte challenge format)
_DEFAULT_DEVICE_ID = bytes([0x00, 0x00, 0x00, 0x01])


def unpack_command_code(data: bytes, offset: int = 0) -> int:
    """Extract 2-byte big-endian command code from response data.

    Args:
        data: Response data from device
        offset: Byte offset to read from (default: 0)

    Returns:
        Command code as integer

    Raises:
        InvalidResponseError: If fewer than 2 bytes are available at ``offset``.
    """
    if len(data) < offset + 2:
        raise InvalidResponseError(f"Response too short for a command code: {len(data)} bytes at offset {offset}")
    return int(struct.unpack(">H", data[offset : offset + 2])[0])


def describe_command_code(code: int) -> str:
    """Return a ``NAME (0xnnnn)`` label for a response's command code.

    Resolves the ACK high bit and the ``0xFF`` NACK prefix back to the underlying
    command, so a frame logged while being dropped names the exchange it came
    from rather than only its raw code. Unknown codes report bare hex.

    Args:
        code: 2-byte command code from a response

    Returns:
        Human-readable label, e.g. ``READ_FW_VERSION (0x0043)``
    """
    label = f"0x{code:04x}"
    if (code >> 8) == 0xFF:
        base, kind = code & 0xFF, " NACK"
    elif code & RESPONSE_HIGH_BIT_FLAG:
        base, kind = code & ~RESPONSE_HIGH_BIT_FLAG, " ACK"
    else:
        base, kind = code, ""
    try:
        return f"{CommandCode(base).name}{kind} ({label})"
    except ValueError:
        return label


def matches_command_echo(data: bytes, expected_cmd: CommandCode) -> bool:
    """Return True if ``data`` opens with ``expected_cmd``'s echo.

    Firmware echoes commands in responses, sometimes with the ACK high bit set;
    both forms count as a match. Callers use this to tell a response to the
    command they sent from a frame belonging to some other exchange, which the
    notification queue cannot distinguish on its own.

    Args:
        data: Response data from device
        expected_cmd: Expected command echo

    Returns:
        True if the leading 2 bytes echo ``expected_cmd``
    """
    if len(data) < 2:
        return False
    echo = unpack_command_code(data)
    return echo in (expected_cmd, expected_cmd | RESPONSE_HIGH_BIT_FLAG)


def strip_command_echo(data: bytes, expected_cmd: CommandCode) -> bytes:
    """Strip command echo from response data.

    Firmware echoes commands in responses, sometimes with high bit set.
    This function removes the 2-byte echo if present.

    A non-matching frame is returned unchanged rather than rejected, so callers
    that can receive foreign frames must screen them with
    :func:`matches_command_echo` first — otherwise the echo survives into the
    payload and is parsed as data.

    Args:
        data: Response data from device
        expected_cmd: Expected command echo

    Returns:
        Data with echo stripped (if present), otherwise original data
    """
    if matches_command_echo(data, expected_cmd):
        return data[2:]
    return data


def is_compressed_failure_frame(response: bytes) -> bool:
    """Return True if ``response`` is a firmware compressed-direct-write failure frame.

    Firmware signals that it cannot honor a compressed DIRECT_WRITE_START by
    replying with a 2-byte error frame. Older firmware sends the non-conformant
    ``{0xFF, 0xFF}``; spec-conformant firmware sends ``{0xFF, <cmd low byte>}``
    i.e. ``{0xFF, 0x70}``. Both mean "fall back to the uncompressed protocol",
    so the client accepts either form.
    """
    return (
        len(response) == 2
        and response[0] == 0xFF
        and response[1]
        in (
            0xFF,
            CommandCode.DIRECT_WRITE_START & 0xFF,
        )
    )


def check_response_type(response: bytes) -> tuple[CommandCode, bool]:
    """Check response type and whether it's an ACK.

    Args:
        response: Raw response data from device

    Returns:
        Tuple of (command_code, is_ack)
        - command_code: The command code (without high bit)
        - is_ack: True if response has high bit set (RESPONSE_HIGH_BIT_FLAG)
    """
    code = unpack_command_code(response)
    is_ack = bool(code & RESPONSE_HIGH_BIT_FLAG)
    raw = code & ~RESPONSE_HIGH_BIT_FLAG
    try:
        command = CommandCode(raw)
    except ValueError as e:
        # Firmware error frames (e.g. {0xFF,0xFF} compressed-failure, 4-byte
        # NACKs) carry codes that aren't in CommandCode; surface a typed protocol
        # error instead of a bare ValueError so upload loops can handle it.
        raise InvalidResponseError(f"Unknown command code in response: 0x{raw:04x}") from e
    return command, is_ack


def validate_ack_response(data: bytes, expected_command: int) -> None:
    """Validate ACK response from device.

    ACK responses echo the command code (sometimes with high bit set).

    Args:
        data: Raw response data
        expected_command: Command code that was sent

    Raises:
        InvalidResponseError: If response invalid or doesn't match command
    """
    if len(data) < 2:
        raise InvalidResponseError(f"ACK too short: {len(data)} bytes (need at least 2)")

    response_code = unpack_command_code(data)

    # Response can be exact echo or with high bit set (RESPONSE_HIGH_BIT_FLAG | cmd)
    valid_responses = {expected_command, expected_command | RESPONSE_HIGH_BIT_FLAG}

    if response_code not in valid_responses:
        raise InvalidResponseError(f"ACK mismatch: expected 0x{expected_command:04x}, got 0x{response_code:04x}")


def parse_authenticate_challenge(data: bytes) -> tuple[bytes, bytes]:
    """Parse step-1 AUTHENTICATE response and return the server nonce and device ID.

    Supports two formats:
    - Old (19 bytes): [0x0050][status:1][server_nonce:16]
    - New (23 bytes): [0x0050][status:1][server_nonce:16][device_id:4]

    Args:
        data: Raw BLE notification from device

    Returns:
        Tuple of (server_nonce: bytes[16], device_id: bytes[4]).
        device_id defaults to [0x00, 0x00, 0x00, 0x01] for old firmware.

    Raises:
        AuthenticationSessionExistsError: If device reports an existing session (status 0x02) —
            caller should retry to receive a fresh challenge.
        AuthenticationFailedError: If device returns an error status
        AuthenticationRequiredError: If encryption is not configured on the device
        InvalidResponseError: If response format is invalid
    """
    if len(data) < 2:
        raise InvalidResponseError(f"Auth challenge response too short: {len(data)} bytes")

    echo = unpack_command_code(data)
    if echo not in (0x0050, 0x0050 | RESPONSE_HIGH_BIT_FLAG):
        raise InvalidResponseError(f"Auth challenge echo mismatch: got 0x{echo:04x}")

    if len(data) < 3:
        raise InvalidResponseError("Auth challenge response missing status byte")

    status = data[2]
    if status == _AUTH_STATUS_ALREADY_AUTHENTICATED:
        raise AuthenticationSessionExistsError("Device has an active session; retry to get a fresh challenge")
    if status == _AUTH_STATUS_ENCRYPTION_NOT_CONFIGURED:
        raise AuthenticationRequiredError("Device does not have encryption configured")
    if status == _AUTH_STATUS_V2_REQUIRED:
        raise Sec2RequiredError()
    if status == _AUTH_STATUS_RATE_LIMITED:
        raise AuthenticationFailedError("Authentication rate limit exceeded — wait before retrying")
    if status != _AUTH_STATUS_OK:
        raise AuthenticationFailedError(f"Auth challenge failed with status 0x{status:02x}")

    if len(data) < 19:  # 2 echo + 1 status + 16 nonce
        raise InvalidResponseError(f"Auth challenge response too short for nonce: {len(data)} bytes (need 19)")

    server_nonce = data[3:19]
    device_id = data[19:23] if len(data) >= 23 else _DEFAULT_DEVICE_ID
    return server_nonce, device_id


_AUTH_CHALLENGE_LEN = 23  # 2 echo + 1 status + 16 server nonce + 4 device id
_AUTH_SUCCESS_LEN = 19  # 2 echo + 1 status + 16 server proof


def is_authenticate_challenge_frame(data: bytes) -> bool:
    """Return True if ``data`` is a step-1 AUTHENTICATE challenge rather than a step-2 response.

    A challenge and a step-2 success both carry status 0x00, so the status byte
    cannot tell them apart; the frame length is the only discriminator. Firmware
    old enough to send a 19-byte challenge (no device ID) is indistinguishable
    from a success and is not recognised here.
    """
    return (
        len(data) == _AUTH_CHALLENGE_LEN
        and unpack_command_code(data) in (0x0050, 0x0050 | RESPONSE_HIGH_BIT_FLAG)
        and data[2] == _AUTH_STATUS_OK
    )


def parse_authenticate_success(data: bytes) -> bytes:
    """Parse step-2 AUTHENTICATE response and return the server proof.

    Expected format: [0x0050][status:1][server_response:16], exactly 19 bytes.

    Args:
        data: Raw BLE notification from device

    Returns:
        16-byte server response (proof that device also knows the key)

    Raises:
        AuthenticationError: If device rejects the challenge response
        InvalidResponseError: If response format is invalid
    """
    if len(data) < 2:
        raise InvalidResponseError(f"Auth success response too short: {len(data)} bytes")

    echo = unpack_command_code(data)
    if echo not in (0x0050, 0x0050 | RESPONSE_HIGH_BIT_FLAG):
        raise InvalidResponseError(f"Auth success echo mismatch: got 0x{echo:04x}")

    if len(data) < 3:
        raise InvalidResponseError("Auth success response missing status byte")

    status = data[2]
    if status == _AUTH_STATUS_WRONG_KEY:
        raise AuthenticationFailedError("Authentication failed: wrong encryption key")
    if status == _AUTH_STATUS_V2_REQUIRED:
        raise Sec2RequiredError()
    if status == _AUTH_STATUS_RATE_LIMITED:
        raise AuthenticationFailedError("Authentication rate limit exceeded — wait before retrying")
    if status != _AUTH_STATUS_OK:
        raise AuthenticationFailedError(f"Authentication failed with status 0x{status:02x}")

    if is_authenticate_challenge_frame(data):
        raise InvalidResponseError("Expected the step-2 auth response but got a step-1 challenge frame")
    if len(data) != _AUTH_SUCCESS_LEN:
        raise InvalidResponseError(
            f"Auth success response has the wrong length: {len(data)} bytes (need {_AUTH_SUCCESS_LEN})"
        )

    return data[3:]


def parse_firmware_version(data: bytes) -> FirmwareVersion:
    """Parse firmware version response.

    Format: [echo:2][major:1][minor:1][shaLength:1][sha:variable][patch:1]

    The trailing patch byte was added after the 2.25.0 firmware release; it
    is placed after the SHA so older hosts that stop reading there keep
    working. When absent, patch is reported as 0.

    Args:
        data: Raw firmware version response

    Returns:
        FirmwareVersion dictionary with 'major', 'minor', 'sha', and 'patch' fields

    Raises:
        AuthenticationRequiredError: If the device answers ``[00][43][FE]``: firmware that gates
            every command behind the session (Firmware_Silabs 2.x with encryption on)
        InvalidResponseError: If response format invalid
    """
    if len(data) == 3 and data[1] == 0x43 and data[2] == 0xFE:
        raise AuthenticationRequiredError("The device answers nothing before a session; connect with its key")
    if len(data) < 5:
        raise InvalidResponseError(f"Firmware version response too short: {len(data)} bytes (need at least 5)")

    # Validate echo
    echo = unpack_command_code(data)
    if echo not in (0x0043, 0x0043 | RESPONSE_HIGH_BIT_FLAG):
        raise InvalidResponseError(f"Firmware version echo mismatch: expected 0x0043, got 0x{echo:04x}")

    major = data[2]
    minor = data[3]
    sha_length = data[4]

    # SHA hash is always present in firmware responses
    if sha_length == 0:
        raise InvalidResponseError("Firmware version missing SHA hash (shaLength is 0)")

    # Validate sufficient bytes for SHA
    expected_total_length = 5 + sha_length
    if len(data) < expected_total_length:
        raise InvalidResponseError(
            f"Firmware version response incomplete: expected {expected_total_length} bytes "
            f"(5 header + {sha_length} SHA), got {len(data)}"
        )

    # Extract SHA bytes and decode as ASCII string
    sha_bytes = data[5 : 5 + sha_length]
    try:
        sha = sha_bytes.decode("ascii")
    except UnicodeDecodeError as e:
        raise InvalidResponseError(f"Invalid SHA hash encoding (expected ASCII): {e}") from e

    # Optional trailing patch byte (firmware > 2.25.0); absent on older firmware.
    patch = data[5 + sha_length] if len(data) > 5 + sha_length else 0

    return {
        "major": major,
        "minor": minor,
        "sha": sha,
        "patch": patch,
    }


# Upload START refusals that carry a reason (firmware 3.0, opendisplay_protocol.h section 4h).
# The same two values are free in the DIRECT_WRITE, partial and PIPE START error sets.
UPLOAD_START_NACK_NEEDS_MIGRATION = 0x08
UPLOAD_START_NACK_PANEL_BUSY = 0x09

# Full-frame START only, after taking the PRELOAD arm.
UPLOAD_START_NACK_STORE_FAILED = 0x0A
# Config write refusal (section 4g): nothing was stored, a display pass was reading the config.
CONFIG_WRITE_NACK_BUSY = 0x01
# Firmware 3.0 security refusals (SECURITY_V2.md § 10.3/10.4). Provisional: defined in
# Firmware_Unified shared/core/od_sec2_wire.h, not yet in the protocol header's section 4g.
# Protocol 2.9: the config is read-only (third-party firmware, or a locked OpenDisplay config);
# do not retry (OD_ERR_CONFIG_READ_ONLY).
CONFIG_WRITE_NACK_READ_ONLY = 0x02
CONFIG_WRITE_NACK_SECRET_NEEDS_CLAIM = 0x10
CONFIG_WRITE_NACK_KEY_MISMATCH = 0x11

_UPLOAD_START_OPCODES = (
    CommandCode.DIRECT_WRITE_START & 0xFF,
    CommandCode.DIRECT_WRITE_PARTIAL_START & 0xFF,
    CommandCode.PIPE_WRITE_START & 0xFF,
)


def raise_for_upload_start_refusal(opcode: int, err: int, *, stored: bool = False) -> None:
    """Raise the typed error for an upload START refusal that names its reason.

    Args:
        opcode: Low byte of the refused START (0x70, 0x76 or 0x80)
        err: Error byte of the NACK
        stored: The START was armed for a stored upload.

    Raises:
        NeedsMigrationError: err 0x08
        PanelBusyError: err 0x09 (PIPE never sends it: it ACKs before the panel comes up)
        SlotStoreStartError: err 0x0A on a full-frame Direct or PIPE START

    Any other combination returns, so the caller's existing handling applies.
    """
    if opcode not in _UPLOAD_START_OPCODES:
        return
    if err == UPLOAD_START_NACK_NEEDS_MIGRATION:
        raise NeedsMigrationError()
    if err == UPLOAD_START_NACK_PANEL_BUSY and opcode != CommandCode.PIPE_WRITE_START & 0xFF:
        raise PanelBusyError()
    if stored and err == UPLOAD_START_NACK_STORE_FAILED and opcode != CommandCode.DIRECT_WRITE_PARTIAL_START:
        raise SlotStoreStartError("Armed START could not open the slot or its PRELOAD arm was invalidated")


_CONFIG_WRITE_REFUSALS: dict[int, type[ProtocolError]] = {
    CONFIG_WRITE_NACK_BUSY: ConfigWriteBusyError,
    CONFIG_WRITE_NACK_READ_ONLY: ConfigReadOnlyError,
    CONFIG_WRITE_NACK_SECRET_NEEDS_CLAIM: ConfigSecretNeedsClaimError,
    CONFIG_WRITE_NACK_KEY_MISMATCH: ConfigKeyMismatchError,
}


def raise_for_config_write_refusal(response: bytes) -> None:
    """Raise the typed error for a config write refusal ``[FF][41|42][err][00]`` that names its reason.

    Raises:
        ConfigWriteBusyError: err 0x01
        ConfigSecretNeedsClaimError: err 0x10
        ConfigKeyMismatchError: err 0x11

    Any other frame returns, so the caller's existing handling applies.
    """
    opcodes = (CommandCode.WRITE_CONFIG & 0xFF, CommandCode.WRITE_CONFIG_CHUNK & 0xFF)
    if len(response) == 4 and response[0] == 0xFF and response[1] in opcodes and response[3] == 0x00:
        error = _CONFIG_WRITE_REFUSALS.get(response[2])
        if error is not None:
            raise error()


_IDENT_HEADER_LEN = 5  # echo:2 + proto_minor + fw_target + display_count
_IDENT_RECORD = struct.Struct("<HHHB")
_IDENT_TAIL = struct.Struct("<BHHB")


def is_ident_unsupported_frame(data: bytes) -> bool:
    """Whether ``data`` is how firmware without READ_IDENT answers the command.

    Seen on hardware: ``[00][46][FE]`` (the session gate of an encrypted 2.x device refusing an
    opcode it does not know). ``[FF][46]...`` is the generic NACK for the opcode.
    """
    low = CommandCode.READ_IDENT & 0xFF
    if len(data) >= 2 and data[0] == 0xFF and data[1] == low:
        return True
    return len(data) == 3 and data[1] == low and data[2] == 0xFE


# CMD_DRIVE_WRITE_START refusals (opendisplay_protocol.h section 4e).
DRIVE_NACK_BAD_ARGS = 0x01
DRIVE_NACK_NO_CONFIG = 0x02
DRIVE_NACK_BAD_MODE = 0x03
DRIVE_NACK_BAD_SIZE = 0x04
DRIVE_NACK_UNSUPPORTED = 0x05
DRIVE_NACK_TEMP_RANGE = 0x06
DRIVE_NACK_SEQ_UNSUPPORTED = 0x07
DRIVE_NACK_PANEL_BUSY = 0x08
# Protocol 2.5: the ETAG flag's old_etag is not the displayed etag; the device has cleared it.
DRIVE_NACK_ETAG_MISMATCH = 0x09
DRIVE_NACK_STORE_REFUSED = 0x0B
DRIVE_NACK_RUNTIME = 0x0C
_DRIVE_NACK_NAMES = {
    DRIVE_NACK_BAD_ARGS: "bad arguments",
    DRIVE_NACK_BAD_SIZE: "declared size is not passes x frame",
    DRIVE_NACK_UNSUPPORTED: "unsupported on this target",
    DRIVE_NACK_ETAG_MISMATCH: "the panel does not show the frame the etag names",
}
_TEMP_UNKNOWN = 0x7F


def is_drive_size_refusal(data: bytes) -> bool:
    """Whether ``data`` refuses a CMD_DRIVE_WRITE_START (0x0085) for its declared size (0x04)."""
    return len(data) >= 3 and data[0] == 0xFF and data[1] == 0x85 and data[2] == DRIVE_NACK_BAD_SIZE


def parse_drive_write_start(data: bytes) -> tuple[int, int, int | None]:
    """Parse the answer to CMD_DRIVE_WRITE_START (0x0085).

    Returns:
        ``(mode, passes, temp_c)``: the mode the device actually runs (it may differ from the
        one asked for), the frames it now expects, and its panel temperature (``None`` unknown).

    Raises:
        DriveModeUnavailableError: 0x03, the mode is absent from the bound drive set.
        DriveModeTemperatureError: 0x06, the temperature is outside the mode's window.
        DriveSequenceUnsupportedError: 0x07.
        PanelBusyError: 0x08, transient.
        NeedsMigrationError: 0x02, no display or no drive data.
        DriveEtagMismatchError: 0x09, the etag claim is not what the panel shows.
        SlotStoreStartError: 0x0B, a named arm prevents the live START.
        DriveRuntimeError: 0x0C, executing a live drive failed before START ACK.
        InvalidResponseError: Any other refusal (code named), or a malformed answer.
    """
    if len(data) >= 4 and data[0] == 0xFF and data[1] == 0x85:
        err, mode = data[2], data[3]
        if err == DRIVE_NACK_BAD_MODE:
            raise DriveModeUnavailableError(mode)
        if err == DRIVE_NACK_TEMP_RANGE:
            raise DriveModeTemperatureError(mode)
        if err == DRIVE_NACK_SEQ_UNSUPPORTED:
            raise DriveSequenceUnsupportedError()
        if err == DRIVE_NACK_PANEL_BUSY:
            raise PanelBusyError()
        if err == DRIVE_NACK_NO_CONFIG:
            raise NeedsMigrationError()
        if err == DRIVE_NACK_STORE_REFUSED:
            raise SlotStoreStartError(f"Named slot arm prevented live drive START for mode {mode} (0x0b)")
        if err == DRIVE_NACK_RUNTIME:
            raise DriveRuntimeError(mode)
        name = _DRIVE_NACK_NAMES.get(err, "unknown error")
        error = DriveEtagMismatchError if err == DRIVE_NACK_ETAG_MISMATCH else InvalidResponseError
        raise error(f"Drive write START for mode {mode} refused: 0x{err:02x} ({name})")
    if len(data) < 5 or data[0] != 0x00 or data[1] != 0x85:
        raise InvalidResponseError(f"Unexpected answer to drive write START: {data.hex() or '<empty>'}")
    temp = data[4]
    return data[2], data[3], None if temp == _TEMP_UNKNOWN else int.from_bytes(bytes([temp]), "little", signed=True)


_IDENT_BOARD_MAX = 32
_IDENT_BOARD_NAME = re.compile(rb"[a-z0-9_-]+")


def _ident_board(after_tail: bytes) -> tuple[str | None, bytes]:
    """The release board after the 3.0 tail, ``[board_len][board]``, and the bytes after it.

    A length of 0 means not a release board. A field cut short, longer than 32 characters or
    outside ``[a-z0-9_-]`` is not trusted: no board, and every byte stays in ``extra``.
    """
    if not after_tail:
        return None, b""
    length = after_tail[0]
    name = after_tail[1 : 1 + length]
    if length == 0:
        return None, after_tail[1:]
    if length > _IDENT_BOARD_MAX or len(name) < length or not _IDENT_BOARD_NAME.fullmatch(name):
        return None, after_tail
    return name.decode("ascii"), after_tail[1 + length :]


_DEEP_SLEEP_STATUS = {
    0x00: DeepSleepCycleStatus.RTC,
    0x01: DeepSleepCycleStatus.PERSISTED,
    0x02: DeepSleepCycleStatus.UNCHANGED,
}


def parse_deep_sleep_answer(data: bytes) -> DeepSleepCycle | None:
    """Parse the device's answer to CMD_DEEP_SLEEP (0x0053).

    Returns:
        The cycle in force for the extended form's ACK ``[0x00][0x53][status][cycle:4 LE]``;
        ``None`` for the short ACK ``[0x00][0x53]``, which is all a device that ignored the
        extended form's tail sends.

    Raises:
        DeepSleepRefusedError: ``[0xFF][0x53][code]``.
        InvalidResponseError: Anything else.
    """
    if len(data) >= 3 and data[0] == 0xFF and data[1] == 0x53:
        raise DeepSleepRefusedError(data[2])
    if len(data) == 2 and data == b"\x00\x53":
        return None
    if len(data) >= 7 and data[:2] == b"\x00\x53" and data[2] in _DEEP_SLEEP_STATUS:
        return DeepSleepCycle(_DEEP_SLEEP_STATUS[data[2]], int.from_bytes(data[3:7], "little"))
    raise InvalidResponseError(f"Unexpected answer to deep sleep: {data.hex() or '<empty>'}")


def parse_read_ident(data: bytes) -> DeviceIdent:
    """Parse a READ_IDENT (0x0046) response.

    A reply that ends after the display records comes from 2.x firmware and has no tail.
    The release board after the 3.0 tail goes to ``DeviceIdent.board``; any other bytes after the
    tail are kept in ``DeviceIdent.extra``.

    Raises:
        InvalidResponseError: If the echo is wrong or the reply is cut short
    """
    if len(data) < _IDENT_HEADER_LEN:
        raise InvalidResponseError(f"READ_IDENT response too short: {len(data)} bytes (need {_IDENT_HEADER_LEN})")
    if not matches_command_echo(data, CommandCode.READ_IDENT):
        raise InvalidResponseError(f"READ_IDENT echo mismatch: got 0x{unpack_command_code(data):04x}")
    proto_minor, raw_target, count = data[2], data[3], data[4]
    if proto_minor >= SLIDESHOW_MIN_PROTO_MINOR and count > 4:
        raise InvalidResponseError(f"READ_IDENT response has too many display records ({count})")
    records_end = _IDENT_HEADER_LEN + count * _IDENT_RECORD.size
    if len(data) < records_end:
        raise InvalidResponseError(
            f"READ_IDENT response cut short: {len(data)} bytes, {count} display record(s) need {records_end}"
        )
    displays = tuple(
        IdentDisplay(*_IDENT_RECORD.unpack_from(data, _IDENT_HEADER_LEN + i * _IDENT_RECORD.size)) for i in range(count)
    )
    fw_target: FirmwareTarget | int
    try:
        fw_target = FirmwareTarget(raw_target)
    except ValueError:
        fw_target = raw_target
    rest = data[records_end:]
    if not rest:
        return DeviceIdent(proto_minor=proto_minor, fw_target=fw_target, displays=displays)
    if len(rest) < _IDENT_TAIL.size:
        raise InvalidResponseError(
            f"READ_IDENT tail cut short: {len(rest)} byte(s) after the display records (need {_IDENT_TAIL.size})"
        )
    flags, max_config, max_seq_steps, escapes = _IDENT_TAIL.unpack_from(rest)
    board_field = rest[_IDENT_TAIL.size :]
    if proto_minor >= SLIDESHOW_MIN_PROTO_MINOR and board_field:
        board_len = board_field[0]
        if board_len > _IDENT_BOARD_MAX or len(board_field) <= board_len:
            raise InvalidResponseError("Invalid READ_IDENT board field length")
    board, extra = _ident_board(board_field)
    return DeviceIdent(
        proto_minor=proto_minor,
        fw_target=fw_target,
        displays=displays,
        flags=flags,
        max_config=max_config,
        max_seq_steps=max_seq_steps,
        escapes=escapes,
        board=board,
        extra=extra,
    )


MSD_LENGTH = 16  # company_id:2 + dynamic:11 + chip_temp:1 + battery_low:1 + status:1


def parse_read_msd(data: bytes) -> bytes:
    """Parse a READ_MSD response into the raw 16-byte MSD record.

    Format: [echo:2][msd:16]

    Args:
        data: Raw READ_MSD response

    Returns:
        The 16-byte manufacturer-specific data record, still carrying its
        leading company ID -- ``parse_advertisement`` accepts it as-is.

    Raises:
        InvalidResponseError: If the echo or length is wrong
    """
    echo = unpack_command_code(data) if len(data) >= 2 else None
    if echo not in (0x0044, 0x0044 | RESPONSE_HIGH_BIT_FLAG):
        raise InvalidResponseError(f"READ_MSD echo mismatch: expected 0x0044, got {echo and f'0x{echo:04x}'}")

    msd = data[2:]
    if len(msd) != MSD_LENGTH:
        raise InvalidResponseError(f"READ_MSD payload must be {MSD_LENGTH} bytes, got {len(msd)}")

    return msd


# ─── PIPE_WRITE (0x0080-0x0082) sliding-window responses ──────────────────────

# 0x0080 START NACK error codes (Part 1 §1.1)
PIPE_START_NACK_BAD_PARAMS = 0x01  # bad version / params
PIPE_START_NACK_COMPRESSION = 0x02  # compression unsupported (retry uncompressed)
PIPE_START_NACK_SIZE = 0x03  # total_size mismatch vs panel config
PIPE_START_NACK_BUSY = 0x04  # busy / bad state
PIPE_START_NACK_ETAG_MISMATCH = 0x05  # partial: old_etag == 0 or != device displayed_etag
PIPE_START_NACK_PARTIAL_UNSUPPORTED = 0x06  # partial: bpp != 1 or unsupported driver
PIPE_START_NACK_RECT_INVALID = 0x07  # partial: rect zero-size / OOB / misaligned

# 0x0081 DATA NACK error codes (all fatal, Part 1 §1.3)
PIPE_DATA_NACK_DECOMPRESS = 0x02
PIPE_DATA_NACK_WRITE = 0x03
PIPE_DATA_NACK_STATE = 0x04

# Frame classifications returned by classify_pipe_frame().
PIPE_FRAME_ACK = "PIPE_ACK"
PIPE_FRAME_NACK = "PIPE_NACK"
PIPE_FRAME_END_ACK = "END_ACK"
PIPE_FRAME_END_NACK = "END_NACK"
PIPE_FRAME_OTHER = "OTHER"


@dataclass(frozen=True)
class PipeParams:
    """Effective sliding-window parameters after the min-rule negotiation.

    All values are the negotiated effective ones (min of client request and
    device maximum), computed identically on both sides.

    Attributes:
        window: W_eff — tokens in flight (1..32).
        ack_every: N_eff — ACK cadence, clamped to <= window.
        max_frame: frame_eff — effective frame size in bytes (<= 244).
        selective: Response flags bit0 — receiver buffers out-of-order chunks
            (selective repeat). When False the sender uses rewind-style recovery.
        compressed: Whether this transfer streams zlib-compressed bytes.
        partial: Whether this is a partial-region refresh (0x0080 flags bit1
            requested and confirmed by the device's ACK flags bit1). Partial
            transfers never auto-complete, so the sender always uses the explicit
            0x0082 END completion contract.
    """

    window: int
    ack_every: int
    max_frame: int
    selective: bool
    compressed: bool
    partial: bool = False


def parse_pipe_start_response(data: bytes) -> tuple[bool, object]:
    """Parse a PIPE_WRITE_START (0x0080) response.

    Both forms tolerate trailing bytes (future fields).

    ACK  (>= 8 B): [0x00][0x80][ver:1][dev_max_window:1][dev_max_ack_every:1]
                   [dev_max_frame:2 LE][flags:1]
    NACK (4 B):    [0xFF][0x80][err:1][0x00]

    Args:
        data: Decrypted response bytes (``_read`` yields the ``00 80`` / ``FF 80``
            prefix on both plaintext and encrypted links).

    Returns:
        (True, (ver, dev_max_window, dev_max_ack_every, dev_max_frame, flags)) on ACK,
        or (False, err_code) on NACK.

    Raises:
        InvalidResponseError: On a too-short/garbled ACK or an unexpected echo.
    """
    if len(data) < 2:
        raise InvalidResponseError(f"PIPE START response too short: {len(data)} bytes")

    if data[0] == 0xFF and data[1] == 0x80:
        err = data[2] if len(data) >= 3 else 0
        return False, err

    if data[0] == 0x00 and data[1] == 0x80:
        if len(data) < 8:
            raise InvalidResponseError(f"PIPE START ACK too short: {len(data)} bytes (need >= 8)")
        ver = data[2]
        dev_max_window = data[3]
        dev_max_ack_every = data[4]
        dev_max_frame = int(struct.unpack("<H", data[5:7])[0])
        flags = data[7]
        return True, (ver, dev_max_window, dev_max_ack_every, dev_max_frame, flags)

    raise InvalidResponseError(f"Unexpected PIPE START echo: 0x{data[0]:02x}{data[1]:02x}")


def parse_pipe_data_ack(data: bytes) -> tuple[int, int]:
    """Parse a PIPE_WRITE_DATA ACK: [0x00][0x81][highest_seen:1][ack_mask:4 LE].

    Trailing bytes tolerated.

    Returns:
        (highest_seen, ack_mask)

    Raises:
        InvalidResponseError: If the frame is not a >= 7-byte 0x0081 ACK.
    """
    if len(data) < 7 or data[0] != 0x00 or data[1] != 0x81:
        raise InvalidResponseError(f"Not a PIPE DATA ACK: {data[:8].hex()}")
    highest_seen = data[2]
    ack_mask = int(struct.unpack("<I", data[3:7])[0])
    return highest_seen, ack_mask


def parse_pipe_data_nack(data: bytes) -> tuple[int, int, int]:
    """Parse a PIPE_WRITE_DATA NACK: [0xFF][0x81][err:1][highest_seen:1][ack_mask:4 LE].

    Trailing bytes tolerated.

    Returns:
        (err, highest_seen, ack_mask)

    Raises:
        InvalidResponseError: If the frame is not a >= 8-byte 0xFF81 NACK.
    """
    if len(data) < 8 or data[0] != 0xFF or data[1] != 0x81:
        raise InvalidResponseError(f"Not a PIPE DATA NACK: {data[:8].hex()}")
    err = data[2]
    highest_seen = data[3]
    ack_mask = int(struct.unpack("<I", data[4:8])[0])
    return err, highest_seen, ack_mask


def unpack_ack_ranges(highest_seen: int, ack_mask: int, window_base: int) -> set[int]:
    """Expand a QUIC-style ACK into absolute acked chunk indexes.

    ``highest_seen`` is a rolling mod-256 seq; it is resolved against the sender's
    ``window_base`` (lowest unacked absolute index). Because the in-flight range is
    <= 32 « 256, the resolution is unambiguous — including when the ACK is stale
    (its highest_seen sits just below window_base after a superseding ACK already
    advanced the window).

    ``ack_mask`` bit i (LSB first) marks chunk ``highest_seen - 1 - i`` as received.

    Args:
        highest_seen: Highest received seq (mod 256), implicitly acked.
        ack_mask: 32-bit selective-ack bitmask.
        window_base: Sender's lowest unacked absolute chunk index.

    Returns:
        Set of absolute chunk indexes the ACK reports as received.
    """
    base_mod = window_base % 256
    delta = (highest_seen - base_mod) % 256
    if delta > 128:  # highest_seen is behind window_base (stale / fully contiguous)
        delta -= 256
    h_abs = window_base + delta

    acked: set[int] = set()
    if h_abs >= 0:
        acked.add(h_abs)
    for i in range(32):
        if ack_mask & (1 << i):
            idx = h_abs - 1 - i
            if idx >= 0:
                acked.add(idx)
    return acked


def classify_pipe_frame(data: bytes) -> str:
    """Classify an inbound frame during a pipe transfer by length + opcode.

    Returns one of PIPE_FRAME_ACK / PIPE_FRAME_NACK / PIPE_FRAME_END_ACK /
    PIPE_FRAME_END_NACK / PIPE_FRAME_OTHER. The more-specific (longer) ACK/NACK
    forms are checked before the 2-byte END forms.

    Note: pipe reads MUST use this rather than ``check_response_type`` — the
    device→host NACK opcode 0xFF81 is not a member of ``CommandCode`` and would
    raise there.
    """
    if len(data) >= 7 and data[0] == 0x00 and data[1] == 0x81:
        return PIPE_FRAME_ACK
    if len(data) >= 8 and data[0] == 0xFF and data[1] == 0x81:
        return PIPE_FRAME_NACK
    if len(data) >= 2 and data[0] == 0x00 and data[1] == 0x82:
        return PIPE_FRAME_END_ACK
    if len(data) >= 2 and data[0] == 0xFF and data[1] == 0x82:
        return PIPE_FRAME_END_NACK
    return PIPE_FRAME_OTHER


# ─── NFC_ENDPOINT (0x0083) responses ───────────────────────────────────────

# Status byte in the {0x00, 0x83, status} OK frame.
NFC_STATUS_WRITE_OK = 0x81  # Inline write committed, or chunked write end committed
NFC_STATUS_CHUNK_ACK = 0x82  # Chunk-stage ACK (chunk start accepted, chunk data accepted)

# Error codes carried in the {0xFF, 0x83, 0xFF, err} error frame. Error frames
# are always sent plaintext by firmware, even over an encrypted connection.
NFC_ERROR_MESSAGES: dict[int, str] = {
    1: "NFC write failed: malformed command",
    2: "NFC write failed: read failed",
    3: "NFC write failed: write failed (NFC disabled in config, IC error, or record too large for the NFC EEPROM)",
    4: "NFC write failed: unknown sub-command",
    5: "NFC write failed: invalid record type",
    6: "NFC write failed: invalid length",
    7: "NFC write failed: no active chunk session",
    8: "NFC write failed: chunk overflow",
    9: "NFC write failed: length mismatch at end",
}


def validate_nfc_response(data: bytes, expected_status: int) -> None:
    """Validate an NFC_ENDPOINT (0x0083) response frame.

    Unlike ``validate_ack_response``, this distinguishes the two OK statuses
    (0x81 write-committed vs. 0x82 chunk-stage ACK) and decodes the firmware's
    dedicated NFC error frame.

    Args:
        data: Decrypted response bytes (``cmd(2) + payload``).
        expected_status: NFC_STATUS_WRITE_OK or NFC_STATUS_CHUNK_ACK, whichever
            the caller's request should produce.

    Raises:
        NfcWriteError: If the device returned ``{0xFF, 0x83, 0xFF, err}``.
        InvalidResponseError: If the frame is too short, has an unexpected
            command echo, or an OK frame with a status other than
            ``expected_status``.
    """
    if len(data) >= 4 and data[0] == 0xFF and data[1] == 0x83 and data[2] == 0xFF:
        error_code = data[3]
        message = NFC_ERROR_MESSAGES.get(error_code, f"NFC write failed: unknown error code 0x{error_code:02x}")
        raise NfcWriteError(message, error_code=error_code)

    if len(data) >= 3 and data[0] == 0x00 and data[1] == 0x83:
        status = data[2]
        if status == expected_status:
            return
        raise InvalidResponseError(
            f"NFC response status mismatch: expected 0x{expected_status:02x}, got 0x{status:02x}"
        )

    raise InvalidResponseError(f"Unexpected NFC_ENDPOINT response: {data[:4].hex()}")
