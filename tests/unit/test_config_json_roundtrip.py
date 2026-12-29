"""Round-trip tests for config JSON export/import (M7).

Real hardware pins and reserved-blob fields (ADC thresholds, power_off flags)
must survive a binary -> JSON -> binary round-trip instead of being zeroed.
"""

from __future__ import annotations

import dataclasses
import json
import logging
from dataclasses import replace
from pathlib import Path

import pytest
from test_device_upload_flow import _FakeConnection

from opendisplay import OpenDisplayDevice
from opendisplay.models.config import (
    BinaryInputs,
    DisplayConfig,
    FlashConfig,
    GlobalConfig,
    ManufacturerData,
    PowerOption,
    SecurityConfig,
    SystemConfig,
    TouchController,
)
from opendisplay.models.config_json import config_from_json, config_to_json
from opendisplay.protocol.config_parser import _parse_power_option, parse_config_response
from opendisplay.protocol.config_serializer import (
    calculate_config_crc,
    serialize_config,
    serialize_power_option,
    serialize_system_config,
)

# SystemConfig packet bodies from Firmware_Unified/presets/generated/simple_config_presets.json.
_E1003_SYSTEM = bytes.fromhex("02000100ff27260b150e000000000000000000000000")
_E1001_SYSTEM = bytes.fromhex("02000101ff100e000000000000000000000000000000")
# Exercise both unused markers, an active last slot, and a nonzero reserved tail.
_SPARSE_SYSTEM = bytes.fromhex("02000100ff27ff150000000005840001020304050000")
# Firmware ignores bit 7 when that slot is unused. The library must still preserve it.
_UNUSED_SLOT_MASK_SYSTEM = bytes.fromhex("02000100ff2700000000000000800000000000000000")


@pytest.fixture(
    params=[_E1003_SYSTEM, _E1001_SYSTEM, _SPARSE_SYSTEM, _UNUSED_SLOT_MASK_SYSTEM],
    ids=["E1003", "E1001", "sparse", "unused-slot-mask"],
)
def hold_pins_payload(request: pytest.FixtureRequest) -> bytes:
    return request.param


def _base_config(**overrides) -> GlobalConfig:
    power = overrides.pop("power", None) or PowerOption(
        power_mode=0,
        battery_capacity_mah=b"\x00\x00\x00",
        sleep_timeout_ms=0,
        tx_power=0,
        sleep_flags=0,
        battery_sense_pin=0xFF,
        battery_sense_enable_pin=0xFF,
        battery_sense_flags=0,
        capacity_estimator=0,
        voltage_scaling_factor=0,
        deep_sleep_current_ua=0,
        deep_sleep_time_seconds=0,
        charge_enable_pin=0xFF,
        charge_state_pin=0xFF,
        charger_flags=0,
        min_wake_time_seconds=0,
        screen_timeout_seconds=0,
        reserved=b"\x00" * 4,
    )
    return GlobalConfig(
        system=SystemConfig(ic_type=0, communication_modes=0, device_flags=0, pwr_pin=0xFF, reserved=b"\x00" * 15),
        manufacturer=ManufacturerData(manufacturer_id=0, board_type=0, board_revision=0, reserved=b"\x00" * 6),
        power=power,
        **overrides,
    )


def _display() -> DisplayConfig:
    return DisplayConfig(
        instance_number=0,
        display_technology=0,
        panel_ic_type=1,
        pixel_width=100,
        pixel_height=100,
        active_width_mm=10,
        active_height_mm=10,
        tag_type=0,
        rotation=0,
        reset_pin=1,
        busy_pin=2,
        dc_pin=3,
        cs_pin=4,
        data_pin=5,
        partial_update_support=0,
        color_scheme=0,
        transmission_modes=0,
        clk_pin=6,
        reserved_pins=bytes([11, 12, 13, 14, 15, 16, 17]),
        full_update_mC=1234,
        frame_split=1,
        frame_scan=0x09,
        part_width=400,
        part_stride=392,
        plane_invert=1,
        pixel_pack=1,
        row_order=2,
        reserved=bytes(range(1, 5)),
    )


