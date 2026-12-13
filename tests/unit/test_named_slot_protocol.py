"""Named slot and fault-response vectors from the canonical protocol."""

import pytest

from opendisplay.exceptions import (
    DriveRuntimeError,
    FlashNamedPreloadError,
    FlashNamedPreloadReason,
    InvalidResponseError,
    NamedStoreCommitError,
    NamedStoreStartError,
    ProtocolError,
    SlotStoreStartError,
)
from opendisplay.models.slots import (
    FlashSlotAvailability,
    FlashSlotRole,
    FlashSlotState,
    FlashStoreDiagnostic,
    FlashStoreStatus,
    FlashTemperatureSource,
)
from opendisplay.protocol.responses import parse_drive_write_start
from opendisplay.protocol.slots import (
    build_flash_named_preload_command,
    build_flash_reinitialize_confirm_command,
    build_flash_reinitialize_prepare_command,
    build_flash_slot_detail_command,
    build_named_store_start_command,
    parse_flash_list,
    parse_flash_reinitialize_prepare_response,
    parse_flash_slot_detail,
    parse_flash_store_diagnostic,
    validate_flash_named_preload_response,
    validate_flash_reinitialize_confirm_response,
    validate_named_store_completion,
    validate_named_store_data_response,
    validate_named_store_end_response,
    validate_named_store_start_response,
)

_HEAD = bytes.fromhex("00 4E 02 FC 01 02 01 03 0A 00 0C DA 8D 35 FC D9 02 9A 14 1D")
_MEMBER = bytes.fromhex("00 4E 03 F8 02 02 01 03 0A 00 0C DA 8D 35 FC D9 02 9A 14 1D")
_RESERVATION = bytes.fromhex("00 4E 02 00 00 02 01 03 0A 07 00 00 00 00 FC D9 02 9A 7F 7F")


def test_preload_wire_vectors():
    assert build_flash_named_preload_command(2, 1) == bytes.fromhex("00 4A 02 01")
    assert build_flash_named_preload_command(2, 1, restart=True) == bytes.fromhex("00 4A 02 01 01")
    validate_flash_named_preload_response(bytes.fromhex("00 4A 02 01 03"), 2, 1, 3)
    validate_flash_named_preload_response(bytes.fromhex("00 4A 02 01 03 01"), 2, 1, 3, restart=True)


@pytest.mark.parametrize("frame", ["00 4A 02", "00 4A 03 01 03", "00 4A 02 01 02", "00 4A 02 01 03 01"])
def test_preload_rejects_legacy_or_mismatched_ack(frame):
    with pytest.raises(InvalidResponseError):
        validate_flash_named_preload_response(bytes.fromhex(frame), 2, 1, 3)
    with pytest.raises(InvalidResponseError):
        validate_flash_named_preload_response(bytes.fromhex("00 4A 02 01 03"), 2, 1, 3, restart=True)


@pytest.mark.parametrize("restart", [False, True])
@pytest.mark.parametrize("reason", list(FlashNamedPreloadReason))
def test_named_refusal_keeps_reason_and_echo(restart, reason):
    with pytest.raises(
        FlashNamedPreloadError, match="refused PRELOAD for multi-pass image storage at slot 2 in mode 1"
    ) as exc:
        validate_flash_named_preload_response(bytes([0xFF, 0x4A, 2, 1, reason]), 2, 1, 3, restart=restart)
    assert (exc.value.slot, exc.value.mode, exc.value.reason) == (2, 1, reason)


@pytest.mark.parametrize("frame", ["FF 4A 03 01 01", "FF 4A 02 01", "FF 4A 02 01 00", "FF 4A 02 01 01 00"])
def test_invalid_preload_refusal_has_no_typed_reason(frame):
    with pytest.raises(InvalidResponseError):
        validate_flash_named_preload_response(bytes.fromhex(frame), 2, 1, 3)


def test_bare_preload_refusal_has_no_typed_reason():
    with pytest.raises(ProtocolError) as exc:
        validate_flash_named_preload_response(bytes.fromhex("FF 4A"), 2, 1, 3)
    assert not isinstance(exc.value, FlashNamedPreloadError)


