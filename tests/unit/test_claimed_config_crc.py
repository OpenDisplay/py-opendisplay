"""Configs as a claimed display sends them: K_dev in 0x27 under the CRC of the stored form (§ 10.2)."""

import json
import zlib
from dataclasses import replace
from pathlib import Path

import pytest
from epaper_dithering import DitherMode
from PIL import Image
from test_qualified_store_upload import (
    _DATA_END_COMPLETE,
    _DIRECTORY,
    _FLAGS,
    _H,
    _IDENT,
    _info,
    _prepared_named,
    _qualified_detail,
    _ref,
    _sealed,
    _setup,
    _start_ack,
)

from opendisplay import ConfigParseError, OpenDisplayDevice, OpenDisplayTimeoutError
from opendisplay.device.named_store import parse_named_store_config
from opendisplay.encoding.multipass import SCHEME_BWRY16
from opendisplay.models.config import SecurityConfig
from opendisplay.models.stores import StoreFlag
from opendisplay.protocol import serialize_config
from opendisplay.protocol.actions import edit_action_table_config, parse_action_table
from opendisplay.protocol.config_crc import config_crc_needs_uid
from opendisplay.protocol.config_parser import iter_config_packets
from opendisplay.protocol.config_serializer import calculate_config_crc
from opendisplay.sec2.kdf import k_v1_at_rest

_VECTORS = json.loads((Path(__file__).parents[1] / "fixtures" / "sec2_vectors.json").read_text())
_FROM_FIRMWARE = [row for row in _VECTORS["V11_config_at_rest"] if "read_image_frame" in row]
# One vector shows that firmware sends a CRC that does not even match the stored form.
_BAD_CRC = [row for row in _FROM_FIRMWARE if row.get("stored", "").endswith("a55a")]
_GOOD_CRC = [row for row in _FROM_FIRMWARE if row not in _BAD_CRC]
_CLAIMED = [row for row in _GOOD_CRC if row["case"].startswith("claimed")]
_K_DEV = bytes(range(16))
_UID = bytes.fromhex("0011223344556677")
_TIMER = bytes.fromhex("0a 08 01 00 01 01 05 00 00 00")
_TIMER_TABLE = b"\x00\xb2" + len(_TIMER).to_bytes(2, "little") + _TIMER
_ACTION_INFO, _READ, _SEC_STATUS = b"\x00\x4c", b"\x00\x40", b"\x00\x54"
_MODE = dict(mode=1, passes=3, scheme=SCHEME_BWRY16)


def _image(row: dict[str, str]) -> bytes:
    """The config in a vector's reply: behind status, opcode, chunk number and length."""
    return _H(row["read_image_frame"])[6:]


def _flip(raw: bytes, offset: int) -> bytes:
    damaged = bytearray(raw)
    damaged[offset] ^= 0x10
    return bytes(damaged)


def _status(uid: bytes = _UID) -> bytes:
    """SEC_STATUS of a claimed display."""
    reply = bytes([0x00, 0x54, 0x02, 0x01, 0x00, 0x00, 0x00]) + uid + bytes([0x10, 0x0E, 0x00, 0x00])
    assert len(reply) == 19
    return reply


def _as_sent(raw: bytes, *, legacy: bool = False) -> bytes:
    """``raw``, whose 0x27 holds K_dev, under the CRC that the display computed over its stored form."""
    offset, stored = 3, bytearray(raw)
    for packet_type, packet in iter_config_packets(raw[3:-2]):
        if packet_type == 0x27:
            assert packet[3:19] == _K_DEV
            stored[offset + 3 : offset + 19] = k_v1_at_rest(_K_DEV, _UID, legacy_unrotated=legacy)
            stored[offset + 23] = 0x02
        offset += len(packet)
    sent = raw[:-2] + calculate_config_crc(bytes(stored[:-2])).to_bytes(2, "little")
    assert sent != raw
    return sent


def _reply(raw: bytes) -> bytes:
    return b"\x00\x40\x00\x00" + len(raw).to_bytes(2, "little") + raw


def test_the_vectors_cover_claimed_displays() -> None:
    assert (len(_CLAIMED), len(_BAD_CRC)) == (7, 1)
    assert all(config_crc_needs_uid(_image(row)) for row in _CLAIMED)