def _with_system_payload(payload: bytes) -> bytes:
    blob = bytearray(serialize_config(_base_config(displays=[_display()])))
    assert blob[3:5] == b"\x00\x01"
    blob[5:27] = payload
    blob[-2:] = calculate_config_crc(blob[:-2]).to_bytes(2, "little")
    return bytes(blob)


def test_system_hold_pins_binary_roundtrip(hold_pins_payload: bytes) -> None:
    blob = _with_system_payload(hold_pins_payload)

    config = parse_config_response(blob)
    assert serialize_config(config) == blob
    assert config.system == SystemConfig.from_bytes(hold_pins_payload)
    assert config.system.sleep_hold_pins == tuple(hold_pins_payload[5:13])
    assert config.system.sleep_hold_high == hold_pins_payload[13]
    assert config.system.reserved == hold_pins_payload[14:20]


def test_system_hold_pins_json_roundtrip(hold_pins_payload: bytes) -> None:
    config = parse_config_response(_with_system_payload(hold_pins_payload))
    exported = config_to_json(config)

    assert serialize_system_config(config_from_json(exported).system) == hold_pins_payload
    fields = exported["packets"][0]["fields"]
    assert fields["reserved"] == hold_pins_payload[5:20].hex()
    assert fields["sleep_hold_pins"] == list(hold_pins_payload[5:13])
    assert fields["sleep_hold_high"] == hold_pins_payload[13]


async def test_system_hold_pins_survive_device_read_modify_write(hold_pins_payload: bytes) -> None:
    blob = _with_system_payload(hold_pins_payload)
    read_reply = b"\x00\x40\x00\x00" + len(blob).to_bytes(2, "little") + blob
    connection = _FakeConnection([read_reply, b"\x00\x41"])
    device = OpenDisplayDevice(mac_address="AA:BB:CC:DD:EE:FF")
    device._attach(connection)

    config = await device.interrogate()
    await device.write_config(replace(config, system=replace(config.system, pwr_pin=23)))

    changed = hold_pins_payload[:4] + b"\x17" + hold_pins_payload[5:]
    assert connection.written == [b"\x00\x40", b"\x00\x41" + _with_system_payload(changed)]


def test_system_hold_pins_import_from_config_builder(hold_pins_payload: bytes) -> None:
    # The Config Builder exports the old 15-byte field as unprefixed wire-order hex.
    exported = config_to_json(_base_config(displays=[_display()]))
    exported["packets"][0]["fields"] = {
        "ic_type": "0x2",
        "communication_modes": "0x1",
        "device_flags": hex(hold_pins_payload[3]),
        "pwr_pin": "0xff",
        "reserved": hold_pins_payload[5:20].hex().upper(),
        "pwr_pin_2": "0x0",
        "pwr_pin_3": "0x0",
    }

    assert serialize_system_config(config_from_json(exported).system) == hold_pins_payload


@pytest.mark.parametrize(
    "reserved_fields",
    [{}, {"reserved": "0x0"}, {"reserved": "00" * 15}],
    ids=["no-blob", "legacy-zero", "zero-blob"],
)
def test_system_hold_pins_import_from_named_preset_fields(
    reserved_fields: dict[str, str], caplog: pytest.LogCaptureFixture
) -> None:
    exported = config_to_json(_base_config(displays=[_display()]))
    exported["packets"][0]["fields"] = {
        "ic_type": 2,
        "communication_modes": 1,
        "device_flags": 0,
        "pwr_pin": 255,
        "pwr_pin_2": 0,
        "pwr_pin_3": 0,
        "sleep_hold_pins": [39, 38, 11, 21, 14],
        "sleep_hold_high": 0,
        **reserved_fields,
    }

    assert serialize_system_config(config_from_json(exported).system) == _E1003_SYSTEM
    assert not caplog.records


