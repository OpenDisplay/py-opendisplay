"""FlashConfig preservation across binary, JSON and device config writes."""

from __future__ import annotations

import json
import logging
from dataclasses import replace
from pathlib import Path

import pytest
from test_config_json_roundtrip import _base_config, _display
from test_device_api import IDENT_V3_NO_DISPLAY, SEC_UNCLAIMED, _version

from opendisplay import connect
from opendisplay.models.config import FlashConfig
from opendisplay.models.config_json import config_from_json, config_to_json
from opendisplay.protocol.config_parser import parse_config_response
from opendisplay.protocol.config_serializer import calculate_config_crc, serialize_config, serialize_flash_config

# Pinned by Firmware_Unified D1p (10eae87), tests/presets/test_simple_config.py.
STICKY = bytes.fromhex("00 01 00 00 0e 0d 08 0a 01 00 00 00 0c 00 00 0b") + bytes(16)
E100X = bytes.fromhex("00 01 00 08 09 07 0e 10 01 00 00 00 08 00 00 0f") + bytes(16)
SD_BODIES = (
    pytest.param(STICKY, id="sticky"),
    pytest.param(E100X, id="e1001"),
    pytest.param(E100X, id="e1002"),
    pytest.param(E100X[:7] + b"\x27" + E100X[8:], id="e1003"),
    pytest.param(E100X, id="e1004"),
)
NOR = bytes.fromhex("00 00 00 01 21 22 23 ff 01 00 00 00 ff ff ff 00") + bytes(16)
# Use a different non-zero value at every offset the old JSON discarded.
SD_AND_NOR = (
    *SD_BODIES,
    pytest.param(STICKY[:16] + bytes(range(16, 32)), id="sd-nonzero-reserved"),
    pytest.param(NOR[:15] + bytes(range(15, 32)), id="nor-nonzero-tail"),
)


def _append_flash(blob: bytes, body: bytes) -> bytes:
    payload = blob[:-2] + b"\x00\x2b" + body
    return payload + calculate_config_crc(payload).to_bytes(2, "little")


def _flash_blob(body: bytes) -> bytes:
    return _append_flash(serialize_config(_base_config(displays=[_display()])), body)


@pytest.mark.parametrize("body", SD_AND_NOR)
def test_binary_round_trip(body: bytes) -> None:
    blob = _flash_blob(body)
    assert serialize_config(parse_config_response(blob)) == blob


@pytest.mark.parametrize("body", SD_AND_NOR)
def test_json_round_trip(body: bytes) -> None:
    config = parse_config_response(_flash_blob(body))
    restored = config_from_json(json.loads(json.dumps(config_to_json(config))))
    rewritten = serialize_config(restored)[-34:-2]
    assert {i: (old, new) for i, (old, new) in enumerate(zip(body, rewritten, strict=True)) if old != new} == {}


@pytest.mark.parametrize("body", SD_AND_NOR)
async def test_public_config_read_modify_write(body: bytes, fake_transport) -> None:
    def reply(blob: bytes) -> bytes:
        return b"\x00\x40\x00\x00" + len(blob).to_bytes(2, "little") + blob

    base = _base_config(displays=[_display()])
    original = _append_flash(serialize_config(base), body)
    base.power.tx_power = 4
    updated = _append_flash(serialize_config(base), body)
    version = _version(3, 0)
    fake = fake_transport(
        [version, IDENT_V3_NO_DISPLAY, SEC_UNCLAIMED, reply(original), reply(original), b"\x00\x41"]
        + [version, reply(updated), IDENT_V3_NO_DISPLAY]
    )

    async with connect(transport=fake) as device:
        config = await device.config.read()
        await device.config.write(replace(config, power=replace(config.power, tx_power=4)))

    assert [frame for frame in fake.written if frame[:2] == b"\x00\x41"] == [b"\x00\x41" + updated]


