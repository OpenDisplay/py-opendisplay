"""JSON serialization/deserialization for device configuration.

Compatible with the Open Display Config Builder web tool format.
"""

from __future__ import annotations

import logging
import re
from datetime import datetime, timezone
from typing import Any

from ..protocol.config_serializer import pack_hold_and_reserved
from .config import (
    BinaryInputs,
    DataBus,
    DataExtended,
    DisplayConfig,
    FlashConfig,
    GlobalConfig,
    LedConfig,
    ManufacturerData,
    NfcConfig,
    PassiveBuzzer,
    PowerOption,
    SecurityConfig,
    SensorData,
    SystemConfig,
    TouchController,
    WifiConfig,
)
from .panel_drive import LENGTH_PREFIXED_MIN_TYPE, LengthPrefixedPacket

_LOGGER = logging.getLogger(__name__)


def _renamed(fields: dict[str, Any], name: str, old_name: str, default: str = "0") -> Any:
    """A field under its name, or under the name py-opendisplay wrote before 8.3.0."""
    return fields.get(name, fields.get(old_name, default))


def _parse_int(value: str | int) -> int:
    """Parse integer from string (handles "0x" hex or decimal).

    Args:
        value: String or int value to parse

    Returns:
        Integer value
    """
    if isinstance(value, int):
        return value
    value = str(value).strip()
    if value.startswith("0x") or value.startswith("0X"):
        return int(value, 16)
    return int(value)


def _hex_bytes(value: bytes) -> str:
    """Encode raw bytes as a ``0x``-prefixed hex string for JSON export."""
    return "0x" + value.hex()


def _parse_hex_bytes(value: str | int, size: int) -> bytes:
    """Parse a hex blob (or legacy ``0x0`` scalar) into ``size`` bytes.

    Preserves per-byte data across a JSON round-trip (unlike parsing to an int,
    which drops leading zero bytes). Truncates or zero-pads to exactly ``size``.
    """
    text = str(value).strip()
    if text.lower().startswith("0x"):
        text = text[2:]
    if len(text) % 2:  # odd nibble count (e.g. legacy "0x0")
        text = "0" + text
    raw = bytes.fromhex(text) if text else b""
    return raw[:size].ljust(size, b"\x00")


def _parse_encryption_key(value: object) -> bytes:
    """Decode the 16-byte master key; absent, empty or zero (such as ``0x0``) means no key.

    Unlike ``_parse_hex_bytes`` this never pads, truncates or falls back to zero: an all-zero key
    turns encryption off. Spaces and colons are ignored, as in the CLI's ``--key``. The errors do
    not repeat the value, which is a secret.
    """
    if value is None or (isinstance(value, int) and not isinstance(value, bool) and value == 0):
        return bytes(16)
    if not isinstance(value, str):
        raise ValueError(f"security_config encryption_key must be a hex string, not {type(value).__name__}")
    if re.fullmatch(r"\s*(?:0[xX])?0*\s*", value):
        return bytes(16)
    text = "".join(value.split()).replace(":", "")
    if text[:2] in ("0x", "0X"):
        text = text[2:]
    if len(text) != 32:
        raise ValueError(f"security_config encryption_key must be 32 hex characters (16 bytes), got {len(text)}")
    try:
        return bytes.fromhex(text)
    except ValueError:
        raise ValueError("security_config encryption_key is not a hex string") from None


def _system_config_from_json(fields: dict[str, Any]) -> SystemConfig:
    """Read named hold and settle fields or the Config Builder's original 15-byte blob."""
    blob = _parse_hex_bytes(fields.get("reserved", "0x0"), 15)
    raw_pins = fields.get("sleep_hold_pins", list(blob[:8]))
    if not isinstance(raw_pins, list):
        raise ValueError("sleep_hold_pins must be a list of GPIO slots")
    system = SystemConfig(
        ic_type=_parse_int(fields.get("ic_type", "0")),
        communication_modes=_parse_int(fields.get("communication_modes", "0")),
        device_flags=_parse_int(fields.get("device_flags", "0")),
        pwr_pin=_parse_int(fields.get("pwr_pin", "0xff")),
        reserved=b"\x00" + blob[10:],
        pwr_pin_2=_parse_int(fields.get("pwr_pin_2", "0xff")),
        pwr_pin_3=_parse_int(fields.get("pwr_pin_3", "0xff")),
        sleep_hold_pins=tuple(_parse_int(pin) for pin in raw_pins),
        sleep_hold_high=_parse_int(fields.get("sleep_hold_high", blob[8])),
        pwr_settle_10ms=_parse_int(fields.get("pwr_settle_10ms", blob[9])),
    )
    packed = pack_hold_and_reserved(system)
    if any(blob) and packed[:9] != blob[:9]:
        _LOGGER.warning("Ignoring hold bytes from system_config reserved blob in favor of named sleep hold fields")
    if any(blob) and packed[9] != blob[9]:
        _LOGGER.warning("Ignoring settle byte from system_config reserved blob in favor of named pwr_settle_10ms field")
    return system