def test_system_hold_pins_named_fields_can_edit_combined_json(caplog: pytest.LogCaptureFixture) -> None:
    config = parse_config_response(_with_system_payload(_SPARSE_SYSTEM))
    exported = config_to_json(config)
    fields = exported["packets"][0]["fields"]
    fields["sleep_hold_pins"] = [7, 16]
    fields["sleep_hold_high"] = "0x2"

    expected = _SPARSE_SYSTEM[:5] + bytes([7, 16]) + bytes(6) + b"\x02" + _SPARSE_SYSTEM[14:]
    assert serialize_system_config(config_from_json(exported).system) == expected
    assert caplog.record_tuples == [
        (
            "opendisplay.models.config_json",
            logging.WARNING,
            "Ignoring hold bytes from system_config reserved blob in favor of named sleep hold fields",
        )
    ]


def test_system_hold_pins_matching_named_fields_and_blob_do_not_warn(caplog: pytest.LogCaptureFixture) -> None:
    config = parse_config_response(_with_system_payload(_E1001_SYSTEM))
    exported = config_to_json(config)
    exported["packets"][0]["fields"]["sleep_hold_pins"] = [16, 14]

    assert serialize_system_config(config_from_json(exported).system) == _E1001_SYSTEM
    assert not caplog.records


_SETTLE_SYSTEM = _SPARSE_SYSTEM[:14] + b"\x14" + _SPARSE_SYSTEM[15:]


def test_panel_settle_binary_roundtrip() -> None:
    system = SystemConfig.from_bytes(_SETTLE_SYSTEM)

    assert (system.pwr_settle_10ms, system.reserved) == (20, _SPARSE_SYSTEM[14:20])
    assert serialize_system_config(system) == _SETTLE_SYSTEM
    assert serialize_system_config(replace(system, pwr_settle_10ms=0)) == _SPARSE_SYSTEM


def test_panel_settle_json_roundtrip() -> None:
    exported = config_to_json(parse_config_response(_with_system_payload(_SETTLE_SYSTEM)))
    fields = exported["packets"][0]["fields"]

    assert (fields["pwr_settle_10ms"], fields["reserved"]) == (20, _SETTLE_SYSTEM[5:20].hex())
    assert serialize_system_config(config_from_json(exported).system) == _SETTLE_SYSTEM
    fields["pwr_settle_10ms"] = 0
    assert serialize_system_config(config_from_json(exported).system) == _SPARSE_SYSTEM
    del fields["pwr_settle_10ms"]
    assert serialize_system_config(config_from_json(exported).system) == _SETTLE_SYSTEM


def test_panel_settle_rejects_a_different_reserved_byte() -> None:
    system = SystemConfig(0, 0, 0, 0xFF, reserved=b"\x14", pwr_settle_10ms=40)
    with pytest.raises(ValueError, match="conflicts with its byte in reserved"):
        serialize_system_config(system)


def test_system_hold_pins_json_without_hold_fields() -> None:
    config = _base_config(displays=[_display()])
    exported = config_to_json(config)
    exported["packets"][0]["fields"] = {"pwr_pin": "0xff", "reserved": "0x0"}

    expected = bytes.fromhex("00000000ff000000000000000000000000000000ffff")
    assert serialize_system_config(config_from_json(exported).system) == expected
    assert serialize_system_config(config.system) == expected


def test_system_hold_pins_empty_json_matches_release() -> None:
    config = _base_config(displays=[_display()])
    release_packet = {
        "id": "1",
        "name": "system_config",
        "fields": {
            "ic_type": "0",
            "communication_modes": "0x0",
            "device_flags": "0x0",
            "pwr_pin": "0xff",
            "pwr_pin_2": "0xff",
            "pwr_pin_3": "0xff",
            "reserved": "0x0",
        },
    }
    assert json.dumps(config_to_json(config)["packets"][0]) == json.dumps(release_packet)

    # Device reads have eight zero slots and a six-byte zero tail.
    parsed = parse_config_response(serialize_config(config))
    assert json.dumps(config_to_json(parsed)["packets"][0]) == json.dumps(release_packet)