FLASH_FIELDS = (
    "instance_number",
    "flash_ic_type",
    "bus_instance",
    "flags",
    "mosi_pin",
    "sck_pin",
    "cs_pin",
    "power_pin",
    "power_active",
    "power_on_delay_ms",
    "power_off_delay_ms",
    "mode",
    "miso_pin",
    "wp_pin",
    "hold_pin",
)


@pytest.mark.parametrize("body", SD_AND_NOR)
def test_config_builder_json_import_and_export(body: bytes) -> None:
    # The Config Builder exports reserved from raw config as bare, wire-order hex.
    fields = {name: hex(value) for name, value in zip(FLASH_FIELDS, body[:15], strict=True)}
    fields["reserved"] = body[15:].hex().upper()
    exported = config_to_json(_base_config(displays=[_display()]))
    exported["packets"].append({"id": "43", "name": "flash_config", "fields": fields})
    exported["exported_by"] = "OpenDisplay Toolbox"

    config = config_from_json(exported)
    assert serialize_flash_config(config.flash_configs[0]) == body
    out = config_to_json(config)["packets"][-1]["fields"]
    # The Config Builder serializes schema fields only. Its parseValueToBytes strips
    # non-hex characters (including the x in a 0x prefix), then reads two digits at a time.
    digits = "".join(c for c in out["reserved"] if c in "0123456789abcdefABCDEF")
    opaque = bytes(int(digits[i : i + 2], 16) for i in range(0, len(digits), 2))
    rebuilt = bytes(int(out[name], 0) for name in FLASH_FIELDS) + opaque[:17].ljust(17, b"\0")
    assert rebuilt == body


@pytest.mark.parametrize("pin", [None, 0, 0xFF, 11])
def test_named_card_detect_pin_import(pin: int | None) -> None:
    prefix = STICKY[:15]
    fields = dict(zip(FLASH_FIELDS, prefix, strict=True))
    if pin is not None:
        fields["card_detect_pin"] = pin
    exported = config_to_json(_base_config(displays=[_display()]))
    exported["packets"].append({"id": "43", "name": "flash_config", "fields": fields})

    flash = config_from_json(exported).flash_configs[0]
    assert flash.card_detect_pin == (pin or 0)
    assert serialize_flash_config(flash) == prefix + bytes([pin or 0]) + bytes(16)
    if pin:
        regenerated = config_to_json(config_from_json(exported))["packets"][-1]["fields"]
        assert regenerated["card_detect_pin"] == f"0x{pin:02x}"


@pytest.mark.parametrize(
    ("pin", "expected_pin", "warns"),
    [
        pytest.param(0, 0, True, id="disagreement"),
        pytest.param(11, 11, False, id="agreement"),
        pytest.param(None, 11, False, id="blob-only"),
    ],
)
def test_card_detect_pin_with_reserved_blob(
    pin: int | None, expected_pin: int, warns: bool, caplog: pytest.LogCaptureFixture
) -> None:
    tail = bytes(range(16))
    fields = {"reserved": (b"\x0b" + tail).hex()}
    if pin is not None:
        fields["card_detect_pin"] = hex(pin)
    exported = config_to_json(_base_config(displays=[_display()]))
    exported["packets"].append({"id": "43", "name": "flash_config", "fields": fields})

    flash = config_from_json(exported).flash_configs[0]
    assert flash.card_detect_pin == expected_pin
    assert serialize_flash_config(flash)[15:] == bytes([expected_pin]) + tail
    expected_warning = (
        "opendisplay.models.config_json",
        logging.WARNING,
        "Ignoring card detect byte from flash_config reserved blob in favor of named card_detect_pin field",
    )
    assert caplog.record_tuples == ([expected_warning] if warns else [])