@pytest.mark.parametrize("row", _GOOD_CRC, ids=lambda row: row["case"])
def test_an_undamaged_config_from_firmware_can_be_edited(row: dict[str, str]) -> None:
    raw, uid = _image(row), _H(row.get("uid", _UID.hex()))
    assert edit_action_table_config(raw, lambda _: None, uid=uid) == raw

    updated = edit_action_table_config(raw, lambda _: parse_action_table(_TIMER), uid=uid)
    assert updated[3:-2] == raw[3:-2] + _TIMER_TABLE  # with K_dev, which firmware takes back as unchanged
    assert int.from_bytes(updated[-2:], "little") == calculate_config_crc(updated[:-2])


@pytest.mark.parametrize("row", _CLAIMED, ids=lambda row: row["case"])
def test_damage_is_still_found_in_a_claimed_config(row: dict[str, str]) -> None:
    raw, uid = _image(row), _H(row.get("uid", _UID.hex()))
    for offset in range(2, len(raw)):
        with pytest.raises(ConfigParseError):
            edit_action_table_config(_flip(raw, offset), lambda _: None, uid=uid)
    for unknown in (None, bytes(8)):  # not told, or another display's
        with pytest.raises(ConfigParseError, match="does not match its CRC"):
            edit_action_table_config(raw, lambda _: None, uid=unknown)


def test_a_config_that_is_stored_with_a_wrong_crc_is_refused() -> None:
    with pytest.raises(ConfigParseError, match="does not match its CRC"):
        edit_action_table_config(_image(_BAD_CRC[0]), lambda _: None, uid=_UID)


async def test_actions_can_be_set_on_a_claimed_display(fake_transport) -> None:
    raw = _image(_CLAIMED[0])
    updated = edit_action_table_config(raw, lambda _: parse_action_table(_TIMER), uid=_UID)
    info = _ACTION_INFO + bytes(8)
    fake = fake_transport([info, _reply(raw), _status(), b"\x00\x41", info])
    async with OpenDisplayDevice(transport=fake, auto_interrogate=False) as device:
        await device.write_action_table(parse_action_table(_TIMER))
    assert fake.written == [_ACTION_INFO, _READ, _SEC_STATUS, b"\x00\x41" + updated, _ACTION_INFO]


@pytest.mark.parametrize("answer", [_status(bytes(8)), OpenDisplayTimeoutError("silent")])
async def test_nothing_is_written_when_the_uid_does_not_explain_the_crc(fake_transport, answer) -> None:
    fake = fake_transport([_ACTION_INFO + bytes(8), _reply(_image(_CLAIMED[0])), answer])
    async with OpenDisplayDevice(transport=fake, auto_interrogate=False) as device:
        with pytest.raises(ConfigParseError, match="does not match its CRC"):
            await device.write_action_table(parse_action_table(_TIMER))
    assert fake.written == [_ACTION_INFO, _READ, _SEC_STATUS]


async def test_a_repeated_config_frame_ahead_of_the_uid_does_not_look_like_damage(fake_transport) -> None:
    raw, info = _image(_CLAIMED[0]), _ACTION_INFO + bytes(8)
    fake = fake_transport([info, _reply(raw), _reply(raw), _status(), b"\x00\x41", info])
    async with OpenDisplayDevice(transport=fake, auto_interrogate=False) as device:
        await device.write_action_table(parse_action_table(_TIMER))
    assert [frame[:2] for frame in fake.written] == [_ACTION_INFO, _READ, _SEC_STATUS, b"\x00\x41", _ACTION_INFO]


_SYSTEM = b"\x00\x01" + bytes(range(22))
_SECURITY_TAIL = _H("10 0e 00 ff") + bytes(43)
_AS_READ = b"\x00\x27\x01" + _K_DEV + _SECURITY_TAIL
_BEFORE_CLAIM = b"\x00\x27\x00" + bytes(16) + _SECURITY_TAIL


def _old_crc(data: bytes) -> bytes:
    return (zlib.crc32(data) & 0xFFFF).to_bytes(2, "little")


def _inserted(reset_pin: int) -> bytes:
    """The 0x27 that a claim adds to a config without one."""
    return b"\x00\x27\x01" + _K_DEV + bytes([0, 0, 0, reset_pin]) + bytes(43)