@pytest.mark.parametrize(
    "blob",
    [b"\xff" * 8 + bytes(7), bytes(8) + b"\x80" + bytes(6), bytes(14) + b"\x01"],
    ids=["ff-slots", "mask-only", "tail-only"],
)
def test_system_hold_pins_export_preserves_nonzero_blob_without_active_pins(blob: bytes) -> None:
    payload = _E1003_SYSTEM[:5] + blob + _E1003_SYSTEM[20:]
    config = parse_config_response(_with_system_payload(payload))
    exported = config_to_json(config)
    fields = exported["packets"][0]["fields"]

    assert fields["reserved"] == blob.hex()
    assert fields["sleep_hold_pins"] == list(blob[:8])
    assert fields["sleep_hold_high"] == blob[8]
    assert serialize_system_config(config_from_json(exported).system) == payload


@pytest.mark.parametrize("extra", [b"", b"\xaa\xbb"], ids=["15-bytes", "17-bytes"])
def test_system_hold_pins_accept_legacy_reserved_blob(extra: bytes) -> None:
    config = _base_config(displays=[_display()])
    blob = _SPARSE_SYSTEM[5:20]
    config.system = SystemConfig(0, 0, 0, 0xFF, blob + extra)
    expected = bytes.fromhex("00000000ff") + blob + b"\xff\xff"

    assert serialize_system_config(config.system) == expected
    exported = config_to_json(config)
    fields = exported["packets"][0]["fields"]
    assert fields["reserved"] == blob.hex()
    assert fields["sleep_hold_pins"] == list(blob[:8])
    assert fields["sleep_hold_high"] == blob[8]
    assert serialize_system_config(config_from_json(exported).system) == expected


@pytest.mark.parametrize("slots", [bytes(8), b"\xff" * 8, b"\x00\xff" * 4])
@pytest.mark.parametrize("legacy", [bytes(15), _SPARSE_SYSTEM[5:20]])
def test_legacy_reserved_replaces_unused_slots(slots: bytes, legacy: bytes) -> None:
    config = parse_config_response(_with_system_payload(_SPARSE_SYSTEM[:5] + slots + bytes(9)))
    config.system = replace(config.system, reserved=legacy)
    expected = _SPARSE_SYSTEM[:5] + legacy + bytes(2)
    assert serialize_system_config(config.system) == expected
    assert serialize_system_config(config_from_json(config_to_json(config)).system) == expected


def test_legacy_reserved_may_match_active_holds() -> None:
    system = SystemConfig.from_bytes(_SPARSE_SYSTEM)
    assert serialize_system_config(replace(system, reserved=_SPARSE_SYSTEM[5:14])) == _SPARSE_SYSTEM[:14] + bytes(8)


@pytest.mark.parametrize("reserved", [b"", bytes(range(1, 7))], ids=["empty", "six-byte-tail"])
def test_system_hold_pins_write_zero_pads_short_constructor_tuple(reserved: bytes) -> None:
    system = SystemConfig(0, 0, 0, 0xFF, reserved=reserved, sleep_hold_pins=(39, 38), sleep_hold_high=0x02)
    expected = bytes.fromhex("00000000ff272600000000000002") + reserved.ljust(6, b"\x00") + b"\xff\xff"

    assert system.sleep_hold_pins == (39, 38)
    assert serialize_system_config(system) == expected
    assert SystemConfig.from_bytes(expected).sleep_hold_pins == (39, 38, 0, 0, 0, 0, 0, 0)


@pytest.mark.parametrize("size", [7, 15, 17])
@pytest.mark.parametrize(("pins", "high"), [((39,), 0), ((), 0x80)], ids=["active-slot", "mask"])
def test_system_hold_pins_reject_ambiguous_legacy_reserved(size: int, pins: tuple[int, ...], high: int) -> None:
    config = _base_config(displays=[_display()])
    config.system = replace(config.system, reserved=bytes(size), sleep_hold_pins=pins, sleep_hold_high=high)

    with pytest.raises(ValueError, match="legacy reserved bytes are ambiguous"):
        serialize_system_config(config.system)
    with pytest.raises(ValueError, match="legacy reserved bytes are ambiguous"):
        config_to_json(config)


