"""Named slot and fault-response vectors from the canonical protocol."""

import pytest

from opendisplay.exceptions import (
    DriveRuntimeError,
    InvalidResponseError,
    SlotStoreStartError,
)
from opendisplay.models.slots import (
    FlashSlotAvailability,
    FlashSlotRole,
    FlashSlotState,
    FlashTemperatureSource,
)
from opendisplay.models.stores import StoreRef
from opendisplay.protocol.commands import CommandCode
from opendisplay.protocol.responses import parse_drive_write_start
from opendisplay.protocol.slots import (
    build_named_store_start_body,
    parse_flash_list,
    validate_named_store_data_response,
    validate_named_store_end_response,
)
from opendisplay.protocol.stores import parse_store_slot_detail, parse_store_write_start

_REF_BYTES = bytes.fromhex("07 11 22 33 44 55 66 77 88")
_REF = StoreRef(7, _REF_BYTES[1:])


def _parse_detail(data, slot):
    return parse_store_slot_detail(bytes.fromhex("00 58 04") + _REF_BYTES + data, _REF, slot)


_HEAD = bytes.fromhex("02 FC 01 02 01 03 0A 00 0C DA 8D 35 FC D9 02 9A 14 1D")
_MEMBER = bytes.fromhex("03 F8 02 02 01 03 0A 00 0C DA 8D 35 FC D9 02 9A 14 1D")
_RESERVATION = bytes.fromhex("02 00 00 02 01 03 0A 07 00 00 00 00 FC D9 02 9A 7F 7F")


def test_named_store_start_vectors():
    digest = 0x358DDA0C
    assert build_named_store_start_body(2, 1, 3, digest) == bytes.fromhex("01 00 20 02 03 0C DA 8D 35")
    assert build_named_store_start_body(2, 1, 3, digest, uncompressed_size=48384) == bytes.fromhex(
        "01 00 21 02 03 00 BD 00 00 0C DA 8D 35"
    )
    assert build_named_store_start_body(2, 1, 3, 0) == bytes.fromhex("01 00 20 02 03 00 00 00 00")


@pytest.mark.parametrize(("mode", "passes"), [(0, 3), (1, 1), (1, 9)])
def test_start_rejects_out_of_range_mode_and_passes(mode, passes):
    with pytest.raises(ValueError):
        build_named_store_start_body(2, mode, passes, 0)


@pytest.mark.parametrize("frame", ["00 85 01 03 7F 00", "00 85 01 03 1D", "00 85 01 02 7F", "FF 85 0B 02"])
def test_invalid_marked_start_reply(frame):
    reply = bytes.fromhex("00 58 08") + _REF_BYTES + bytes([2]) + bytes.fromhex(frame)
    with pytest.raises(InvalidResponseError):
        parse_store_write_start(reply, _REF, 2, CommandCode.DRIVE_WRITE_START, build_named_store_start_body(2, 1, 3, 0))


def test_standalone_drive_refusals():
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
    ],
)
def test_named_transfer_requires_exact_ack_at_each_stage(validate, valid, invalid):
    validate(bytes.fromhex(valid))
    with pytest.raises(InvalidResponseError):
        validate(bytes.fromhex(invalid))


def test_list_and_detail_member_vectors():
    records = parse_flash_list(bytes.fromhex("00 48 03 02 FC 0C DA 8D 35 03 F8 00 00 00 00 04 F8 00 00 00 00"))
    assert [(item.state, item.digest) for item in records] == [
        (FlashSlotState.VALID, 0x358DDA0C),
        (FlashSlotState.MEMBER, None),
        (FlashSlotState.MEMBER, None),
    ]
    assert records[1].state is FlashSlotState.MEMBER
    head = _parse_detail(_HEAD, 2)
    member = _parse_detail(_MEMBER, 3)
    assert (head.role, member.role) == (FlashSlotRole.HEAD, FlashSlotRole.MEMBER)
    assert (head.head, member.head, member.index) == (2, 2, 3)
    assert (head.mode, head.passes, head.scheme) == (1, 3, 0x0A)
    assert head.digest == member.digest == 0x358DDA0C
    assert head.fingerprint == member.fingerprint == 0x9A02D9FC
    assert (head.sensor_min_c, head.sensor_max_c) == (20, 29)
    assert head.temperature_source is FlashTemperatureSource.FRESH


def test_reservation_and_signed_bounds_detail():
    reservation = _parse_detail(_RESERVATION, 2)
    assert reservation.role is FlashSlotRole.UNGROUPED
    assert reservation.state is FlashSlotState.BAD
    assert reservation.availability is FlashSlotAvailability.SD_RESERVATION
    assert reservation.digest == 0
    assert reservation.fingerprint == 0x9A02D9FC
    assert reservation.sensor_min_c is None and reservation.sensor_max_c is None
    cold = _parse_detail(_HEAD[:2] + bytes([0x41]) + _HEAD[3:16] + bytes([0x80, 0xFF]), 2)
    assert (cold.sensor_min_c, cold.sensor_max_c) == (-128, -1)
    assert cold.temperature_source is FlashTemperatureSource.UNKNOWN_OR_STALE


@pytest.mark.parametrize(
    "response",
    [
        _HEAD + b"\x00",
        _HEAD[:-1],
        _MEMBER,
        _HEAD[:2] + bytes([3]) + _HEAD[3:],
        _HEAD[:2] + bytes([5]) + _HEAD[3:],
        _HEAD[:-2] + bytes([0x7F, 0x7E]),
        _HEAD[:-2] + bytes([0x7E, 0x7F]),
        _HEAD[:-2] + bytes([0x01, 0xFF]),
        _HEAD[:7] + bytes([9]) + _HEAD[8:],
        _HEAD[:4] + bytes([0]) + _HEAD[5:],
        _HEAD[:5] + bytes([1]) + _HEAD[6:],
        _HEAD[:3] + bytes([1]) + _HEAD[4:],
        _HEAD[:1] + bytes([0xFE]) + _HEAD[2:],
        _HEAD[:2] + bytes([2]) + _HEAD[3:],
    ],
)
def test_invalid_detail(response):
    with pytest.raises(InvalidResponseError):
        _parse_detail(response, 2)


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
        build_named_store_start_body(2, 1, 3, digest, uncompressed_size=size)