def test_named_store_start_vectors():
    digest = 0x358DDA0C
    assert build_named_store_start_command(2, 1, 3, digest) == bytes.fromhex("00 85 01 00 20 02 03 0C DA 8D 35")
    assert build_named_store_start_command(2, 1, 3, digest, uncompressed_size=48384) == bytes.fromhex(
        "00 85 01 00 21 02 03 00 BD 00 00 0C DA 8D 35"
    )
    assert build_named_store_start_command(2, 1, 3, 0) == bytes.fromhex("00 85 01 00 20 02 03 00 00 00 00")
    validate_named_store_start_response(bytes.fromhex("00 85 01 03 7F"), 1, 3)


@pytest.mark.parametrize(("mode", "passes"), [(0, 3), (1, 1), (1, 9)])
def test_start_rejects_out_of_range_mode_and_passes(mode, passes):
    with pytest.raises(ValueError):
        build_named_store_start_command(2, mode, passes, 0)


@pytest.mark.parametrize("frame", ["00 85 01 03 7F 00", "00 85 01 03 1D", "00 85 01 02 7F", "FF 85 0B 02"])
def test_invalid_marked_start_reply(frame):
    with pytest.raises(InvalidResponseError):
        validate_named_store_start_response(bytes.fromhex(frame), 1, 3)


def test_marked_start_and_live_refusals():
    with pytest.raises(
        NamedStoreStartError, match="refused START for multi-pass image storage in mode 1 with 0x0b"
    ) as exc:
        validate_named_store_start_response(bytes.fromhex("FF 85 0B 01"), 1, 3)
    assert (exc.value.code, exc.value.mode) == (0x0B, 1)
    with pytest.raises(SlotStoreStartError):
        parse_drive_write_start(bytes.fromhex("FF 85 0B 01"))
    with pytest.raises(DriveRuntimeError) as runtime:
        parse_drive_write_start(bytes.fromhex("FF 85 0C 04"))
    assert runtime.value.mode == 4


@pytest.mark.parametrize(
    ("validate", "valid", "invalid"),
    [
        (validate_named_store_data_response, "00 71", "00 72"),
        (validate_named_store_end_response, "00 72", "00 72 00 73"),
        (validate_named_store_completion, "00 73", "00 73 00"),
    ],
)
def test_named_transfer_requires_exact_ack_at_each_stage(validate, valid, invalid):
    validate(bytes.fromhex(valid))
    with pytest.raises(InvalidResponseError):
        validate(bytes.fromhex(invalid))


@pytest.mark.parametrize("frame", ["00 74", "FF 72"])
def test_late_store_fault_signals_commit_error(frame):
    with pytest.raises(NamedStoreCommitError):
        validate_named_store_completion(bytes.fromhex(frame))


def test_list_and_detail_member_vectors():
    records = parse_flash_list(bytes.fromhex("00 48 03 02 FC 0C DA 8D 35 03 F8 00 00 00 00 04 F8 00 00 00 00"))
    assert [(item.state, item.digest) for item in records] == [
        (FlashSlotState.VALID, 0x358DDA0C),
        (FlashSlotState.MEMBER, None),
        (FlashSlotState.MEMBER, None),
    ]
    assert records[1].state is FlashSlotState.MEMBER
    assert build_flash_slot_detail_command(2) == bytes.fromhex("00 4E 02")
    head = parse_flash_slot_detail(_HEAD, 2)
    member = parse_flash_slot_detail(_MEMBER, 3)
    assert (head.role, member.role) == (FlashSlotRole.HEAD, FlashSlotRole.MEMBER)
    assert (head.head, member.head, member.index) == (2, 2, 3)
    assert (head.mode, head.passes, head.scheme) == (1, 3, 0x0A)
    assert head.digest == member.digest == 0x358DDA0C
    assert head.fingerprint == member.fingerprint == 0x9A02D9FC
    assert (head.sensor_min_c, head.sensor_max_c) == (20, 29)
    assert head.temperature_source is FlashTemperatureSource.FRESH