@pytest.mark.parametrize(
    ("pins", "high", "error"),
    [
        ((1,) * 9, 0, "at most 8 slots"),
        ((-1,), 0, "bytes must be in range"),
        ((256,), 0, "bytes must be in range"),
        ((1,), -1, "uint8 mask"),
        ((1,), 0x100, "uint8 mask"),
    ],
)
def test_system_hold_pins_reject_invalid_slots(pins: tuple[int, ...], high: int, error: str) -> None:
    config = _base_config(displays=[_display()])
    exported = config_to_json(config)
    exported["packets"][0]["fields"].update(sleep_hold_pins=list(pins), sleep_hold_high=high)

    with pytest.raises(ValueError, match=error):
        config_from_json(exported)
    config.system = replace(config.system, reserved=b"", sleep_hold_pins=pins, sleep_hold_high=high)
    with pytest.raises(ValueError, match=error):
        serialize_system_config(config.system)
    with pytest.raises(ValueError, match=error):
        config_to_json(config)


def _binary_input() -> BinaryInputs:
    return BinaryInputs(
        instance_number=0,
        input_type=1,
        display_as=2,
        reserved_pins=bytes([21, 22, 23, 24, 25, 26, 27, 28]),
        input_flags=3,
        invert=0,
        pullups=1,
        pulldowns=0,
        button_data_byte_index=4,
        power_off_flags=0x05,
        power_off_hold_sec=9,
        reserved=bytes(range(12)),
    )


def test_display_pins_full_update_and_reserved_survive_json_roundtrip() -> None:
    cfg = _base_config(displays=[_display()])
    back = config_from_json(config_to_json(cfg))
    d = back.displays[0]
    assert d.reserved_pins == bytes([11, 12, 13, 14, 15, 16, 17])
    assert d.full_update_mC == 1234
    assert d.frame_layout.to_mapping() == {
        "frame_split": 1,
        "frame_scan": 0x09,
        "part_width": 400,
        "part_stride": 392,
        "plane_invert": 1,
        "pixel_pack": 1,
        "row_order": 2,
    }
    assert d.reserved == bytes(range(1, 5))


def test_display_layout_is_read_from_a_13_byte_reserved_blob() -> None:
    """An export from before the layout fields carries offsets 33-45 as one reserved blob."""
    exported = config_to_json(_base_config(displays=[_display()]))
    display = next(p for p in exported["packets"] if p["id"] == "32")
    for name in ("frame_split", "frame_scan", "part_width", "part_stride", "plane_invert", "pixel_pack", "row_order"):
        del display["fields"][name]
    display["fields"]["reserved"] = "0x" + bytes([1, 9, 0x90, 0x01, 0x88, 0x01, 1, 1, 2, 1, 2, 3, 4]).hex()
    d = config_from_json(exported).displays[0]
    assert (d.frame_split, d.frame_scan, d.part_width, d.part_stride) == (1, 9, 400, 392)
    assert (d.plane_invert, d.pixel_pack, d.row_order, d.reserved) == (1, 1, 2, bytes([1, 2, 3, 4]))


def test_binary_input_pins_and_reserved_survive_json_roundtrip() -> None:
    cfg = _base_config(displays=[_display()], binary_inputs=[_binary_input()])
    back = config_from_json(config_to_json(cfg))
    b = back.binary_inputs[0]
    assert b.reserved_pins == bytes([21, 22, 23, 24, 25, 26, 27, 28])
    assert b.power_off_flags == 0x05
    assert b.power_off_hold_sec == 9
    assert b.reserved == bytes(range(12))  # ADC ladder thresholds preserved


def _touch() -> TouchController:
    return TouchController(
        instance_number=0,
        touch_ic_type=1,
        bus_id=0,
        i2c_addr_7bit=0x5D,
        int_pin=7,
        rst_pin=8,
        display_instance=0,
        flags=0,
        poll_interval_ms=25,
        touch_data_start_byte=0,
        reserved=bytes([0x2A]) + bytes(20),
    )


def _flash() -> FlashConfig:
    return FlashConfig(
        instance_number=0,
        flash_ic_type=0,
        bus_instance=0,
        flags=1,
        mosi_pin=1,
        sck_pin=2,
        cs_pin=3,
        power_pin=0xFF,
        power_active=0,
        power_on_delay_ms=0,
        power_off_delay_ms=0,
        mode=0,
        reserved=bytes([0x0B, 0x0C, 0x0D]) + bytes(17),
    )