def _system_config_to_json(system: SystemConfig) -> dict[str, Any]:
    """Export system fields and include the Config Builder blob when populated."""
    fields: dict[str, Any] = {
        "ic_type": str(system.ic_type),
        "communication_modes": f"0x{system.communication_modes:x}",
        "device_flags": f"0x{system.device_flags:x}",
        "pwr_pin": f"0x{system.pwr_pin:02x}",
        "pwr_pin_2": f"0x{system.pwr_pin_2:02x}",
        "pwr_pin_3": f"0x{system.pwr_pin_3:02x}",
        "reserved": "0x0",
    }
    blob = pack_hold_and_reserved(system)
    if any(blob):
        pins = blob[:8] if len(system.reserved) > 6 else system.sleep_hold_pins
        fields["sleep_hold_pins"] = list(pins)
        fields["sleep_hold_high"] = blob[8]
        if blob[9]:
            fields["pwr_settle_10ms"] = blob[9]
        # The Config Builder serializes the 15-byte field as unprefixed hex.
        fields["reserved"] = blob.hex()
    return fields


_LAYOUT_FIELDS: tuple[str, ...] = (
    "frame_split",
    "frame_scan",
    "part_width",
    "part_stride",
    "plane_invert",
    "pixel_pack",
    "row_order",
)


def _display_layout_fields(fields: dict[str, Any]) -> dict[str, Any]:
    """The 0x20 frame layout and ``reserved[4]`` from a display packet's JSON fields.

    An export without the named layout fields carries offsets 33-45 as one 13-byte ``reserved``
    blob; the layout is read out of it so its bytes survive the round-trip.
    """
    if not any(name in fields for name in _LAYOUT_FIELDS):
        blob = _parse_hex_bytes(fields.get("reserved", "0x0"), 13)
        return {
            "frame_split": blob[0],
            "frame_scan": blob[1],
            "part_width": int.from_bytes(blob[2:4], "little"),
            "part_stride": int.from_bytes(blob[4:6], "little"),
            "plane_invert": blob[6],
            "pixel_pack": blob[7],
            "row_order": blob[8],
            "reserved": blob[9:13],
        }
    out: dict[str, Any] = {name: _parse_int(fields.get(name, "0")) for name in _LAYOUT_FIELDS}
    out["reserved"] = _parse_hex_bytes(fields.get("reserved", "0x0"), 4)
    return out


def _flash_tail_to_json(flash: FlashConfig) -> dict[str, str]:
    """Export wire offsets 15–31 in the Config Builder's opaque field."""
    tail = flash.reserved[3:20]
    # The Config Builder reads bare hex in wire order. Keep the slot for the detect pin,
    # even when we also name that byte, and retain the legacy spelling for all zeros.
    fields = {"reserved": tail.ljust(17, b"\x00").hex() if any(tail) else "0x0"}
    if flash.card_detect_pin:
        fields["card_detect_pin"] = f"0x{flash.card_detect_pin:02x}"
    return fields


def _flash_tail_from_json(fields: dict[str, Any]) -> bytes:
    """Decode wire offsets 12–31 from the Config Builder blob and named pins."""
    spi_pins = bytes(_parse_int(fields.get(name, "0")) & 0xFF for name in ("miso_pin", "wp_pin", "hold_pin"))
    reserved = "".join(str(fields.get("reserved", "0x0")).split())
    blob = _parse_hex_bytes(reserved, 17)
    if "card_detect_pin" not in fields:
        return spi_pins + blob
    detect = _parse_int(fields["card_detect_pin"]) & 0xFF
    if reserved.lower() != "0x0" and detect != blob[0]:
        _LOGGER.warning(
            "Ignoring card detect byte from flash_config reserved blob in favor of named card_detect_pin field"
        )
    return spi_pins + bytes([detect]) + blob[1:]


def _parse_unparsed_tail(value: object) -> bytes:
    """Decode the exported ``unparsed_tail`` hex string; absent means no unrecognised packets."""
    if value is None:
        return b""
    text = str(value).strip()
    try:
        return bytes.fromhex(text[2:] if text.lower().startswith("0x") else text)
    except ValueError as err:
        raise ValueError(f"unparsed_tail is not a hex string: {text[:32]!r}") from err


def _parse_findmy_raw(value: object) -> bytes | None:
    """Decode the exported ``findmy_config_raw`` hex string; absent means the config has no FindMy packet."""
    if value is None:
        return None
    text = str(value).removeprefix("0x")
    try:
        raw = bytes.fromhex(text)
    except ValueError as err:
        raise ValueError(f"findmy_config_raw is not a hex string: {text[:32]!r}") from err
    if not raw or len(raw) % 130 or any(raw[i + 1] != 0x2D for i in range(0, len(raw), 130)):
        raise ValueError("findmy_config_raw must be whole 130-byte FindMy packets ([number][0x2d][128 bytes])")
    return raw


def _parse_length_prefixed_packets(value: object) -> list[LengthPrefixedPacket]:
    """Decode the exported ``length_prefixed_packets`` list; absent means the config has none."""
    if value is None:
        return []
    if not isinstance(value, list):
        raise ValueError("length_prefixed_packets is not a list")
    packets = []
    for entry in value:
        try:
            packet_type = _parse_int(entry["id"])
            number = _parse_int(entry["number"])
            body_text = str(entry["body"]).strip()
            body = bytes.fromhex(body_text[2:] if body_text.lower().startswith("0x") else body_text)
        except (KeyError, TypeError, ValueError) as err:
            raise ValueError(f"length_prefixed_packets entry is malformed: {entry!r}") from err
        if not LENGTH_PREFIXED_MIN_TYPE <= packet_type <= 0xFF or not 0 <= number <= 0xFF:
            raise ValueError(f"length_prefixed_packets entry is out of range: id {packet_type}, number {number}")
        packets.append(LengthPrefixedPacket(number, packet_type, body))
    return packets


