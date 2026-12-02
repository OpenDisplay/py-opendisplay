"""Third-party firmware and read-only configs (opendisplay_protocol.h § 11.7, structs 2.15)."""

from __future__ import annotations

import dataclasses
import logging

import pytest
from test_profile import FW3, _config, _display

import opendisplay
from opendisplay.exceptions import ConfigReadOnlyError, NotPermittedError
from opendisplay.models.config import ManufacturerData
from opendisplay.models.config_json import config_from_json, config_to_json
from opendisplay.models.enums import BoardManufacturer, get_manufacturer_name
from opendisplay.models.firmware import FirmwareVersion
from opendisplay.models.ident import DeviceIdent, FirmwareTarget
from opendisplay.models.panel_drive import LengthPrefixedPacket
from opendisplay.models.permissions import OPEN, Permissions, config_for_write, permissions_for
from opendisplay.models.profile import build_profile
from opendisplay.protocol import serialize_config
from opendisplay.protocol.config_serializer import serialize_manufacturer_data
from opendisplay.protocol.responses import parse_read_ident

THIRD_PARTY, READ_ONLY = 0x01, 0x02
FW2: FirmwareVersion = {**FW3, "major": 2, "minor": 27}


def _ident(target: int, proto_minor: int = 9) -> DeviceIdent:
    return parse_read_ident(bytes([0x00, 0x46, proto_minor, target, 0]) + bytes.fromhex("00a00f00000000"))


THIRD = _ident(FirmwareTarget.THIRD_PARTY)
OD = _ident(FirmwareTarget.ESP32)


def _with_flags(flags: int, **overrides):  # noqa: ANN003, ANN202
    config = _config(**overrides)
    return dataclasses.replace(config, manufacturer=dataclasses.replace(config.manufacturer, firmware_flags=flags))


# ── 0x02 byte 16 ─────────────────────────────────────────────────────────────


def test_byte_16_is_firmware_flags() -> None:
    mfr = ManufacturerData(manufacturer_id=7, board_type=0, board_revision=0, firmware_flags=0x03, reserved=b"\x11" * 5)
    data = serialize_manufacturer_data(mfr)

    assert len(data) == 22
    assert data[16] == 0x03 and data[17:22] == b"\x11" * 5
    parsed = ManufacturerData.from_bytes(data)
    assert (parsed.firmware_flags, parsed.third_party_flag, parsed.config_read_only) == (0x03, True, True)


def test_json_keeps_firmware_flags_and_web_tool_json_reads_as_zero() -> None:
    config = _with_flags(READ_ONLY)
    exported = config_to_json(config)

    assert config_from_json(exported).manufacturer.firmware_flags == READ_ONLY
    for packet in exported["packets"]:
        packet["fields"].pop("firmware_flags", None)  # JSON from the Config Builder has no such field
    assert config_from_json(exported).manufacturer.firmware_flags == 0


def test_manufacturer_ids_5_to_8_have_names() -> None:
    assert [get_manufacturer_name(i) for i in range(5, 9)] == [
        "Soldered Electronics",
        "Good Display",
        "RockBase IoT",
        "paperlesspaper",
    ]
    assert BoardManufacturer.SOL is BoardManufacturer.SOLUM  # the protocol's name for id 3


# ── the permission matrix ────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("ident", "flags", "expected"),
    [
        (THIRD, READ_ONLY, Permissions(False, True, False, False, False)),
        (THIRD, 0, Permissions(True, True, False, False, False)),
        (THIRD, THIRD_PARTY, Permissions(True, True, False, False, False)),  # firmware reports bit 0 itself
        (OD, READ_ONLY, Permissions(False, False, False, True, True)),
        (OD, 0, OPEN),
        (OD, THIRD_PARTY, OPEN),  # fw_target decides: a copied flag is ignored
        (None, 0, OPEN),  # no identity: OpenDisplay firmware (third-party must answer READ_IDENT)
    ],
)
def test_the_matrix(ident: DeviceIdent | None, flags: int, expected: Permissions) -> None:
    assert permissions_for(FW3, _with_flags(flags), ident) == expected


def test_firmware_2x_ignores_byte_16() -> None:
    assert permissions_for(FW2, _with_flags(READ_ONLY), None) == OPEN
    assert build_profile(FW2, _with_flags(READ_ONLY), None).config_read_only is False