def _packet(exported: dict, packet_id: str) -> dict:
    return next(p["fields"] for p in exported["packets"] if p["id"] == packet_id)


def test_export_uses_the_toolbox_field_names() -> None:
    cfg = _base_config(
        displays=[_display()],
        binary_inputs=[_binary_input()],
        touch_controllers=[_touch()],
        flash_configs=[_flash()],
    )
    exported = config_to_json(cfg)
    display = _packet(exported, "32")
    assert display["cs_pin_2"] == "0xb"
    assert "reserved_pin_2" not in display
    assert display["reserved_pin_8"] == "0x11"
    inputs = _packet(exported, "37")
    assert [inputs[f"inputpin{i}"] for i in range(1, 9)] == [f"0x{p:x}" for p in range(21, 29)]
    assert inputs["isused"] == "0x3"
    assert "input_flags" not in inputs and "reserved_pin_1" not in inputs
    assert _packet(exported, "40")["enable_pin"] == "0x2a"
    flash = _packet(exported, "43")
    assert (flash["miso_pin"], flash["wp_pin"], flash["hold_pin"]) == ("0x0b", "0x0c", "0x0d")


def test_touch_enable_pin_and_flash_spi_pins_survive_json_roundtrip() -> None:
    cfg = _base_config(displays=[_display()], touch_controllers=[_touch()], flash_configs=[_flash()])
    back = config_from_json(config_to_json(cfg))
    assert back.touch_controllers[0].reserved[0] == 0x2A
    assert back.flash_configs[0].reserved[:3] == bytes([0x0B, 0x0C, 0x0D])
    assert serialize_config(back) == serialize_config(cfg)


def test_import_and_serialization_are_quiet_with_excess_flash_records(caplog: pytest.LogCaptureFixture) -> None:
    records = [dataclasses.replace(_flash(), instance_number=i, flash_ic_type=1, flags=0) for i in (2, 0, 1)]
    config = _base_config(displays=[_display()], flash_configs=records)

    imported = config_from_json(config_to_json(config))

    assert imported.flash_configs == records
    assert serialize_config(imported) == serialize_config(config)
    assert not caplog.messages


def test_toolbox_field_names_import() -> None:
    """A file written by the OpenDisplay Toolbox (its config.yaml names)."""
    exported = config_to_json(_base_config())
    exported["packets"] += [
        {"id": "32", "fields": {"cs_pin": "0x2c", "cs_pin_2": "41", "reserved_pin_3": "0xff"}},
        {
            "id": "37",
            "fields": {
                **{f"inputpin{i}": "0xff" for i in range(1, 9)},
                "inputpin1": "0x2",
                "inputpin2": "0x3",
                "inputpin3": "0x5",
                "isused": "0x7",
            },
        },
        {"id": "40", "fields": {"enable_pin": "0x9"}},
        {"id": "43", "fields": {"miso_pin": "0x4", "wp_pin": "0x5", "hold_pin": "0x6"}},
    ]
    cfg = config_from_json(json.loads(json.dumps(exported)))
    assert cfg.displays[0].reserved_pins[:2] == bytes([41, 0xFF])
    b = cfg.binary_inputs[0]
    assert b.reserved_pins == bytes([2, 3, 5, 0xFF, 0xFF, 0xFF, 0xFF, 0xFF])
    assert b.input_flags == 7
    assert cfg.touch_controllers[0].reserved[0] == 9
    assert cfg.flash_configs[0].reserved[:3] == bytes([4, 5, 6])


def _sentinel_power() -> PowerOption:
    """PowerOption with distinct non-zero values in the promoted offsets 20-25 and tail 26-29."""
    return PowerOption(
        power_mode=0,
        battery_capacity_mah=b"\x00\x00\x00",
        sleep_timeout_ms=0,
        tx_power=0,
        sleep_flags=0,
        battery_sense_pin=0xFF,
        battery_sense_enable_pin=0xFF,
        battery_sense_flags=0,
        capacity_estimator=0,
        voltage_scaling_factor=0,
        deep_sleep_current_ua=0,
        deep_sleep_time_seconds=0,
        charge_enable_pin=0x11,  # offset 20
        charge_state_pin=0x22,  # offset 21
        charger_flags=0x33,  # offset 22
        min_wake_time_seconds=0x4455,  # offsets 23-24 (uint16 LE)
        screen_timeout_seconds=0x66,  # offset 25
        reserved=bytes([0x77, 0x88, 0x99, 0xAA]),  # offsets 26-29
    )