def config_to_json(config: GlobalConfig) -> dict[str, Any]:
    """Export GlobalConfig to JSON-serializable dict.

    Format matches the Open Display Config Builder web tool exactly:
    - Packet IDs are decimal strings ("1", "32")
    - Field values are mixed format (decimal strings or hex strings)
    - All fields included, including reserved fields

    Args:
        config: GlobalConfig to export

    Returns:
        Dict with version, packets array, and metadata. Length-prefixed packets
        (types 0x80+) are carried verbatim in an extra ``length_prefixed_packets``
        list, and packets the library does not recognise in an ``unparsed_tail``
        hex string.
    """
    packets = []

    # System config (packet type 0x01 = 1)
    packets.append(
        {
            "id": "1",  # Decimal string
            "name": "system_config",
            "fields": _system_config_to_json(config.system),
        }
    )

    # Manufacturer data (packet type 0x02 = 2)
    mfr = config.manufacturer
    packets.append(
        {
            "id": "2",  # Decimal string
            "name": "manufacturer_data",
            "fields": {
                "manufacturer_id": str(mfr.manufacturer_id),
                "board_type": str(mfr.board_type),
                "board_revision": f"0x{mfr.board_revision:x}",
                "simple_config_driver_index": str(mfr.simple_config_driver_index),
                "simple_config_display_index": str(mfr.simple_config_display_index),
                "simple_config_power_index": str(mfr.simple_config_power_index),
                "simple_config_configured_at": str(mfr.simple_config_configured_at),
                "firmware_flags": f"0x{mfr.firmware_flags:x}",
                "reserved": "0x0",
            },
        }
    )

    # Power option (packet type 0x04 = 4)
    pwr = config.power

    battery_capacity = int.from_bytes(pwr.battery_capacity_mah[:3], "little")

    packets.append(
        {
            "id": "4",  # Decimal string
            "name": "power_option",
            "fields": {
                "power_mode": str(pwr.power_mode),
                "battery_capacity_mah": f"0x{battery_capacity:x}",
                "sleep_timeout_ms": f"0x{pwr.sleep_timeout_ms:x}",
                "tx_power": f"0x{pwr.tx_power:x}",
                "sleep_flags": f"0x{pwr.sleep_flags:x}",
                "battery_sense_pin": f"0x{pwr.battery_sense_pin:x}",
                "battery_sense_enable_pin": f"0x{pwr.battery_sense_enable_pin:x}",
                "battery_sense_flags": f"0x{pwr.battery_sense_flags:x}",
                "capacity_estimator": str(pwr.capacity_estimator),
                "voltage_scaling_factor": f"0x{pwr.voltage_scaling_factor:x}",
                "deep_sleep_current_ua": f"0x{pwr.deep_sleep_current_ua:x}",
                "deep_sleep_time_seconds": f"0x{pwr.deep_sleep_time_seconds:x}",
                "charge_enable_pin": f"0x{pwr.charge_enable_pin:x}",
                "charge_state_pin": f"0x{pwr.charge_state_pin:x}",
                "charger_flags": f"0x{pwr.charger_flags:x}",
                "min_wake_time_seconds": f"0x{pwr.min_wake_time_seconds:x}",
                "screen_timeout_seconds": f"0x{pwr.screen_timeout_seconds:x}",
                "reserved": _hex_bytes(pwr.reserved),
            },
        }
    )

    # Display configs (packet type 0x20 = 32)
    for display in config.displays:
        packets.append(
            {
                "id": "32",  # Decimal string
                "name": "display",
                "fields": {
                    "instance_number": f"0x{display.instance_number:x}",
                    "display_technology": str(display.display_technology),
                    "panel_ic_type": str(display.panel_ic_type),
                    "pixel_width": f"0x{display.pixel_width:x}",
                    "pixel_height": f"0x{display.pixel_height:x}",
                    "active_width_mm": f"0x{display.active_width_mm:x}",
                    "active_height_mm": f"0x{display.active_height_mm:x}",
                    "legacy_tagtype": f"0x{display.tag_type:x}",
                    "rotation": str(display.rotation),
                    "reset_pin": f"0x{display.reset_pin:x}",
                    "busy_pin": f"0x{display.busy_pin:x}",
                    "dc_pin": f"0x{display.dc_pin:x}",
                    "cs_pin": f"0x{display.cs_pin:02x}",
                    "data_pin": f"0x{display.data_pin:x}",
                    "partial_update_support": str(display.partial_update_support),
                    "color_scheme": str(display.color_scheme),
                    "transmission_modes": f"0x{display.transmission_modes:x}",
                    "clk_pin": f"0x{display.clk_pin:x}",
                    # reserved_pins holds cs_pin_2 then reserved_pin_3..8; export the real
                    # values so a JSON round-trip does not zero real hardware pins.
                    **{
                        ("cs_pin_2" if i == 0 else f"reserved_pin_{i + 2}"): f"0x{display.reserved_pins[i]:x}"
                        if i < len(display.reserved_pins)
                        else "0x0"
                        for i in range(7)
                    },
                    "full_update_mC": f"0x{display.full_update_mC:x}",
                    **{name: str(getattr(display, name)) for name in _LAYOUT_FIELDS},
                    "reserved": _hex_bytes(display.reserved),
                },
            }
        )

    # LED configs (packet type 0x21 = 33)
    for led in config.leds:
        packets.append(
            {
                "id": "33",  # Decimal string
                "name": "led",
                "fields": {
                    "instance_number": f"0x{led.instance_number:x}",
                    "led_type": str(led.led_type),
                    "led_1_r": f"0x{led.led_1_r:x}",
                    "led_2_g": f"0x{led.led_2_g:x}",
                    "led_3_b": f"0x{led.led_3_b:x}",
                    "led_4": f"0x{led.led_4:x}",
                    "led_flags": f"0x{led.led_flags:x}",
                    "reserved": "0x0",
                },
            }
        )

    # Sensor configs (packet type 0x23 = 35)
    for sensor in config.sensors:
        packets.append(
            {
                "id": "35",  # Decimal string
                "name": "sensor",
                "fields": {
                    "instance_number": f"0x{sensor.instance_number:x}",
                    "sensor_type": str(sensor.sensor_type),
                    "bus_id": f"0x{sensor.bus_id:x}",
                    "i2c_addr_7bit": f"0x{sensor.i2c_addr_7bit:02x}",
                    "msd_data_start_byte": f"0x{sensor.msd_data_start_byte:x}",
                    "reserved": "0x0",
                },
            }
        )

    # DataBus configs (packet type 0x24 = 36)
    for bus in config.data_buses:
        packets.append(
            {
                "id": "36",  # Decimal string
                "name": "databus",
                "fields": {
                    "instance_number": f"0x{bus.instance_number:x}",
                    "bus_type": str(bus.bus_type),
                    "pin_1": f"0x{bus.pin_1:x}",
                    "pin_2": f"0x{bus.pin_2:x}",
                    "pin_3": f"0x{bus.pin_3:x}",
                    "pin_4": f"0x{bus.pin_4:x}",
                    "pin_5": f"0x{bus.pin_5:x}",
                    "pin_6": f"0x{bus.pin_6:x}",
                    "pin_7": f"0x{bus.pin_7:x}",
                    "bus_speed_hz": f"0x{bus.bus_speed_hz:x}",
                    "bus_flags": f"0x{bus.bus_flags:x}",
                    "pullups": f"0x{bus.pullups:x}",
                    "pulldowns": f"0x{bus.pulldowns:x}",
                    "reserved": "0x0",
                },
            }
        )

    # BinaryInput configs (packet type 0x25 = 37)
    for binary_input in config.binary_inputs:
        packets.append(
            {
                "id": "37",  # Decimal string
                "name": "binary_input",
                "fields": {
                    "instance_number": f"0x{binary_input.instance_number:x}",
                    "input_type": str(binary_input.input_type),
                    "display_as": str(binary_input.display_as),
                    # The 8 input GPIOs (model: reserved_pins) and the pins-used bitmap
                    # (model: input_flags), under the Toolbox's names.
                    **{
                        f"inputpin{i + 1}": f"0x{binary_input.reserved_pins[i]:x}"
                        if i < len(binary_input.reserved_pins)
                        else "0x0"
                        for i in range(8)
                    },
                    "isused": f"0x{binary_input.input_flags:x}",
                    "invert": f"0x{binary_input.invert:x}",
                    "pullups": f"0x{binary_input.pullups:x}",
                    "pulldowns": f"0x{binary_input.pulldowns:x}",
                    "button_data_byte_index": f"0x{binary_input.button_data_byte_index:x}",
                    "power_off_flags": f"0x{binary_input.power_off_flags:x}",
                    "power_off_hold_sec": f"0x{binary_input.power_off_hold_sec:x}",
                    # reserved is the canonical 12-byte tail, including ADC ladder data.
                    "reserved": _hex_bytes(binary_input.reserved),
                },
            }
        )

    # WiFi config (packet type 0x26 = 38)
    if config.wifi_config is not None:
        wifi = config.wifi_config
        packets.append(
            {
                "id": "38",  # Decimal string
                "name": "wifi_config",
                "fields": {
                    "ssid": wifi.ssid_text,
                    "password": wifi.password_text,
                    "encryption_type": str(wifi.encryption_type),
                    "server_url": wifi.server_url_text,
                    "server_port": f"0x{wifi.server_port:x}",
                    "reserved": "0x0",
                },
            }
        )

    # Security config (packet type 0x27 = 39)
    if config.security_config is not None:
        sec = config.security_config
        packets.append(
            {
                "id": "39",
                "name": "security_config",
                "fields": {
                    "encryption_enabled": str(sec.encryption_enabled),
                    "encryption_key": sec.encryption_key.hex(),
                    "session_timeout_seconds": str(sec.session_timeout_seconds),
                    "flags": f"0x{sec.flags:02x}",
                    "reset_pin": f"0x{sec.reset_pin:02x}",
                    "reserved": "0x0",
                },
            }
        )

    # Touch controller configs (packet type 0x28 = 40)
    for tc in config.touch_controllers:
        packets.append(
            {
                "id": "40",
                "name": "touch_controller",
                "fields": {
                    "instance_number": f"0x{tc.instance_number:x}",
                    "touch_ic_type": str(tc.touch_ic_type),
                    "bus_id": f"0x{tc.bus_id:02x}",
                    "i2c_addr_7bit": f"0x{tc.i2c_addr_7bit:02x}",
                    "int_pin": f"0x{tc.int_pin:02x}",
                    "rst_pin": f"0x{tc.rst_pin:02x}",
                    "display_instance": f"0x{tc.display_instance:x}",
                    "flags": f"0x{tc.flags:02x}",
                    "poll_interval_ms": str(tc.poll_interval_ms),
                    "touch_data_start_byte": str(tc.touch_data_start_byte),
                    "enable_pin": f"0x{tc.reserved[0]:02x}",  # model: reserved[0]
                    "reserved": "0x0",
                },
            }
        )

    # Passive buzzer configs (packet type 0x29 = 41)
    for bz in config.buzzers:
        packets.append(
            {
                "id": "41",
                "name": "passive_buzzer",
                "fields": {
                    "instance_number": f"0x{bz.instance_number:x}",
                    "drive_pin": f"0x{bz.drive_pin:x}",
                    "enable_pin": f"0x{bz.enable_pin:02x}",
                    "flags": f"0x{bz.flags:02x}",
                    "duty_percent": str(bz.duty_percent),
                    "reserved": "0x0",
                },
            }
        )

    # NFC configs (packet type 0x2a = 42)
    for nfc in config.nfc_configs:
        packets.append(
            {
                "id": "42",
                "name": "nfc_config",
                "fields": {
                    "instance_number": f"0x{nfc.instance_number:x}",
                    "nfc_ic_type": str(nfc.nfc_ic_type),
                    "bus_instance": f"0x{nfc.bus_instance:x}",
                    "flags": f"0x{nfc.flags:x}",
                    "field_detect_pin": f"0x{nfc.field_detect_pin:02x}",
                    "field_detect_mode": str(nfc.field_detect_mode),
                    "field_detect_active": str(nfc.field_detect_active),
                    "field_detect_debounce_ms": f"0x{nfc.field_detect_debounce_ms:x}",
                    "power_pin": f"0x{nfc.power_pin:02x}",
                    "power_active": str(nfc.power_active),
                    "power_on_delay_ms": f"0x{nfc.power_on_delay_ms:x}",
                    "power_off_delay_ms": f"0x{nfc.power_off_delay_ms:x}",
                    "adv_button_byte_index": str(nfc.adv_button_byte_index),
                    "adv_button_button_id": f"0x{nfc.adv_button_button_id:x}",
                    "reserved_pin_1": f"0x{nfc.reserved_pin_1:x}",
                    "reserved_pin_2": f"0x{nfc.reserved_pin_2:x}",
                    "reserved": "0x0",
                },
            }
        )

    # Flash configs (packet type 0x2b = 43)
    for flash in config.flash_configs:
        miso_pin, wp_pin, hold_pin = flash.reserved[:3].ljust(3, b"\x00")
        packets.append(
            {
                "id": "43",
                "name": "flash_config",
                "fields": {
                    "instance_number": f"0x{flash.instance_number:x}",
                    "flash_ic_type": str(flash.flash_ic_type),
                    "bus_instance": f"0x{flash.bus_instance:x}",
                    "flags": f"0x{flash.flags:x}",
                    "mosi_pin": f"0x{flash.mosi_pin:02x}",
                    "sck_pin": f"0x{flash.sck_pin:02x}",
                    "cs_pin": f"0x{flash.cs_pin:02x}",
                    "power_pin": f"0x{flash.power_pin:02x}",
                    "power_active": str(flash.power_active),
                    "power_on_delay_ms": f"0x{flash.power_on_delay_ms:x}",
                    "power_off_delay_ms": f"0x{flash.power_off_delay_ms:x}",
                    "mode": f"0x{flash.mode:x}",
                    "miso_pin": f"0x{miso_pin:02x}",
                    "wp_pin": f"0x{wp_pin:02x}",
                    "hold_pin": f"0x{hold_pin:02x}",
                    **_flash_tail_to_json(flash),
                },
            }
        )

    # Extended device identity strings (packet type 0x2c = 44)
    if config.data_extended is not None:
        ext = config.data_extended
        packets.append(
            {
                "id": "44",
                "name": "data_extended",
                "fields": {
                    "manufacturer_name": ext.manufacturer_name_text,
                    "model_name": ext.model_name_text,
                    "serial_number": ext.serial_number_text,
                    "friendly_name": ext.friendly_name_text,
                    "device_location": ext.device_location_text,
                    "device_id": ext.device_id_text,
                    "custom_string_1": ext.custom_string_1_text,
                    "custom_string_2": ext.custom_string_2_text,
                    "custom_string_3": ext.custom_string_3_text,
                },
            }
        )

    exported: dict[str, Any] = {
        "version": config.version,
        "minor_version": 1,  # JSON format version (not stored in device)
        "packets": packets,
        "exported_at": datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z"),
        "exported_by": "py-opendisplay",
    }
    if config.length_prefixed_packets:
        # Length-prefixed packets (types 0x80+), verbatim: the library writes them
        # back exactly as the device stored them.
        exported["length_prefixed_packets"] = [
            {"number": packet.number, "id": str(packet.packet_type), "body": _hex_bytes(packet.body)}
            for packet in config.length_prefixed_packets
        ]
    if config.findmy_config_raw is not None:
        # The FindMy packet (0x2D), whole and verbatim: the library does not model it.
        exported["findmy_config_raw"] = _hex_bytes(config.findmy_config_raw)
    if config.unparsed_tail:
        # Packets this library does not recognise, verbatim. Without them an
        # export -> import -> write would delete them from the device.
        exported["unparsed_tail"] = _hex_bytes(config.unparsed_tail)
    return exported