def test_a_third_party_displays_flags_do_not_depend_on_its_version() -> None:
    """Its 0x0043 is its own: even a third-party "2.x" has firmware_flags (§ 11.2(4))."""
    assert permissions_for(FW2, _with_flags(READ_ONLY), THIRD).config_write is False


def test_the_profile_says_who_runs_the_display() -> None:
    third = build_profile(FW3, _with_flags(THIRD_PARTY | READ_ONLY), THIRD)
    assert (third.third_party, third.config_read_only, third.copied_third_party_flag) == (True, True, False)
    assert third.permissions.firmware_update is False

    copied = build_profile(FW3, _with_flags(THIRD_PARTY), OD)
    assert (copied.third_party, copied.copied_third_party_flag, copied.permissions) == (False, True, OPEN)


# ── writing a config (config_for_write) ──────────────────────────────────────

_PRESET = LengthPrefixedPacket(number=0, packet_type=0xAE, body=b"\x00" * 16)


def test_a_read_only_config_is_not_written() -> None:
    with pytest.raises(ConfigReadOnlyError):
        config_for_write(_with_flags(0), _with_flags(READ_ONLY), FW3, OD)


def test_a_third_party_display_takes_plain_packets_only(caplog: pytest.LogCaptureFixture) -> None:
    with pytest.raises(NotPermittedError, match="plain config packets only"):
        config_for_write(_with_flags(0, length_prefixed_packets=[_PRESET]), _with_flags(THIRD_PARTY), FW3, THIRD)

    with caplog.at_level(logging.WARNING):
        written = config_for_write(_with_flags(0), _with_flags(THIRD_PARTY), FW3, THIRD)
    assert "third-party firmware" in caplog.text
    assert written.manufacturer.firmware_flags == THIRD_PARTY  # byte 16 kept as read


def test_opendisplay_firmware_clears_a_copied_third_party_flag() -> None:
    """OpenDisplay firmware from 2.9 refuses a config whose 0x02 has THIRD_PARTY set."""
    written = config_for_write(_with_flags(THIRD_PARTY), _with_flags(THIRD_PARTY), FW3, OD)

    assert written.manufacturer.firmware_flags == 0


def test_setting_read_only_on_opendisplay_firmware_is_warned(caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level(logging.WARNING):
        written = config_for_write(_with_flags(READ_ONLY), _with_flags(0), FW3, OD)

    assert written.manufacturer.firmware_flags == READ_ONLY
    assert "factory reset" in caplog.text


def test_firmware_2x_writes_byte_16_as_given() -> None:
    config = _with_flags(THIRD_PARTY)
    assert config_for_write(config, None, FW2, None) is config


# ── through Device ───────────────────────────────────────────────────────────


def _version_reply(major: int, minor: int) -> bytes:
    return b"\x00\x43" + bytes([major, minor, 40]) + b"0" * 40 + b"\x02"


def _ident_reply(target: int) -> bytes:
    return bytes([0x00, 0x46, 9, target, 0]) + bytes.fromhex("00a00f00000000")


def _config_reply(config) -> bytes:  # noqa: ANN001
    blob = serialize_config(config)
    return b"\x00\x40\x00\x00" + len(blob).to_bytes(2, "little") + blob


_STORED = _with_flags(
    THIRD_PARTY | READ_ONLY,
    displays=[_display(pixel_width=16, pixel_height=4, rotation=0)],
)


async def test_a_read_only_third_party_display_refuses_writes_presets_and_updates(fake_transport) -> None:
    fake = fake_transport([_version_reply(3, 7), _ident_reply(0x80), _config_reply(_STORED)])

    async with opendisplay.connect(transport=fake) as dev:
        assert dev.profile.third_party and dev.profile.config_read_only
        fake.written.clear()
        with pytest.raises(ConfigReadOnlyError):
            await dev.config.write(_STORED)
        with pytest.raises(NotPermittedError, match="third-party"):
            dev.config.plan_migration()
        with pytest.raises(opendisplay.firmware.UpdateRefusedError, match="third-party"):
            await dev.firmware.update(b"\x00" * 64)

    assert fake.written == []  # all refused before anything was sent