def test_power_option_named_fields_survive_json_roundtrip() -> None:
    """The five promoted fields (offsets 20-25) and the 4-byte reserved tail (26-29)
    must survive binary -> JSON -> binary by name instead of being zeroed."""
    cfg = _base_config(displays=[_display()], power=_sentinel_power())

    back = config_from_json(config_to_json(cfg))
    p = back.power
    assert p.charge_enable_pin == 0x11
    assert p.charge_state_pin == 0x22
    assert p.charger_flags == 0x33
    assert p.min_wake_time_seconds == 0x4455
    assert p.screen_timeout_seconds == 0x66
    assert p.reserved == bytes([0x77, 0x88, 0x99, 0xAA])

    packet = serialize_power_option(p)
    assert len(packet) == 30
    # offsets 20-29 preserved byte-for-byte, not zeroed
    assert packet[20:30] == bytes([0x11, 0x22, 0x33, 0x55, 0x44, 0x66, 0x77, 0x88, 0x99, 0xAA])


def test_power_option_parse_serialize_symmetry_new_offsets() -> None:
    """serialize -> parse round-trips the promoted offsets 20-25 and tail 26-29."""
    original = _sentinel_power()
    packet = serialize_power_option(original)
    assert len(packet) == 30
    parsed = _parse_power_option(packet)
    assert parsed.charge_enable_pin == 0x11
    assert parsed.charge_state_pin == 0x22
    assert parsed.charger_flags == 0x33
    assert parsed.min_wake_time_seconds == 0x4455
    assert parsed.screen_timeout_seconds == 0x66
    assert parsed.reserved == bytes([0x77, 0x88, 0x99, 0xAA])
    assert serialize_power_option(parsed) == packet


def test_legacy_zero_reserved_still_parses() -> None:
    """A legacy JSON with reserved="0x0" must still import as zero bytes."""
    cfg = _base_config(displays=[_display()])
    data = config_to_json(cfg)
    for packet in data["packets"]:
        if packet["name"] == "display":
            packet["fields"]["reserved"] = "0x0"
    back = config_from_json(data)
    assert back.displays[0].reserved == bytes(4)


# ─── Packets the library does not recognise (GlobalConfig.unparsed_tail) ─────

# One length-prefixed packet as newer firmware writes it: number 5, type 0xB1, 3-byte body.
_UNKNOWN_PACKETS = bytes([5, 0xB1, 3, 0, 0xAA, 0xBB, 0xCC])


def test_unparsed_tail_survives_json_roundtrip() -> None:
    """Packets after the first unknown one must not be dropped by export -> import.

    On firmware that stores its panel drive data in such packets, losing them on
    a write-config would leave the device unable to drive its panel.
    """
    cfg = _base_config(displays=[_display()])
    cfg.unparsed_tail = _UNKNOWN_PACKETS

    exported = config_to_json(cfg)
    back = config_from_json(json.loads(json.dumps(exported)))

    assert back.unparsed_tail == _UNKNOWN_PACKETS
    assert serialize_config(back).count(_UNKNOWN_PACKETS) == 1


def test_json_without_unparsed_tail_imports_an_empty_one() -> None:
    cfg = _base_config(displays=[_display()])

    exported = config_to_json(cfg)

    assert "unparsed_tail" not in exported  # nothing to carry: the Config Builder format is unchanged
    assert config_from_json(exported).unparsed_tail == b""


def test_malformed_unparsed_tail_is_rejected() -> None:
    exported = config_to_json(_base_config(displays=[_display()]))
    exported["unparsed_tail"] = "0xnot-hex"

    with pytest.raises(ValueError, match="unparsed_tail"):
        config_from_json(exported)