def config_from_json(data: dict[str, Any]) -> GlobalConfig:
    """Import GlobalConfig from JSON dict.

    Parses JSON format from the Open Display Config Builder web tool.

    Args:
        data: JSON data with version and packets

    Returns:
        GlobalConfig instance

    Raises:
        ValueError: If required packets (including at least one display) are missing,
            packet structure is invalid, or ``length_prefixed_packets`` /
            ``unparsed_tail`` are malformed
    """
    system: SystemConfig | None = None
    manufacturer: ManufacturerData | None = None
    power: PowerOption | None = None
    displays: list[DisplayConfig] = []
    leds: list[LedConfig] = []
    sensors: list[SensorData] = []
    data_buses: list[DataBus] = []
    binary_inputs: list[BinaryInputs] = []
    wifi_config: WifiConfig | None = None
    security_config: SecurityConfig | None = None
    touch_controllers: list[TouchController] = []
    buzzers: list[PassiveBuzzer] = []
    nfc_configs: list[NfcConfig] = []
    flash_configs: list[FlashConfig] = []
    data_extended: DataExtended | None = None

    version = data.get("version", 1)
    minor_version = data.get("minor_version", 0)

    for packet in data.get("packets", []):
        packet_id = int(packet.get("id"))  # Parse decimal string ID
        fields = packet.get("fields", {})

        if packet_id == 1:  # 0x01 = system_config
            system = _system_config_from_json(fields)

        elif packet_id == 2:  # 0x02 = manufacturer_data
            manufacturer = ManufacturerData(
                manufacturer_id=_parse_int(fields.get("manufacturer_id", "0")),
                board_type=_parse_int(fields.get("board_type", "0")),
                board_revision=_parse_int(fields.get("board_revision", "0")),
                simple_config_driver_index=_parse_int(fields.get("simple_config_driver_index", "0")),
                simple_config_display_index=_parse_int(fields.get("simple_config_display_index", "0")),
                simple_config_power_index=_parse_int(fields.get("simple_config_power_index", "0")),
                simple_config_configured_at=_parse_int(fields.get("simple_config_configured_at", "0")),
                firmware_flags=_parse_int(fields.get("firmware_flags", "0")),  # absent in web-tool JSON
                reserved=bytes(5),
            )

        elif packet_id == 4:  # 0x04 = power_option
            power = PowerOption(
                power_mode=_parse_int(fields.get("power_mode", "0")),
                battery_capacity_mah=_parse_int(fields.get("battery_capacity_mah", "0")).to_bytes(3, "little"),
                sleep_timeout_ms=_parse_int(fields.get("sleep_timeout_ms", "0")),
                tx_power=_parse_int(fields.get("tx_power", "0")),
                sleep_flags=_parse_int(fields.get("sleep_flags", "0")),
                battery_sense_pin=_parse_int(fields.get("battery_sense_pin", "0xff")),
                battery_sense_enable_pin=_parse_int(fields.get("battery_sense_enable_pin", "0xff")),
                battery_sense_flags=_parse_int(fields.get("battery_sense_flags", "0")),
                capacity_estimator=_parse_int(fields.get("capacity_estimator", "0")),
                voltage_scaling_factor=_parse_int(fields.get("voltage_scaling_factor", "0")),
                deep_sleep_current_ua=_parse_int(fields.get("deep_sleep_current_ua", "0")),
                deep_sleep_time_seconds=_parse_int(fields.get("deep_sleep_time_seconds", "0")),
                charge_enable_pin=_parse_int(fields.get("charge_enable_pin", "0xff")),
                charge_state_pin=_parse_int(fields.get("charge_state_pin", "0xff")),
                charger_flags=_parse_int(fields.get("charger_flags", "0")),
                min_wake_time_seconds=_parse_int(fields.get("min_wake_time_seconds", "0")),
                screen_timeout_seconds=_parse_int(fields.get("screen_timeout_seconds", "0")),
                reserved=_parse_hex_bytes(fields.get("reserved", "0x0"), 4),
            )

        elif packet_id == 32:  # 0x20 = display
            displays.append(
                DisplayConfig(
                    instance_number=_parse_int(fields.get("instance_number", "0")),
                    display_technology=_parse_int(fields.get("display_technology", "0")),
                    panel_ic_type=_parse_int(fields.get("panel_ic_type", "0")),
                    pixel_width=_parse_int(fields.get("pixel_width", "0")),
                    pixel_height=_parse_int(fields.get("pixel_height", "0")),
                    active_width_mm=_parse_int(fields.get("active_width_mm", "0")),
                    active_height_mm=_parse_int(fields.get("active_height_mm", "0")),
                    tag_type=_parse_int(fields.get("legacy_tagtype", "0")),
                    rotation=_parse_int(fields.get("rotation", "0")),
                    reset_pin=_parse_int(fields.get("reset_pin", "0xff")),
                    busy_pin=_parse_int(fields.get("busy_pin", "0xff")),
                    dc_pin=_parse_int(fields.get("dc_pin", "0xff")),
                    cs_pin=_parse_int(fields.get("cs_pin", "0xff")),
                    data_pin=_parse_int(fields.get("data_pin", "0xff")),
                    partial_update_support=_parse_int(fields.get("partial_update_support", "0")),
                    color_scheme=_parse_int(fields.get("color_scheme", "0")),
                    transmission_modes=_parse_int(fields.get("transmission_modes", "0")),
                    clk_pin=_parse_int(fields.get("clk_pin", "0xff")),
                    reserved_pins=bytes(
                        [_parse_int(_renamed(fields, "cs_pin_2", "reserved_pin_2")) & 0xFF]
                        + [_parse_int(fields.get(f"reserved_pin_{i}", "0")) & 0xFF for i in range(3, 9)]
                    ),
                    full_update_mC=_parse_int(fields.get("full_update_mC", "0")),
                    **_display_layout_fields(fields),
                )
            )

        elif packet_id == 33:  # 0x21 = led
            leds.append(
                LedConfig(
                    instance_number=_parse_int(fields.get("instance_number", "0")),
                    led_type=_parse_int(fields.get("led_type", "0")),
                    led_1_r=_parse_int(fields.get("led_1_r", "0")),
                    led_2_g=_parse_int(fields.get("led_2_g", "0")),
                    led_3_b=_parse_int(fields.get("led_3_b", "0")),
                    led_4=_parse_int(fields.get("led_4", "0")),
                    led_flags=_parse_int(fields.get("led_flags", "0")),
                    reserved=bytes(15),  # Fixed size
                )
            )

        elif packet_id == 35:  # 0x23 = sensor
            sensors.append(
                SensorData(
                    instance_number=_parse_int(fields.get("instance_number", "0")),
                    sensor_type=_parse_int(fields.get("sensor_type", "0")),
                    bus_id=_parse_int(fields.get("bus_id", "0")),
                    i2c_addr_7bit=_parse_int(fields.get("i2c_addr_7bit", "0")),
                    msd_data_start_byte=_parse_int(fields.get("msd_data_start_byte", "0")),
                    reserved=bytes(24),  # Fixed size
                )
            )

        elif packet_id == 36:  # 0x24 = databus
            data_buses.append(
                DataBus(
                    instance_number=_parse_int(fields.get("instance_number", "0")),
                    bus_type=_parse_int(fields.get("bus_type", "0")),
                    pin_1=_parse_int(fields.get("pin_1", "0xff")),
                    pin_2=_parse_int(fields.get("pin_2", "0xff")),
                    pin_3=_parse_int(fields.get("pin_3", "0xff")),
                    pin_4=_parse_int(fields.get("pin_4", "0xff")),
                    pin_5=_parse_int(fields.get("pin_5", "0xff")),
                    pin_6=_parse_int(fields.get("pin_6", "0xff")),
                    pin_7=_parse_int(fields.get("pin_7", "0xff")),
                    bus_speed_hz=_parse_int(fields.get("bus_speed_hz", "0")),
                    bus_flags=_parse_int(fields.get("bus_flags", "0")),
                    pullups=_parse_int(fields.get("pullups", "0")),
                    pulldowns=_parse_int(fields.get("pulldowns", "0")),
                    reserved=bytes(14),  # Fixed size
                )
            )

        elif packet_id == 37:  # 0x25 = binary_input
            binary_inputs.append(
                BinaryInputs(
                    instance_number=_parse_int(fields.get("instance_number", "0")),
                    input_type=_parse_int(fields.get("input_type", "0")),
                    display_as=_parse_int(fields.get("display_as", "0")),
                    reserved_pins=bytes(
                        _parse_int(_renamed(fields, f"inputpin{i}", f"reserved_pin_{i}")) & 0xFF for i in range(1, 9)
                    ),
                    input_flags=_parse_int(_renamed(fields, "isused", "input_flags")),
                    invert=_parse_int(fields.get("invert", "0")),
                    pullups=_parse_int(fields.get("pullups", "0")),
                    pulldowns=_parse_int(fields.get("pulldowns", "0")),
                    button_data_byte_index=_parse_int(fields.get("button_data_byte_index", "0")),
                    power_off_flags=_parse_int(fields.get("power_off_flags", "0")),
                    power_off_hold_sec=_parse_int(fields.get("power_off_hold_sec", "0")),
                    reserved=_parse_hex_bytes(fields.get("reserved", "0x0"), 12),
                )
            )

        elif packet_id == 38:  # 0x26 = wifi_config
            wifi_config = WifiConfig.from_strings(
                ssid=str(fields.get("ssid", "")),
                password=str(fields.get("password", "")),
                encryption_type=_parse_int(fields.get("encryption_type", "0")),
                server_url=str(fields.get("server_url", "")),
                server_port=_parse_int(fields.get("server_port", "2446")),
            )

        elif packet_id == 39:  # 0x27 = security_config
            security_config = SecurityConfig(
                encryption_enabled=_parse_int(fields.get("encryption_enabled", "0")),
                encryption_key=_parse_encryption_key(fields.get("encryption_key")),
                session_timeout_seconds=_parse_int(fields.get("session_timeout_seconds", "0")),
                flags=_parse_int(fields.get("flags", "0")),
                reset_pin=_parse_int(fields.get("reset_pin", "0xff")),
                reserved=bytes(43),
            )

        elif packet_id == 40:  # 0x28 = touch_controller
            touch_controllers.append(
                TouchController(
                    instance_number=_parse_int(fields.get("instance_number", "0")),
                    touch_ic_type=_parse_int(fields.get("touch_ic_type", "0")),
                    bus_id=_parse_int(fields.get("bus_id", "0xff")),
                    i2c_addr_7bit=_parse_int(fields.get("i2c_addr_7bit", "0")),
                    int_pin=_parse_int(fields.get("int_pin", "0xff")),
                    rst_pin=_parse_int(fields.get("rst_pin", "0xff")),
                    display_instance=_parse_int(fields.get("display_instance", "0")),
                    flags=_parse_int(fields.get("flags", "0")),
                    poll_interval_ms=_parse_int(fields.get("poll_interval_ms", "0")),
                    touch_data_start_byte=_parse_int(fields.get("touch_data_start_byte", "0")),
                    # enable_pin is reserved[0] in the model
                    reserved=bytes([_parse_int(fields.get("enable_pin", "0")) & 0xFF]) + bytes(20),
                )
            )

        elif packet_id == 41:  # 0x29 = passive_buzzer
            buzzers.append(
                PassiveBuzzer(
                    instance_number=_parse_int(fields.get("instance_number", "0")),
                    drive_pin=_parse_int(fields.get("drive_pin", "0")),
                    enable_pin=_parse_int(fields.get("enable_pin", "0xff")),
                    flags=_parse_int(fields.get("flags", "0")),
                    duty_percent=_parse_int(fields.get("duty_percent", "0")),
                    reserved=bytes(27),
                )
            )

        elif packet_id == 42:  # 0x2a = nfc_config
            nfc_configs.append(
                NfcConfig(
                    instance_number=_parse_int(fields.get("instance_number", "0")),
                    nfc_ic_type=_parse_int(fields.get("nfc_ic_type", "0")),
                    bus_instance=_parse_int(fields.get("bus_instance", "0")),
                    flags=_parse_int(fields.get("flags", "0")),
                    field_detect_pin=_parse_int(fields.get("field_detect_pin", "0xff")),
                    field_detect_mode=_parse_int(fields.get("field_detect_mode", "0")),
                    field_detect_active=_parse_int(fields.get("field_detect_active", "0")),
                    field_detect_debounce_ms=_parse_int(fields.get("field_detect_debounce_ms", "0")),
                    power_pin=_parse_int(fields.get("power_pin", "0xff")),
                    power_active=_parse_int(fields.get("power_active", "0")),
                    power_on_delay_ms=_parse_int(fields.get("power_on_delay_ms", "0")),
                    power_off_delay_ms=_parse_int(fields.get("power_off_delay_ms", "0")),
                    adv_button_byte_index=_parse_int(fields.get("adv_button_byte_index", "0")),
                    adv_button_button_id=_parse_int(fields.get("adv_button_button_id", "0")),
                    reserved_pin_1=_parse_int(fields.get("reserved_pin_1", "0")),
                    reserved_pin_2=_parse_int(fields.get("reserved_pin_2", "0")),
                    reserved=bytes(16),
                )
            )

        elif packet_id == 43:  # 0x2b = flash_config
            flash_configs.append(
                FlashConfig(
                    instance_number=_parse_int(fields.get("instance_number", "0")),
                    flash_ic_type=_parse_int(fields.get("flash_ic_type", "0")),
                    bus_instance=_parse_int(fields.get("bus_instance", "0")),
                    flags=_parse_int(fields.get("flags", "0")),
                    mosi_pin=_parse_int(fields.get("mosi_pin", "0xff")),
                    sck_pin=_parse_int(fields.get("sck_pin", "0xff")),
                    cs_pin=_parse_int(fields.get("cs_pin", "0xff")),
                    power_pin=_parse_int(fields.get("power_pin", "0xff")),
                    power_active=_parse_int(fields.get("power_active", "0")),
                    power_on_delay_ms=_parse_int(fields.get("power_on_delay_ms", "0")),
                    power_off_delay_ms=_parse_int(fields.get("power_off_delay_ms", "0")),
                    mode=_parse_int(fields.get("mode", "0")),
                    reserved=_flash_tail_from_json(fields),
                )
            )

        elif packet_id == 44:  # 0x2c = data_extended
            data_extended = DataExtended.from_strings(
                manufacturer_name=str(fields.get("manufacturer_name", "")),
                model_name=str(fields.get("model_name", "")),
                serial_number=str(fields.get("serial_number", "")),
                friendly_name=str(fields.get("friendly_name", "")),
                device_location=str(fields.get("device_location", "")),
                device_id=str(fields.get("device_id", "")),
                custom_string_1=str(fields.get("custom_string_1", "")),
                custom_string_2=str(fields.get("custom_string_2", "")),
                custom_string_3=str(fields.get("custom_string_3", "")),
            )

    missing_required = []
    if system is None:
        missing_required.append("system")
    if manufacturer is None:
        missing_required.append("manufacturer")
    if power is None:
        missing_required.append("power")
    if not displays:
        missing_required.append("display")
    if missing_required:
        raise ValueError("Missing required packet(s): " + ", ".join(missing_required))

    assert system is not None
    assert manufacturer is not None
    assert power is not None

    return GlobalConfig(
        system=system,
        manufacturer=manufacturer,
        power=power,
        displays=displays,
        leds=leds,
        sensors=sensors,
        data_buses=data_buses,
        binary_inputs=binary_inputs,
        wifi_config=wifi_config,
        security_config=security_config,
        touch_controllers=touch_controllers,
        buzzers=buzzers,
        nfc_configs=nfc_configs,
        flash_configs=flash_configs,
        data_extended=data_extended,
        findmy_config_raw=_parse_findmy_raw(data.get("findmy_config_raw")),
        length_prefixed_packets=_parse_length_prefixed_packets(data.get("length_prefixed_packets")),
        unparsed_tail=_parse_unparsed_tail(data.get("unparsed_tail")),
        version=version,
        minor_version=minor_version,
        loaded=True,
    )