@pytest.mark.parametrize(
    ("before_claim", "as_read"),
    [(b"", _inserted(0xFF)), (b"", _inserted(0)), (_BEFORE_CLAIM, _AS_READ)],
    ids=["0x27 inserted", "0x27 inserted, pin 0", "0x27 filled in"],
)
def test_a_claim_does_not_make_a_config_with_the_old_crc_look_damaged(before_claim: bytes, as_read: bytes) -> None:
    head = b"\x00\x00\x01" + _SYSTEM
    raw = head + as_read + _old_crc(head + before_claim)
    assert not config_crc_needs_uid(raw)
    assert edit_action_table_config(raw, lambda _: None) == raw
    with pytest.raises(ConfigParseError, match="does not match its CRC"):
        edit_action_table_config(_flip(raw, 10), lambda _: None, uid=_UID)
    for offset in range(len(head) + 19, len(raw)):  # everything behind the key, which firmware checks itself
        with pytest.raises(ConfigParseError, match="does not match its CRC"):
            edit_action_table_config(_flip(raw, offset), lambda _: None, uid=_UID)


def test_a_config_read_before_the_claim_reached_storage_is_accepted() -> None:
    head = b"\x00\x00\x01" + _SYSTEM
    raw = head + _AS_READ + calculate_config_crc(head + _BEFORE_CLAIM).to_bytes(2, "little")
    assert edit_action_table_config(raw, lambda _: None) == raw


def test_damage_in_the_key_of_a_second_security_packet_is_found() -> None:
    raw = b"\x00\x00\x01" + _AS_READ + _AS_READ
    raw = _as_sent(raw + calculate_config_crc(raw).to_bytes(2, "little"))
    assert edit_action_table_config(raw, lambda _: None, uid=_UID) == raw
    with pytest.raises(ConfigParseError, match="does not match its CRC"):
        edit_action_table_config(_flip(raw, 3 + len(_AS_READ) + 5), lambda _: None, uid=_UID)


def _claimed_named(*, legacy: bool = False) -> tuple[bytes, bytes]:
    config, frames = _prepared_named()
    security = SecurityConfig(
        encryption_enabled=1,
        encryption_key=_K_DEV,
        session_timeout_seconds=3600,
        flags=0,
        reset_pin=0xFF,
        reserved=bytes(43),
    )
    return _as_sent(serialize_config(replace(config, security_config=security)), legacy=legacy), frames


def test_a_key_kept_from_2_x_needs_no_uid() -> None:
    raw, _ = _claimed_named(legacy=True)
    assert not config_crc_needs_uid(raw)
    assert parse_named_store_config(raw).security_config.encryption_key == _K_DEV


def test_a_damaged_claimed_config_is_refused_for_multi_pass_storage() -> None:
    raw, _ = _claimed_named()
    assert parse_named_store_config(raw, _UID).security_config.encryption_key == _K_DEV
    for damaged, uid in ((_flip(raw, -1), _UID), (raw, None), (raw, bytes(8))):
        with pytest.raises(ConfigParseError, match="valid CRC"):
            parse_named_store_config(damaged, uid)


@pytest.mark.parametrize("render", [False, True])
async def test_multi_pass_images_can_be_stored_on_a_claimed_display(render: bool) -> None:
    raw, frames = _claimed_named()
    info = _info(flags=_FLAGS | StoreFlag.WRITE_NAMED)
    device, ble = _setup(info=info)
    config_reply = _H("00 40 00 00") + len(raw).to_bytes(2, "little") + raw
    committed = _qualified_detail(1, state=0xFC, role=1, status=0, digest=zlib.crc32(frames), **_MODE)
    before = [_DIRECTORY, info, info, config_reply]
    after = [
        *([config_reply] if render else []),
        *(_qualified_detail(slot) for slot in (1, 2, 3)),
        _start_ack(_H("00 85"), _H("01 03 7f")),
        *_DATA_END_COMPLETE,
        committed,
    ]
    sealed = _sealed(*before, *after)
    # SEC_STATUS is answered in the clear, between the two sealed parts.
    ble.read_response.side_effect = [_IDENT, *sealed[: len(before)], _status(), *sealed[len(before) :]]
    async with device:
        ref = await _ref(device)
        if render:
            image = Image.new("RGB", (8, 2))
            result = await device.stores.store_drive_image(
                ref, 1, image, mode="colour16", dither_mode=DitherMode.NONE, compress=False
            )
            assert result.detail.digest == zlib.crc32(frames)
        else:
            detail = await device.stores.write_named(ref, 1, frames, **_MODE)
            assert detail.digest == zlib.crc32(frames)