def test_json_exported_before_the_toolbox_names_still_imports() -> None:
    # Exported by py-opendisplay 7.18.1 from this module's _display() and _binary_input(), before
    # 8.3.0 renamed reserved_pin_2 to cs_pin_2 and reserved_pin_1-8 / input_flags to
    # inputpin1-8 / isused. Home Assistant keeps such exports as its cached config, and reading
    # them without the old names deleted every button entity (Home_Assistant_Integration#199).
    path = Path(__file__).parents[1] / "fixtures" / "configs" / "exported_by_7_18_1.json"

    config = config_from_json(json.loads(path.read_text()))

    assert config.displays[0].reserved_pins == _display().reserved_pins
    assert config.binary_inputs[0].reserved_pins == _binary_input().reserved_pins
    assert config.binary_inputs[0].input_flags == _binary_input().input_flags


def test_the_new_name_wins_when_both_are_present() -> None:
    exported = config_to_json(_base_config(displays=[_display()], binary_inputs=[_binary_input()]))
    fields = _packet(exported, "37")
    fields["input_flags"] = "0x0"
    fields["reserved_pin_1"] = "0x0"

    config = config_from_json(exported)

    assert config.binary_inputs[0].input_flags == _binary_input().input_flags
    assert config.binary_inputs[0].reserved_pins == _binary_input().reserved_pins


# ─── The encryption key (0x27) ───────────────────────────────────────────────

_KEY = bytes(range(0xA0, 0xB0))


def _exported_with_key(key: object) -> dict:
    security = SecurityConfig(
        encryption_enabled=1, encryption_key=_KEY, session_timeout_seconds=0, flags=0, reset_pin=0xFF
    )
    exported = config_to_json(replace(_base_config(displays=[_display()]), security_config=security))
    assert _packet(exported, "39")["encryption_key"] == _KEY.hex()
    _packet(exported, "39")["encryption_key"] = key
    return exported


@pytest.mark.parametrize(
    "text",
    [
        _KEY.hex(),
        _KEY.hex().upper(),  # the Config Builder, for a key read from a device
        "0x" + _KEY.hex(),
        "0X" + _KEY.hex().upper(),
        f" {_KEY.hex(' ')}\n",  # the Config Builder keeps the field as typed
        _KEY.hex(":"),
    ],
)
def test_encryption_key_is_read_in_every_spelling(text: str) -> None:
    security = config_from_json(_exported_with_key(text)).security_config

    assert security is not None
    assert security.encryption_key == _KEY
    assert security.encryption_enabled_flag is True


@pytest.mark.parametrize("value", [None, "", " ", "0x", "0", "0x0", "0x00", 0, "0" * 32, "0x" + "0" * 32])
def test_empty_or_zero_encryption_key_means_no_key(value: object) -> None:
    security = config_from_json(_exported_with_key(value)).security_config

    assert security is not None
    assert security.encryption_key == bytes(16)


def test_absent_encryption_key_means_no_key() -> None:
    exported = _exported_with_key("")
    del _packet(exported, "39")["encryption_key"]

    security = config_from_json(exported).security_config

    assert security is not None
    assert security.encryption_key == bytes(16)


@pytest.mark.parametrize(
    ("value", "message"),
    [
        ("zz" + _KEY.hex()[2:], "not a hex string"),
        (_KEY.hex()[:-2], "got 30"),
        (_KEY.hex()[:-1], "got 31"),
        (_KEY.hex() + "b0", "got 34"),
        ("0x1", "got 1"),
        (int.from_bytes(_KEY), "not int"),
        (list(_KEY), "not list"),
        (False, "not bool"),
        (0.0, "not float"),
        (":", "got 0"),
        ("0x:", "got 0"),
    ],
)
def test_malformed_encryption_key_is_rejected_without_repeating_it(value: object, message: str) -> None:
    """It must not become the all-zero key: that turns encryption off."""
    with pytest.raises(ValueError, match=f"encryption_key .*{message}$") as exc:
        config_from_json(_exported_with_key(value))

    assert str(value) not in str(exc.value)
    assert exc.value.__cause__ is None