def test_legacy_zero_blob_with_named_card_detect_pin(caplog: pytest.LogCaptureFixture) -> None:
    exported = config_to_json(_base_config(displays=[_display()]))
    exported["packets"].append(
        {"id": "43", "name": "flash_config", "fields": {"reserved": "0x0", "card_detect_pin": "0x0b"}}
    )

    flash = config_from_json(exported).flash_configs[0]
    assert serialize_flash_config(flash)[15:] == b"\x0b" + bytes(16)
    assert not caplog.record_tuples


@pytest.mark.parametrize(("value", "expected"), [(256, 0), (-1, 255), ("0x1ff", 255)])
def test_json_masks_flash_pin_bytes(value: int | str, expected: int) -> None:
    exported = config_to_json(_base_config(displays=[_display()]))
    exported["packets"].append(
        {
            "id": "43",
            "name": "flash_config",
            "fields": dict.fromkeys(("miso_pin", "wp_pin", "hold_pin", "card_detect_pin"), value),
        }
    )

    flash = config_from_json(exported).flash_configs[0]
    assert flash.card_detect_pin == expected
    assert serialize_flash_config(flash)[12:16] == bytes([expected]) * 4


@pytest.mark.parametrize("pin", [0, 11, 255])
def test_setting_card_detect_pin_preserves_other_bytes(pin: int) -> None:
    body = STICKY[:16] + bytes(range(16))
    flash = FlashConfig.from_bytes(body)

    flash.card_detect_pin = pin

    assert flash.card_detect_pin == pin
    assert serialize_flash_config(flash) == body[:15] + bytes([pin]) + body[16:]


@pytest.mark.parametrize("pin", [-1, 256, True, False, "11", 11.0])
def test_setting_card_detect_pin_rejects_invalid_values(pin) -> None:
    flash = FlashConfig.from_bytes(STICKY)
    with pytest.raises(ValueError, match="card_detect_pin must be an integer from 0 to 255"):
        flash.card_detect_pin = pin
    assert serialize_flash_config(flash) == STICKY


def test_card_detect_can_be_set_with_short_reserved_storage() -> None:
    flash = replace(FlashConfig.from_bytes(STICKY), reserved=b"\x0c")
    assert flash.card_detect_pin == 0
    flash.card_detect_pin = 11
    assert serialize_flash_config(flash) == STICKY


def test_default_flash_reserved_round_trips_through_json() -> None:
    flash = FlashConfig(
        instance_number=0,
        flash_ic_type=0,
        bus_instance=0,
        flags=0,
        mosi_pin=0,
        sck_pin=0,
        cs_pin=0,
        power_pin=0,
        power_active=0,
        power_on_delay_ms=0,
        power_off_delay_ms=0,
        mode=0,
    )
    assert flash.reserved == b""
    config = _base_config(displays=[_display()], flash_configs=[flash])

    exported = config_to_json(config)
    fields = exported["packets"][-1]["fields"]
    assert fields["reserved"] == "0x0"
    assert "card_detect_pin" not in fields
    restored = config_from_json(json.loads(json.dumps(exported)))
    assert serialize_config(restored) == serialize_config(config)


def test_release_nor_json_and_empty_config_keep_their_output() -> None:
    # The captured release export uses "0x0" for the entire 17-byte tail.
    path = Path(__file__).parents[1] / "fixtures" / "configs" / "bg22_2x_od1f9be2.json"
    release = json.loads(path.read_text())
    assert serialize_flash_config(config_from_json(release).flash_configs[0]) == NOR
    packet = next(p for p in release["packets"] if p["id"] == "43")
    config = _base_config(displays=[_display()])
    exported = config_to_json(config)
    assert all(p["id"] != "43" for p in exported["packets"])
    blob = serialize_config(config)
    assert serialize_config(config_from_json(exported)) == blob

    exported["packets"].append(packet)
    expected = _append_flash(blob, NOR)
    assert serialize_config(config_from_json(exported)) == expected
    regenerated = config_to_json(parse_config_response(expected))
    regenerated.pop("exported_at")
    exported.pop("exported_at")
    assert regenerated == exported