def test_reservation_and_signed_bounds_detail():
    reservation = parse_flash_slot_detail(_RESERVATION, 2)
    assert reservation.role is FlashSlotRole.UNGROUPED
    assert reservation.state is FlashSlotState.BAD
    assert reservation.availability is FlashSlotAvailability.SD_RESERVATION
    assert reservation.digest == 0
    assert reservation.fingerprint == 0x9A02D9FC
    assert reservation.sensor_min_c is None and reservation.sensor_max_c is None
    cold = parse_flash_slot_detail(_HEAD[:4] + bytes([0x41]) + _HEAD[5:18] + bytes([0x80, 0xFF]), 2)
    assert (cold.sensor_min_c, cold.sensor_max_c) == (-128, -1)
    assert cold.temperature_source is FlashTemperatureSource.UNKNOWN_OR_STALE


@pytest.mark.parametrize(
    "response",
    [
        _HEAD + b"\x00",
        _HEAD[:-1],
        _MEMBER,
        _HEAD[:4] + bytes([3]) + _HEAD[5:],
        _HEAD[:4] + bytes([5]) + _HEAD[5:],
        _HEAD[:-2] + bytes([0x7F, 0x7E]),
        _HEAD[:-2] + bytes([0x7E, 0x7F]),
        _HEAD[:-2] + bytes([0x01, 0xFF]),
        _HEAD[:9] + bytes([9]) + _HEAD[10:],
        _HEAD[:6] + bytes([0]) + _HEAD[7:],
        _HEAD[:7] + bytes([1]) + _HEAD[8:],
        _HEAD[:5] + bytes([1]) + _HEAD[6:],
        _HEAD[:3] + bytes([0xFE]) + _HEAD[4:],
        _HEAD[:4] + bytes([2]) + _HEAD[5:],
    ],
)
def test_invalid_detail(response):
    with pytest.raises(InvalidResponseError):
        parse_flash_slot_detail(response, 2)


def test_diagnostic_and_reinitialize_vectors():
    assert build_flash_slot_detail_command() == bytes.fromhex("00 4E FF")
    diagnostic = parse_flash_store_diagnostic(bytes.fromhex("00 4E FF 02 E4"))
    assert diagnostic == FlashStoreDiagnostic(FlashStoreStatus.MAP_ONLY_CHANGE, 0xE4)
    assert build_flash_reinitialize_prepare_command(diagnostic) == bytes.fromhex("00 4F 00 02 E4")
    token = parse_flash_reinitialize_prepare_response(bytes.fromhex("00 4F 00 11 22 33 44 55 66 77 88"))
    assert build_flash_reinitialize_confirm_command(token) == bytes.fromhex("00 4F 01 11 22 33 44 55 66 77 88")
    validate_flash_reinitialize_confirm_response(bytes.fromhex("00 4F 01"))
    with pytest.raises(ProtocolError):
        validate_flash_reinitialize_confirm_response(bytes.fromhex("FF 4F"))
    with pytest.raises(ValueError):
        build_flash_reinitialize_prepare_command(FlashStoreDiagnostic(FlashStoreStatus.RECOVERY_BLOCKED, 1))
    with pytest.raises(ValueError):
        build_flash_reinitialize_confirm_command(token[:-1])


@pytest.mark.parametrize(
    "response", ["00 4E FF", "00 4E 00 00 00", "00 4E FF 09 00", "00 4E FF 00 01", "00 4E FF 04 00", "00 4E FF 08 FF"]
)
def test_invalid_diagnostic(response):
    with pytest.raises(InvalidResponseError):
        parse_flash_store_diagnostic(bytes.fromhex(response))


@pytest.mark.parametrize(
    ("digest", "size", "message"),
    [
        (-1, None, "digest must fit"),
        (0x100000000, None, "digest must fit"),
        (0, 0, "size must fit"),
        (0, 0x100000000, "size must fit"),
    ],
)
def test_start_rejects_fields_outside_the_wire_range(digest, size, message):
    with pytest.raises(ValueError, match=message):
        build_named_store_start_command(2, 1, 3, digest, uncompressed_size=size)
