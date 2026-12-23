"""TLV configuration data structures.

These dataclasses map directly to the firmware's TLV packet structures.
Reference: OpenDisplayFirmware/src/structs.h
"""

from __future__ import annotations

import logging
import math
import struct
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from typing import ClassVar, TypeVar

from .advertisement import SHT40_DEFAULT_MSD_START
from .enums import (
    ActiveLevel,
    BinaryInputType,
    BoardManufacturer,
    BusType,
    CapacityEstimator,
    ColorScheme,
    DIYBoardType,
    FlashIcType,
    ICType,
    LedType,
    NfcFieldDetectMode,
    NfcIcType,
    OpenDisplayBoardType,
    PowerMode,
    Rotation,
    SeeedBoardType,
    SensorType,
    SolumBoardType,
    TouchIcType,
    WaveshareBoardType,
    WifiEncryption,
    get_board_type_name,
    get_manufacturer_name,
)
from .frame_layout import FrameLayout
from .panel_drive import (
    PACKET_TYPE_ACTION_TABLE,
    PACKET_TYPE_DISPLAY_CALIBRATION,
    PACKET_TYPE_DISPLAY_CONTROLLER,
    PACKET_TYPE_DISPLAY_LUT,
    PACKET_TYPE_DISPLAY_MODE,
    PACKET_TYPE_DISPLAY_PANEL,
    DisplayCalibration,
    DisplayLut,
    DisplayMode,
    DisplayPanel,
    LengthPrefixedPacket,
)

# ManufacturerData.firmware_flags (0x02 byte 16, structs 2.15).
FW_FLAG_THIRD_PARTY = 0x01  # OD_FW_FLAG_THIRD_PARTY: the display does not run OpenDisplay firmware
FW_FLAG_CONFIG_READ_ONLY = 0x02  # OD_FW_FLAG_CONFIG_READ_ONLY: config writes are refused

_LOGGER = logging.getLogger(__name__)

_P = TypeVar("_P")


def _encode_c_string(value: str, size: int) -> bytes:
    """Encode string into fixed-size null-padded C string bytes."""
    encoded = value.encode("utf-8")
    return encoded[:size].ljust(size, b"\x00")


def _encode_whole(name: str, value: str, size: int) -> bytes:
    """Encode a string that is useless when cut.

    Raises:
        ValueError: It has more than ``size`` bytes.
    """
    encoded = value.encode("utf-8")
    if len(encoded) > size:
        raise ValueError(f"The {name} has {len(encoded)} bytes; at most {size} fit")
    return encoded.ljust(32, b"\x00")


def _decode_c_string(value: bytes) -> str:
    """Decode fixed-size C string bytes (truncate at first null byte)."""
    return value.split(b"\x00", 1)[0].decode("utf-8", errors="replace")


@dataclass
class SystemConfig:
    """System configuration (TLV packet type 0x01).

    Size: 22 bytes (packed struct from firmware)
    """

    ic_type: int  # uint16
    communication_modes: int  # uint8 bitfield
    device_flags: int  # uint8 bitfield
    pwr_pin: int  # uint8 (0xFF = none)
    reserved: bytes = b""  # 15 bytes; empty = all zero
    pwr_pin_2: int = 0xFF  # uint8 (0xFF = firmware default)
    pwr_pin_3: int = 0xFF  # uint8 (0xFF = firmware default)

    @property
    def has_pwr_pin(self) -> bool:
        """Check if device has external power management pin (DEVICE_FLAG_PWR_PIN)."""
        return bool(self.device_flags & 0x01)

    @property
    def needs_xiaoinit(self) -> bool:
        """Check if xiaoinit() should be called after config load - nRF52840 only (DEVICE_FLAG_XIAOINIT)."""
        return bool(self.device_flags & 0x02)

    @property
    def needs_ws_pp_init(self) -> bool:
        """Check if Waveshare PhotoPainter power-on init should be called (DEVICE_FLAG_WS_PP_INIT)."""
        return bool(self.device_flags & 0x04)

    @property
    def has_pwr_latch(self) -> bool:
        """Self-holding MOSFET latch on ``pwr_pin_2``, optional shutdown button on ``pwr_pin_3`` (bit 3)."""
        return bool(self.device_flags & 0x08)

    @property
    def has_pwr_latch_dff(self) -> bool:
        """74AHC1G79 D-flip-flop latch: ``pwr_pin_2`` = D, ``pwr_pin_3`` = CP; 0x0052 releases it (bit 4)."""
        return bool(self.device_flags & 0x10)

    @property
    def needs_nm420_init(self) -> bool:
        """RockBase NM-EPD-420 low-power init (bit 5, firmware 3.0)."""
        return bool(self.device_flags & 0x20)

    @property
    def pwr_pin_active_low(self) -> bool:
        """``pwr_pin`` switches the panel rail on when driven LOW, a P-MOSFET high-side switch (bit 6).

        Provisional (Firmware_Unified PROTOCOL_CHANGES_3.0 row 11): only the Telink target honours
        it so far; ESP32, Nordic and BG22 still drive ``pwr_pin`` HIGH.
        """
        return bool(self.device_flags & 0x40)

    @property
    def channel_sounding(self) -> bool:
        """BLE Channel Sounding reflector on nRF54L firmware (bit 7, protocol structs 2.7)."""
        return bool(self.device_flags & 0x80)

    @property
    def ic_type_enum(self) -> ICType | int:
        """Get IC type as enum, or raw int if unknown."""
        try:
            return ICType(self.ic_type)
        except ValueError:
            return self.ic_type

    SIZE: ClassVar[int] = 22

    @classmethod
    def from_bytes(cls, data: bytes) -> SystemConfig:
        """Parse from TLV packet data."""
        if len(data) < cls.SIZE:
            raise ValueError(f"Invalid SystemConfig size: {len(data)} < {cls.SIZE}")

        return cls(
            ic_type=int.from_bytes(data[0:2], "little"),
            communication_modes=data[2],
            device_flags=data[3],
            pwr_pin=data[4],
            reserved=data[5:20],
            pwr_pin_2=data[20],
            pwr_pin_3=data[21],
        )


@dataclass
class ManufacturerData:
    """Manufacturer data (TLV packet type 0x02).

    Size: 22 bytes (packed struct from firmware)
    """

    manufacturer_id: int  # uint16
    board_type: int  # uint8
    board_revision: int  # uint8
    reserved: bytes = b""  # bytes 17-21 (5); empty = all zero
    simple_config_driver_index: int = 0  # uint16 (1-based; 0 = not set)
    simple_config_display_index: int = 0  # uint16 (1-based; 0 = not set)
    simple_config_power_index: int = 0  # uint16 (1-based; 0 = not set)
    simple_config_configured_at: int = 0  # uint48 LE: Unix timestamp (seconds) when applied
    # Byte 16 (structs 2.15): bit 0 THIRD_PARTY, bit 1 CONFIG_READ_ONLY (opendisplay_protocol.h § 11.7).
    firmware_flags: int = 0

    @property
    def third_party_flag(self) -> bool:
        """``firmware_flags`` bit 0, THIRD_PARTY.

        READ_IDENT ``fw_target`` outranks it: on OpenDisplay firmware it is a copied config.
        """
        return bool(self.firmware_flags & FW_FLAG_THIRD_PARTY)

    @property
    def config_read_only(self) -> bool:
        """``firmware_flags`` bit 1: config writes are refused (third-party firmware, or a locked config)."""
        return bool(self.firmware_flags & FW_FLAG_CONFIG_READ_ONLY)

    @property
    def manufacturer_id_enum(self) -> BoardManufacturer | int:
        """Get manufacturer ID as enum, or raw int if unknown."""
        try:
            return BoardManufacturer(self.manufacturer_id)
        except ValueError:
            return self.manufacturer_id

    @property
    def manufacturer_name(self) -> str | None:
        """Get canonical manufacturer name, if known."""
        return get_manufacturer_name(self.manufacturer_id)

    @property
    def board_type_enum(
        self,
    ) -> DIYBoardType | SeeedBoardType | SolumBoardType | WaveshareBoardType | OpenDisplayBoardType | int:
        """Get board type as manufacturer-specific enum, or raw int if unknown."""
        manufacturer = self.manufacturer_id_enum
        if not isinstance(manufacturer, BoardManufacturer):
            return self.board_type

        try:
            if manufacturer == BoardManufacturer.DIY:
                return DIYBoardType(self.board_type)
            if manufacturer == BoardManufacturer.SEEED:
                return SeeedBoardType(self.board_type)
            if manufacturer == BoardManufacturer.WAVESHARE:
                return WaveshareBoardType(self.board_type)
            if manufacturer == BoardManufacturer.SOLUM:
                return SolumBoardType(self.board_type)
            if manufacturer == BoardManufacturer.OPENDISPLAY:
                return OpenDisplayBoardType(self.board_type)
        except ValueError:
            return self.board_type

        return self.board_type

    @property
    def board_type_name(self) -> str | None:
        """Get human-readable board type name for this manufacturer, if known."""
        return get_board_type_name(self.manufacturer_id, self.board_type)

    SIZE: ClassVar[int] = 22

    @classmethod
    def from_bytes(cls, data: bytes) -> ManufacturerData:
        """Parse from TLV packet data."""
        if len(data) < cls.SIZE:
            raise ValueError(f"Invalid ManufacturerData size: {len(data)} < {cls.SIZE}")

        return cls(
            manufacturer_id=int.from_bytes(data[0:2], "little"),
            board_type=data[2],
            board_revision=data[3],
            simple_config_driver_index=int.from_bytes(data[4:6], "little"),
            simple_config_display_index=int.from_bytes(data[6:8], "little"),
            simple_config_power_index=int.from_bytes(data[8:10], "little"),
            simple_config_configured_at=int.from_bytes(data[10:16], "little"),
            firmware_flags=data[16],
            reserved=data[17:22],
        )


@dataclass
class PowerOption:
    """Power configuration (TLV packet type 0x04).

    Size: 30 bytes (packed struct from firmware)
    """

    power_mode: int  # uint8
    battery_capacity_mah: bytes  # 3 bytes (24-bit little-endian)
    sleep_timeout_ms: int  # uint16
    tx_power: int  # uint8
    sleep_flags: int  # uint8 bitfield
    battery_sense_pin: int  # uint8 (0xFF = none)
    battery_sense_enable_pin: int  # uint8 (0xFF = none)
    battery_sense_flags: int  # uint8 bitfield
    capacity_estimator: int  # uint8
    voltage_scaling_factor: int  # uint16
    deep_sleep_current_ua: int  # uint32
    deep_sleep_time_seconds: int  # uint16
    # Offsets 20-25 were formerly part of the 10-byte reserved blob; firmware
    # now uses them for named fields (BQ25616 charger control + wake/screen).
    charge_enable_pin: int  # uint8 (BQ25616 CE; 0/0xFF = unused)
    charge_state_pin: int  # uint8 (0/0xFF = unused)
    charger_flags: int  # uint8 bitfield (bit0/bit1 active-low)
    min_wake_time_seconds: int  # uint16 (0 -> firmware default 120 s)
    screen_timeout_seconds: int  # uint8 EPD keep-alive; fw clamps to 30, forced 0 on AXP2101
    reserved: bytes = b""  # 4 bytes (offsets 26-29); empty = all zero

    @property
    def battery_mah(self) -> int:
        """Get battery capacity in mAh (converts 3-byte little-endian to integer)."""
        return int.from_bytes(self.battery_capacity_mah[:3], "little")

    @property
    def power_mode_enum(self) -> PowerMode | int:
        """Get power mode as enum, or raw int if unknown."""
        try:
            return PowerMode(self.power_mode)
        except ValueError:
            return self.power_mode

    @property
    def deep_sleep_enabled(self) -> bool:
        """Return True if the device is configured for deep sleep.

        Mirrors the firmware's own sleep-entry condition: battery power mode
        (PowerMode.BATTERY) with a non-zero timer-wake interval.
        """
        return self.power_mode == PowerMode.BATTERY and self.deep_sleep_time_seconds > 0

    @property
    def capacity_estimator_enum(self) -> CapacityEstimator | int:
        """Get battery chemistry estimator as enum, or raw int if unknown."""
        try:
            return CapacityEstimator(self.capacity_estimator)
        except ValueError:
            return self.capacity_estimator

    @property
    def has_battery_sense(self) -> bool:
        """Return True if device has a battery sense circuit."""
        return self.battery_sense_pin != 0xFF

    SIZE: ClassVar[int] = 30

    @classmethod
    def from_bytes(cls, data: bytes) -> PowerOption:
        """Parse from TLV packet data."""
        if len(data) < cls.SIZE:
            raise ValueError(f"Invalid PowerOption size: {len(data)} < {cls.SIZE}")

        return cls(
            power_mode=data[0],
            battery_capacity_mah=data[1:4],
            sleep_timeout_ms=int.from_bytes(data[4:6], "little"),
            tx_power=data[6],
            sleep_flags=data[7],
            battery_sense_pin=data[8],
            battery_sense_enable_pin=data[9],
            battery_sense_flags=data[10],
            capacity_estimator=data[11],
            voltage_scaling_factor=int.from_bytes(data[12:14], "little"),
            deep_sleep_current_ua=int.from_bytes(data[14:18], "little"),
            deep_sleep_time_seconds=int.from_bytes(data[18:20], "little"),
            charge_enable_pin=data[20],
            charge_state_pin=data[21],
            charger_flags=data[22],
            min_wake_time_seconds=int.from_bytes(data[23:25], "little"),
            screen_timeout_seconds=data[25],
            reserved=data[26:30],
        )


@dataclass
class DisplayConfig:  # pylint: disable=too-many-instance-attributes
    """Display configuration (TLV packet type 0x20, repeatable max 4).

    Size: 46 bytes (packed struct from firmware)
    """

    instance_number: int  # uint8 (0-3)
    display_technology: int  # uint8
    panel_ic_type: int  # uint16
    pixel_width: int  # uint16
    pixel_height: int  # uint16
    active_width_mm: int  # uint16
    active_height_mm: int  # uint16
    tag_type: int  # uint16 (legacy)
    rotation: int  # uint8 (degrees)
    reset_pin: int  # uint8 (0xFF = none)
    busy_pin: int  # uint8 (0xFF = none)
    dc_pin: int  # uint8 (0xFF = none)
    cs_pin: int  # uint8 (0xFF = none)
    data_pin: int  # uint8
    partial_update_support: int  # uint8
    color_scheme: int  # uint8
    transmission_modes: int  # uint8 bitfield
    clk_pin: int  # uint8
    reserved_pins: bytes  # 7 reserved pins
    full_update_mC: int  # uint16 (milli-coulombs per full update)
    reserved: bytes = b""  # 4 bytes (offsets 42-45); a reader must refuse non-zero ones; empty = all zero
    # Frame layout (protocol structs 2.5, offsets 33-41): the byte order the panel takes.
    frame_split: int = 0  # uint8, FrameSplit
    frame_scan: int = 0  # uint8, FrameScan bits
    part_width: int = 0  # uint16 LE, px; 0 = pixel_width / parts
    part_stride: int = 0  # uint16 LE, px; 0 = part_width
    plane_invert: int = 0  # uint8, PlaneInvert bits
    pixel_pack: int = 0  # uint8, PixelPack
    row_order: int = 0  # uint8, RowOrder

    @property
    def frame_layout(self) -> FrameLayout:
        """The frame layout fields, unchecked (``FrameLayout.check_defined`` refuses bad ones)."""
        return FrameLayout.from_display(self)

    @property
    def supports_streaming_decompression(self) -> bool:
        """Check if display supports streaming decompression (bit 0x01).

        Bit 0x01 has been repurposed over time: RAW → ZIPXL → streaming
        decompression. On current devices it means the firmware inflates
        compressed uploads through a streaming decompressor (no whole-blob
        buffer, so no 50 KB size cap; zlib window <= 9 bits). Post-2.0
        device configs may set only this bit, without TRANSMISSION_MODE_ZIP.
        """
        return bool(self.transmission_modes & 0x01)

    @property
    def supports_zipxl(self) -> bool:
        """Deprecated alias for supports_streaming_decompression (bit 0x01 was previously named ZIPXL)."""
        return self.supports_streaming_decompression

    @property
    def supports_raw(self) -> bool:
        """Deprecated alias for supports_streaming_decompression (bit 0x01 was originally named RAW)."""
        return self.supports_streaming_decompression

    @property
    def supports_zip(self) -> bool:
        """Check if display supports ZIP compressed transmission (bit 0x02).

        The pre-2.0 convention: firmware <= 1.81 only accepts a compressed
        START when this bit is set (NACKs it otherwise), and its buffered
        decompressor holds the whole compressed blob in RAM (hence the 50 KB
        cap). Pre-2.0 device configs may set only this bit.
        """
        return bool(self.transmission_modes & 0x02)

    @property
    def supports_g5(self) -> bool:
        """Check if display supports Group 5 compression (TRANSMISSION_MODE_G5)."""
        return bool(self.transmission_modes & 0x04)

    @property
    def supports_direct_write(self) -> bool:
        """Check if display supports direct write mode - bufferless (TRANSMISSION_MODE_DIRECT_WRITE)."""
        return bool(self.transmission_modes & 0x08)

    @property
    def supports_pipe_write(self) -> bool:
        """Check if display advertises sliding-window PIPE_WRITE (bit 0x10).

        Hard pre-flight gate: uploads only attempt a 0x0080 probe when this bit
        is set (full pipe in ``Uploader.execute_upload``; pipe-partial additionally in
        ``_maybe_upload_partial``). Firmware echoes the STORED TLV, so a device
        flashed with pipe-capable firmware but an older config will not set the
        bit and stays on the legacy path until its config is updated. When the
        gate passes, the 0x0080 negotiation remains authoritative for the
        transfer parameters.
        """
        return bool(self.transmission_modes & 0x10)

    @property
    def no_boot_text(self) -> bool:
        """Check if display should suppress boot text (TRANSMISSION_MODE_NO_BOOT_TEXT)."""
        return bool(self.transmission_modes & 0x80)

    @property
    def screen_diagonal_inches(self) -> float | None:
        """Get physical screen diagonal in inches if dimensions are known."""
        if self.active_width_mm <= 0 or self.active_height_mm <= 0:
            return None
        diagonal_mm = math.hypot(self.active_width_mm, self.active_height_mm)
        return diagonal_mm / 25.4

    @property
    def ppi(self) -> float | None:
        """Get pixel density in pixels per inch if the physical size is known.

        Measured along the diagonal, so it does not depend on panel orientation.
        """
        diagonal_inches = self.screen_diagonal_inches
        if diagonal_inches is None:
            return None
        return math.hypot(self.pixel_width, self.pixel_height) / diagonal_inches

    @property
    def color_scheme_enum(self) -> ColorScheme | int:
        """Get color scheme as enum, or raw int if unknown."""
        try:
            return ColorScheme.from_value(self.color_scheme)
        except ValueError:
            return self.color_scheme

    @property
    def rotation_enum(self) -> Rotation | int:
        """Get rotation as enum, or raw int if unknown.

        Firmware stores rotation as an index (0=0°, 1=90°, 2=180°, 3=270°).
        """
        _INDEX_TO_ROTATION = {
            0: Rotation.ROTATE_0,
            1: Rotation.ROTATE_90,
            2: Rotation.ROTATE_180,
            3: Rotation.ROTATE_270,
        }
        try:
            return Rotation(self.rotation)
        except ValueError:
            return _INDEX_TO_ROTATION.get(self.rotation, self.rotation)

    SIZE: ClassVar[int] = 46

    @classmethod
    def from_bytes(cls, data: bytes) -> DisplayConfig:
        """Parse from TLV packet data."""
        if len(data) < cls.SIZE:
            raise ValueError(f"Invalid DisplayConfig size: {len(data)} < {cls.SIZE}")

        return cls(
            instance_number=data[0],
            display_technology=data[1],
            panel_ic_type=int.from_bytes(data[2:4], "little"),
            pixel_width=int.from_bytes(data[4:6], "little"),
            pixel_height=int.from_bytes(data[6:8], "little"),
            active_width_mm=int.from_bytes(data[8:10], "little"),
            active_height_mm=int.from_bytes(data[10:12], "little"),
            tag_type=int.from_bytes(data[12:14], "little"),
            rotation=data[14],
            reset_pin=data[15],
            busy_pin=data[16],
            dc_pin=data[17],
            cs_pin=data[18],
            data_pin=data[19],
            partial_update_support=data[20],
            color_scheme=data[21],
            transmission_modes=data[22],
            clk_pin=data[23],
            reserved_pins=data[24:31],  # pins 2-8
            full_update_mC=int.from_bytes(data[31:33], "little"),
            frame_split=data[33],
            frame_scan=data[34],
            part_width=int.from_bytes(data[35:37], "little"),
            part_stride=int.from_bytes(data[37:39], "little"),
            plane_invert=data[39],
            pixel_pack=data[40],
            row_order=data[41],
            reserved=data[42:46],
        )


@dataclass
class LedConfig:
    """LED configuration (TLV packet type 0x21, repeatable max 4).

    Size: 22 bytes (packed struct from firmware)
    """

    instance_number: int  # uint8
    led_type: int  # uint8
    led_1_r: int  # uint8 (red channel pin)
    led_2_g: int  # uint8 (green channel pin)
    led_3_b: int  # uint8 (blue channel pin)
    led_4: int  # uint8 (4th channel pin)
    led_flags: int  # uint8 bitfield
    reserved: bytes = b""  # 15 bytes; empty = all zero

    @property
    def led_type_enum(self) -> LedType | int:
        """Get LED type as enum, or raw int if unknown."""
        try:
            return LedType(self.led_type)
        except ValueError:
            return self.led_type

    SIZE: ClassVar[int] = 22

    @classmethod
    def from_bytes(cls, data: bytes) -> LedConfig:
        """Parse from TLV packet data."""
        if len(data) < cls.SIZE:
            raise ValueError(f"Invalid LedConfig size: {len(data)} < {cls.SIZE}")

        return cls(
            instance_number=data[0],
            led_type=data[1],
            led_1_r=data[2],
            led_2_g=data[3],
            led_3_b=data[4],
            led_4=data[5],
            led_flags=data[6],
            reserved=data[7:22],
        )


@dataclass
class SensorData:
    """Sensor configuration (TLV packet type 0x23, repeatable max 4).

    Size: 30 bytes (packed struct from firmware)
    """

    instance_number: int  # uint8
    sensor_type: int  # uint16
    bus_id: int  # uint8
    i2c_addr_7bit: int = 0  # uint8 (0/0xFF = auto/default)
    msd_data_start_byte: int = 0  # uint8: start byte in dynamicreturndata
    reserved: bytes = b""  # 24 bytes

    @property
    def sensor_type_enum(self) -> SensorType | int:
        """Get sensor type as enum, or raw int if unknown."""
        try:
            return SensorType(self.sensor_type)
        except ValueError:
            return self.sensor_type

    @property
    def sht40_msd_start_byte(self) -> int:
        """Offset of this SHT40's readings in the advertisement's dynamic block.

        Mirrors the firmware's sht40_msd_start(): 0 and 0xFF both mean "use the
        default slot", so callers never have to re-derive that rule.

        The AHT20 (firmware 3.2) follows the same rule and format. The fuel gauges (BQ27220, NPM1300)
        read msd_data_start_byte literally -- 0 means byte 0, and 0xFF means
        "do not publish" -- so they must not use this property.
        """
        if self.msd_data_start_byte in (0, 0xFF):
            return SHT40_DEFAULT_MSD_START
        return self.msd_data_start_byte

    SIZE: ClassVar[int] = 30

    @classmethod
    def from_bytes(cls, data: bytes) -> SensorData:
        """Parse from TLV packet data."""
        if len(data) < cls.SIZE:
            raise ValueError(f"Invalid SensorData size: {len(data)} < {cls.SIZE}")

        return cls(
            instance_number=data[0],
            sensor_type=int.from_bytes(data[1:3], "little"),
            bus_id=data[3],
            i2c_addr_7bit=data[4],
            msd_data_start_byte=data[5],
            reserved=data[6:30],
        )


@dataclass
class DataBus:
    """Data bus configuration (TLV packet type 0x24, repeatable max 4).

    Size: 30 bytes (packed struct from firmware)
    """

    instance_number: int  # uint8
    bus_type: int  # uint8
    pin_1: int  # uint8 (SCL for I2C)
    pin_2: int  # uint8 (SDA for I2C)
    pin_3: int  # uint8
    pin_4: int  # uint8
    pin_5: int  # uint8
    pin_6: int  # uint8
    pin_7: int  # uint8
    bus_speed_hz: int  # uint32
    bus_flags: int  # uint8 bitfield
    pullups: int  # uint8 bitfield
    pulldowns: int  # uint8 bitfield
    reserved: bytes = b""  # 14 bytes; empty = all zero

    SIZE: ClassVar[int] = 30

    @classmethod
    def from_bytes(cls, data: bytes) -> DataBus:
        """Parse from TLV packet data."""
        if len(data) < cls.SIZE:
            raise ValueError(f"Invalid DataBus size: {len(data)} < {cls.SIZE}")

        return cls(
            instance_number=data[0],
            bus_type=data[1],
            pin_1=data[2],
            pin_2=data[3],
            pin_3=data[4],
            pin_4=data[5],
            pin_5=data[6],
            pin_6=data[7],
            pin_7=data[8],
            bus_speed_hz=int.from_bytes(data[9:13], "little"),
            bus_flags=data[13],
            pullups=data[14],
            pulldowns=data[15],
            reserved=data[16:30],
        )

    @property
    def bus_type_enum(self) -> BusType | int:
        """Get bus type as enum, or raw int if unknown."""
        try:
            return BusType(self.bus_type)
        except ValueError:
            return self.bus_type


@dataclass
class BinaryInputs:
    """Binary inputs configuration (TLV packet type 0x25, repeatable max 4).

    Size: 30 bytes (packed struct from firmware). Wire order is
    ``button_data_byte_index``, ``power_off_flags``, ``power_off_hold_sec``,
    then the 12-byte reserved tail.
    """

    instance_number: int  # uint8
    input_type: int  # uint8
    display_as: int  # uint8
    reserved_pins: bytes  # 8 reserved pins
    input_flags: int  # uint8 bitfield
    invert: int  # uint8 bitfield
    pullups: int  # uint8 bitfield
    pulldowns: int  # uint8 bitfield
    button_data_byte_index: int = 0  # uint8 (v1+): dynamic return byte index (0-10)
    power_off_flags: int = 0  # uint8 bitfield
    power_off_hold_sec: int = 0  # uint8; 0 = firmware default
    reserved: bytes = b""  # 12 bytes

    SIZE: ClassVar[int] = 30
    # ADC ladder packs (N, id_base) + (N+1) LE uint16 thresholds into reserved[12].
    MAX_LADDER_BUTTONS: ClassVar[int] = 4
    MAX_BUTTON_ID: ClassVar[int] = 7  # button id is a 3-bit field in the report byte
    MAX_BUTTON_DATA_BYTE_INDEX: ClassVar[int] = 10  # index into the 11-byte MSD block
    BUTTON_DATA_NOT_PUBLISHED: ClassVar[int] = 0xFF  # firmware default: report nothing

    @property
    def published_button_byte_index(self) -> int | None:
        """Dynamic block byte this input reports into, or None if it publishes none.

        The firmware treats 0xFF (its default) as "not published" and ignores
        any index past the 11-byte block. Use this to decide which bytes of an
        advertisement really carry button state -- the rest belong to touch
        controllers and sensors, and decode into meaningless button reports.
        """
        if self.button_data_byte_index > self.MAX_BUTTON_DATA_BYTE_INDEX:
            return None
        return self.button_data_byte_index

    @classmethod
    def adc_ladder(
        cls,
        *,
        instance_number: int,
        adc_pin: int,
        id_base: int,
        button_data_byte_index: int,
        thresholds: list[int],
        display_as: int = 0,
    ) -> BinaryInputs:
        """Build an ADC resistor-ladder input (input_type=3).

        Several buttons share ``adc_pin``, distinguished by voltage. ``thresholds``
        is N+1 strictly-descending ADC values: button i (reporting ``id_base + i``)
        is pressed when ``thresholds[i+1] < adc <= thresholds[i]``; idle above
        ``thresholds[0]``. ``thresholds[N]`` is the bottom floor (use 0).
        """
        if not 0 <= button_data_byte_index <= cls.MAX_BUTTON_DATA_BYTE_INDEX:
            raise ValueError(
                f"button_data_byte_index must be 0..{cls.MAX_BUTTON_DATA_BYTE_INDEX}, got {button_data_byte_index}"
            )
        button_count = len(thresholds) - 1
        if not 1 <= button_count <= cls.MAX_LADDER_BUTTONS:
            raise ValueError(
                f"ADC ladder needs 2..{cls.MAX_LADDER_BUTTONS + 1} thresholds (N+1), got {len(thresholds)}"
            )
        last_id = id_base + button_count - 1
        if id_base < 0 or last_id > cls.MAX_BUTTON_ID:
            raise ValueError(f"button ids {id_base}..{last_id} exceed the 3-bit id space (0..{cls.MAX_BUTTON_ID})")
        if any(not 0 <= t <= 0xFFFF for t in thresholds):
            raise ValueError("ADC thresholds must be uint16 (0..65535)")
        if any(a <= b for a, b in zip(thresholds, thresholds[1:])):
            raise ValueError(f"ADC thresholds must be strictly descending, got {thresholds}")

        reserved = struct.pack("<BB", button_count, id_base) + b"".join(struct.pack("<H", t) for t in thresholds)
        return cls(
            instance_number=instance_number,
            input_type=BinaryInputType.ADC_LADDER,
            display_as=display_as,
            reserved_pins=bytes([adc_pin]) + bytes(7),
            input_flags=0,
            invert=0,
            pullups=0,
            pulldowns=0,
            button_data_byte_index=button_data_byte_index,
            power_off_flags=0,
            power_off_hold_sec=0,
            reserved=reserved.ljust(12, b"\x00"),
        )

    @classmethod
    def from_bytes(cls, data: bytes) -> BinaryInputs:
        """Parse from TLV packet data."""
        if len(data) < cls.SIZE:
            raise ValueError(f"Invalid BinaryInputs size: {len(data)} < {cls.SIZE}")

        return cls(
            instance_number=data[0],
            input_type=data[1],
            display_as=data[2],
            reserved_pins=data[3:11],  # 8 pins
            input_flags=data[11],
            invert=data[12],
            pullups=data[13],
            pulldowns=data[14],
            button_data_byte_index=data[15],
            power_off_flags=data[16],
            power_off_hold_sec=data[17],
            reserved=data[18:30],
        )


@dataclass
class WifiConfig:
    """WiFi configuration (TLV packet type 0x26).

    Size: 160 bytes (firmware fixed layout, excluding packet CRC)
    """

    ssid: bytes  # 32-byte null-terminated string buffer
    password: bytes  # 32-byte null-padded string buffer, or up to 61 bytes for a longer password
    encryption_type: int  # uint8
    server_url: bytes  # 64-byte null-terminated string buffer
    server_port: int  # uint16 (big-endian / network byte order)
    reserved: bytes = b""  # 29 bytes; empty = all zero. On the wire a longer password continues here

    SIZE: ClassVar[int] = 160
    PASSWORD_FIELD: ClassVar[int] = 32  # a longer password needs READ_IDENT level 11
    PASSWORD_MAX: ClassVar[int] = 61

    @staticmethod
    def encode_c_string(value: str, size: int) -> bytes:
        """Encode string into fixed-size null-padded C string bytes."""
        return _encode_c_string(value, size)

    @staticmethod
    def decode_c_string(value: bytes) -> str:
        """Decode fixed-size C string bytes (truncate at first null byte)."""
        return _decode_c_string(value)

    @property
    def ssid_text(self) -> str:
        """Get SSID as decoded text."""
        return self.decode_c_string(self.ssid)

    @property
    def password_text(self) -> str:
        """Get password as decoded text."""
        return self.decode_c_string(self.password)

    @property
    def password_stored(self) -> bool:
        """The display stores a password that it does not return (READ_IDENT level 11).

        Written back like this, the display keeps it, as long as ``ssid`` and ``encryption_type`` stay.
        """
        return not any(self.password) and self.reserved[:1] == b"\x01"

    @property
    def has_password(self) -> bool:
        """There is a password: one in these settings, or one that only the display knows."""
        return any(self.password) or self.password_stored

    def with_password(self, password: str) -> WifiConfig:
        """These settings with ``password``.

        Raises:
            ValueError: It has more than 61 bytes.
        """
        encoded = _encode_whole("WiFi password", password, self.PASSWORD_MAX)
        return replace(self, password=encoded, reserved=b"")

    @property
    def server_url_text(self) -> str:
        """Get server URL/hostname as decoded text."""
        return self.decode_c_string(self.server_url)

    @property
    def encryption_type_enum(self) -> WifiEncryption | int:
        """Get WiFi encryption type as enum, or raw int if unknown."""
        try:
            return WifiEncryption(self.encryption_type)
        except ValueError:
            return self.encryption_type

    @classmethod
    def from_bytes(cls, data: bytes) -> WifiConfig:
        """Parse from TLV packet data."""
        if len(data) < cls.SIZE:
            raise ValueError(f"Invalid WifiConfig size: {len(data)} < {cls.SIZE}")

        password, reserved = data[32:64], data[131:160]
        if password[-1]:  # a full field: the password continues in password_ext
            password, reserved = password + reserved.rstrip(b"\x00"), bytes(29)
        return cls(
            ssid=data[0:32],
            password=password,
            encryption_type=data[64],
            server_url=data[65:129],
            server_port=int.from_bytes(data[129:131], "big"),
            reserved=reserved,
        )

    @classmethod
    def from_strings(
        cls,
        *,
        ssid: str,
        password: str,
        encryption_type: int = 0,
        server_url: str = "",
        server_port: int = 2446,
        reserved: bytes | None = None,
    ) -> WifiConfig:
        """Build a WiFi config from user-facing string fields.

        Raises:
            ValueError: ``ssid`` has more than 32 bytes, or ``password`` more than 61.
        """
        return cls(
            ssid=_encode_whole("WiFi name", ssid, 32),
            password=_encode_whole("WiFi password", password, cls.PASSWORD_MAX),
            encryption_type=encryption_type & 0xFF,
            server_url=cls.encode_c_string(server_url, 64),
            server_port=server_port & 0xFFFF,
            reserved=(reserved or b"\x00" * 29)[:29],
        )

    def to_bytes(self) -> bytes:
        """Serialize to firmware packet bytes."""
        ssid = self.ssid[:32].ljust(32, b"\x00")
        password = self.password[:32].ljust(32, b"\x00")
        server_url = self.server_url[:64].ljust(64, b"\x00")
        if any(self.password):
            reserved = self.password[32:61]
        else:
            reserved = b"" if self.password_stored else self.reserved[:29]  # only the display gives that sign
        return (
            ssid
            + password
            + bytes([self.encryption_type & 0xFF])
            + server_url
            + self.server_port.to_bytes(2, byteorder="big")
            + reserved.ljust(29, b"\x00")
        )


@dataclass
class SecurityConfig:
    """Security and encryption configuration (TLV packet type 0x27).

    Size: 64 bytes (firmware fixed layout, excluding packet header)
    """

    encryption_enabled: int  # uint8: 0=disabled, 1=enabled
    encryption_key: bytes  # 16-byte AES-128 master key (all-zero means disabled)
    session_timeout_seconds: int  # uint16 LE: 0 = no timeout
    flags: int  # uint8 bitfield (see flag properties below)
    reset_pin: int  # uint8: pin number for hardware reset
    reserved: bytes = b""  # 43 bytes; empty = all zero

    SIZE: ClassVar[int] = 64

    @property
    def encryption_enabled_flag(self) -> bool:
        """True if encryption is both enabled and key is non-zero."""
        return self.encryption_enabled != 0 and any(self.encryption_key)

    @property
    def rewrite_allowed(self) -> bool:
        """Bit 0: allow unauthenticated WRITE_CONFIG even when encryption is on."""
        return bool(self.flags & 0x01)

    @property
    def show_key_on_screen(self) -> bool:
        """Bit 1: display encryption key on device screen."""
        return bool(self.flags & 0x02)

    @property
    def reset_pin_enabled(self) -> bool:
        """Bit 2: hardware reset pin is active."""
        return bool(self.flags & 0x04)

    @property
    def reset_pin_polarity(self) -> bool:
        """Bit 3: reset pin polarity (True = active high)."""
        return bool(self.flags & 0x08)

    @property
    def reset_pin_pullup(self) -> bool:
        """Bit 4: enable internal pull-up on reset pin."""
        return bool(self.flags & 0x10)

    @property
    def reset_pin_pulldown(self) -> bool:
        """Bit 5: enable internal pull-down on reset pin."""
        return bool(self.flags & 0x20)

    @property
    def no_reset_pattern(self) -> bool:
        """Bit 6 (firmware 3.0, provisional): the five-power-cycle factory reset is off.

        Clear is the default, so every existing config keeps the pattern. The two-cycle claim
        gesture and the reset pin are not affected (Firmware_Unified SECURITY_V2 § 7.10).
        """
        return bool(self.flags & 0x40)

    @property
    def only_wired_recovery(self) -> bool:
        """No reset pattern and no reset pin: a claimed device whose key is lost then needs a wired
        reflash to be recovered."""
        return self.no_reset_pattern and not (self.reset_pin_enabled and self.reset_pin != 0xFF)

    @classmethod
    def from_bytes(cls, data: bytes) -> SecurityConfig:
        """Parse from TLV packet data."""
        if len(data) < cls.SIZE:
            raise ValueError(f"Invalid SecurityConfig size: {len(data)} < {cls.SIZE}")
        return cls(
            encryption_enabled=data[0],
            encryption_key=bytes(data[1:17]),
            session_timeout_seconds=int.from_bytes(data[17:19], "little"),
            flags=data[19],
            reset_pin=data[20],
            reserved=bytes(data[21:64]),
        )


@dataclass
class TouchController:
    """Touch controller configuration (TLV packet type 0x28, repeatable max 4).

    Size: 32 bytes (packed struct from firmware)
    """

    instance_number: int  # uint8 (0-3)
    touch_ic_type: int  # uint16
    bus_id: int  # uint8 (0xFF = default bus 0)
    i2c_addr_7bit: int  # uint8 (0/0xFF = auto)
    int_pin: int  # uint8 (0xFF = poll only)
    rst_pin: int  # uint8 (0xFF = skip reset)
    display_instance: int  # uint8
    flags: int  # uint8 bitfield
    poll_interval_ms: int  # uint8 (0 = default 25ms)
    touch_data_start_byte: int  # uint8 (0-6)
    reserved: bytes = b""  # 21 bytes; empty = all zero

    SIZE: ClassVar[int] = 32

    @property
    def touch_ic_type_enum(self) -> TouchIcType | int:
        """Get touch IC type as enum, or raw int if unknown."""
        try:
            return TouchIcType(self.touch_ic_type)
        except ValueError:
            return self.touch_ic_type

    @property
    def invert_x(self) -> bool:
        """Bit 0: invert X axis coordinates."""
        return bool(self.flags & 0x01)

    @property
    def invert_y(self) -> bool:
        """Bit 1: invert Y axis coordinates."""
        return bool(self.flags & 0x02)

    @property
    def swap_xy(self) -> bool:
        """Bit 2: swap X and Y axes."""
        return bool(self.flags & 0x04)

    @classmethod
    def from_bytes(cls, data: bytes) -> TouchController:
        """Parse from TLV packet data."""
        if len(data) < cls.SIZE:
            raise ValueError(f"Invalid TouchController size: {len(data)} < {cls.SIZE}")

        return cls(
            instance_number=data[0],
            touch_ic_type=int.from_bytes(data[1:3], "little"),
            bus_id=data[3],
            i2c_addr_7bit=data[4],
            int_pin=data[5],
            rst_pin=data[6],
            display_instance=data[7],
            flags=data[8],
            poll_interval_ms=data[9],
            touch_data_start_byte=data[10],
            reserved=data[11:32],
        )


@dataclass
class PassiveBuzzer:
    """Passive buzzer configuration (TLV packet type 0x29, repeatable max 4).

    Size: 32 bytes (packed struct from firmware)
    """

    instance_number: int  # uint8 (0-3)
    drive_pin: int  # uint8
    enable_pin: int  # uint8 (0xFF = unused)
    flags: int  # uint8 bitfield
    duty_percent: int  # uint8 (0 = default 50%)
    reserved: bytes = b""  # 27 bytes; empty = all zero

    SIZE: ClassVar[int] = 32

    @property
    def enable_active_high(self) -> bool:
        """Bit 0: enable pin is active high."""
        return bool(self.flags & 0x01)

    @classmethod
    def from_bytes(cls, data: bytes) -> PassiveBuzzer:
        """Parse from TLV packet data."""
        if len(data) < cls.SIZE:
            raise ValueError(f"Invalid PassiveBuzzer size: {len(data)} < {cls.SIZE}")

        return cls(
            instance_number=data[0],
            drive_pin=data[1],
            enable_pin=data[2],
            flags=data[3],
            duty_percent=data[4],
            reserved=data[5:32],
        )


@dataclass
class NfcConfig:
    """NFC controller configuration (TLV packet type 0x2a, repeatable max 4).

    Explicitly enables NFC init, selects the NFC IC and data_bus, and optionally
    maps a field-detect GPIO into dynamicreturndata for advertising button-like state.

    Size: 32 bytes (packed struct from firmware)
    """

    instance_number: int  # uint8 (0-3)
    nfc_ic_type: int  # uint8
    bus_instance: int  # uint8 (data_bus instance, I2C)
    flags: int  # uint8 bitfield (bit 0 = enabled)
    field_detect_pin: int  # uint8 (0xFF = disabled)
    field_detect_mode: int  # uint8
    field_detect_active: int  # uint8
    field_detect_debounce_ms: int  # uint8 (0 = no debounce)
    power_pin: int  # uint8 (0xFF = use data_bus pin_3 if present)
    power_active: int  # uint8
    power_on_delay_ms: int  # uint8
    power_off_delay_ms: int  # uint8
    adv_button_byte_index: int  # uint8 (0-10)
    adv_button_button_id: int  # uint8 (3-bit id in lower bits)
    reserved_pin_1: int  # uint8
    reserved_pin_2: int  # uint8
    reserved: bytes = b""  # 16 bytes; empty = all zero

    SIZE: ClassVar[int] = 32

    @property
    def enabled(self) -> bool:
        """Bit 0: NFC init is enabled (no fallback init when clear)."""
        return bool(self.flags & 0x01)

    @property
    def nfc_ic_type_enum(self) -> NfcIcType | int:
        """Get NFC IC type as enum, or raw int if unknown."""
        try:
            return NfcIcType(self.nfc_ic_type)
        except ValueError:
            return self.nfc_ic_type

    @property
    def field_detect_mode_enum(self) -> NfcFieldDetectMode | int:
        """Get field-detect mode as enum, or raw int if unknown."""
        try:
            return NfcFieldDetectMode(self.field_detect_mode)
        except ValueError:
            return self.field_detect_mode

    @property
    def field_detect_active_enum(self) -> ActiveLevel | int:
        """Get field-detect active level as enum, or raw int if unknown."""
        try:
            return ActiveLevel(self.field_detect_active)
        except ValueError:
            return self.field_detect_active

    @property
    def power_active_enum(self) -> ActiveLevel | int:
        """Get power pin active level as enum, or raw int if unknown."""
        try:
            return ActiveLevel(self.power_active)
        except ValueError:
            return self.power_active

    @classmethod
    def from_bytes(cls, data: bytes) -> NfcConfig:
        """Parse from TLV packet data."""
        if len(data) < cls.SIZE:
            raise ValueError(f"Invalid NfcConfig size: {len(data)} < {cls.SIZE}")

        return cls(
            instance_number=data[0],
            nfc_ic_type=data[1],
            bus_instance=data[2],
            flags=data[3],
            field_detect_pin=data[4],
            field_detect_mode=data[5],
            field_detect_active=data[6],
            field_detect_debounce_ms=data[7],
            power_pin=data[8],
            power_active=data[9],
            power_on_delay_ms=data[10],
            power_off_delay_ms=data[11],
            adv_button_byte_index=data[12],
            adv_button_button_id=data[13],
            reserved_pin_1=data[14],
            reserved_pin_2=data[15],
            reserved=data[16:32],
        )


@dataclass
class FlashConfig:
    """External flash configuration (TLV packet type 0x2b, repeatable max 4).

    Enables flash deep-sleep pin sequencing using SPI-like pins; ignored when disabled.

    Size: 32 bytes (packed struct from firmware)
    """

    instance_number: int  # uint8 (0-3)
    flash_ic_type: int  # uint8
    bus_instance: int  # uint8 (reserved for future bus binding)
    flags: int  # uint8 bitfield (bit 0 = enabled)
    mosi_pin: int  # uint8
    sck_pin: int  # uint8
    cs_pin: int  # uint8
    power_pin: int  # uint8 (reserved in current firmware)
    power_active: int  # uint8 (reserved in current firmware)
    power_on_delay_ms: int  # uint8 (reserved in current firmware)
    power_off_delay_ms: int  # uint8 (reserved in current firmware)
    mode: int  # uint8 (reserved for future)
    reserved: bytes = b""  # 20 bytes; empty = all zero

    SIZE: ClassVar[int] = 32

    @property
    def enabled(self) -> bool:
        """Bit 0: flash pin config / deep-sleep sequence is enabled."""
        return bool(self.flags & 0x01)

    @property
    def flash_ic_type_enum(self) -> FlashIcType | int:
        """Get flash IC type as enum, or raw int if unknown."""
        try:
            return FlashIcType(self.flash_ic_type)
        except ValueError:
            return self.flash_ic_type

    @property
    def power_active_enum(self) -> ActiveLevel | int:
        """Get power pin active level as enum, or raw int if unknown."""
        try:
            return ActiveLevel(self.power_active)
        except ValueError:
            return self.power_active

    @classmethod
    def from_bytes(cls, data: bytes) -> FlashConfig:
        """Parse from TLV packet data."""
        if len(data) < cls.SIZE:
            raise ValueError(f"Invalid FlashConfig size: {len(data)} < {cls.SIZE}")

        return cls(
            instance_number=data[0],
            flash_ic_type=data[1],
            bus_instance=data[2],
            flags=data[3],
            mosi_pin=data[4],
            sck_pin=data[5],
            cs_pin=data[6],
            power_pin=data[7],
            power_active=data[8],
            power_on_delay_ms=data[9],
            power_off_delay_ms=data[10],
            mode=data[11],
            reserved=data[12:32],
        )


@dataclass
class DataExtended:
    """Extended device identity strings (TLV packet type 0x2c, single instance).

    Each field is a fixed 32-byte null-terminated UTF-8 string buffer,
    zero-padded. Empty buffers decode to "".

    Size: 288 bytes (9 x 32-byte string buffers)
    """

    manufacturer_name: bytes = bytes(32)
    model_name: bytes = bytes(32)
    serial_number: bytes = bytes(32)
    friendly_name: bytes = bytes(32)
    device_location: bytes = bytes(32)
    device_id: bytes = bytes(32)
    custom_string_1: bytes = bytes(32)
    custom_string_2: bytes = bytes(32)
    custom_string_3: bytes = bytes(32)

    SIZE: ClassVar[int] = 288
    FIELD_SIZE: ClassVar[int] = 32

    @property
    def manufacturer_name_text(self) -> str:
        """Get manufacturer name as decoded text."""
        return _decode_c_string(self.manufacturer_name)

    @property
    def model_name_text(self) -> str:
        """Get model name as decoded text."""
        return _decode_c_string(self.model_name)

    @property
    def serial_number_text(self) -> str:
        """Get serial number as decoded text."""
        return _decode_c_string(self.serial_number)

    @property
    def friendly_name_text(self) -> str:
        """Get human-friendly device name as decoded text."""
        return _decode_c_string(self.friendly_name)

    @property
    def device_location_text(self) -> str:
        """Get device location as decoded text."""
        return _decode_c_string(self.device_location)

    @property
    def device_id_text(self) -> str:
        """Get unique device identifier as decoded text."""
        return _decode_c_string(self.device_id)

    @property
    def custom_string_1_text(self) -> str:
        """Get user-defined string field 1 as decoded text."""
        return _decode_c_string(self.custom_string_1)

    @property
    def custom_string_2_text(self) -> str:
        """Get user-defined string field 2 as decoded text."""
        return _decode_c_string(self.custom_string_2)

    @property
    def custom_string_3_text(self) -> str:
        """Get user-defined string field 3 as decoded text."""
        return _decode_c_string(self.custom_string_3)

    @classmethod
    def from_bytes(cls, data: bytes) -> DataExtended:
        """Parse from TLV packet data."""
        if len(data) < cls.SIZE:
            raise ValueError(f"Invalid DataExtended size: {len(data)} < {cls.SIZE}")

        return cls(
            manufacturer_name=data[0:32],
            model_name=data[32:64],
            serial_number=data[64:96],
            friendly_name=data[96:128],
            device_location=data[128:160],
            device_id=data[160:192],
            custom_string_1=data[192:224],
            custom_string_2=data[224:256],
            custom_string_3=data[256:288],
        )

    @classmethod
    def from_strings(
        cls,
        *,
        manufacturer_name: str = "",
        model_name: str = "",
        serial_number: str = "",
        friendly_name: str = "",
        device_location: str = "",
        device_id: str = "",
        custom_string_1: str = "",
        custom_string_2: str = "",
        custom_string_3: str = "",
    ) -> DataExtended:
        """Build extended identity data from user-facing string fields."""
        return cls(
            manufacturer_name=_encode_c_string(manufacturer_name, cls.FIELD_SIZE),
            model_name=_encode_c_string(model_name, cls.FIELD_SIZE),
            serial_number=_encode_c_string(serial_number, cls.FIELD_SIZE),
            friendly_name=_encode_c_string(friendly_name, cls.FIELD_SIZE),
            device_location=_encode_c_string(device_location, cls.FIELD_SIZE),
            device_id=_encode_c_string(device_id, cls.FIELD_SIZE),
            custom_string_1=_encode_c_string(custom_string_1, cls.FIELD_SIZE),
            custom_string_2=_encode_c_string(custom_string_2, cls.FIELD_SIZE),
            custom_string_3=_encode_c_string(custom_string_3, cls.FIELD_SIZE),
        )

    def to_bytes(self) -> bytes:
        """Serialize to firmware packet bytes."""
        return b"".join(
            buf[: self.FIELD_SIZE].ljust(self.FIELD_SIZE, b"\x00")
            for buf in (
                self.manufacturer_name,
                self.model_name,
                self.serial_number,
                self.friendly_name,
                self.device_location,
                self.device_id,
                self.custom_string_1,
                self.custom_string_2,
                self.custom_string_3,
            )
        )


@dataclass
class GlobalConfig:
    """Complete device configuration parsed from TLV data.

    Corresponds to GlobalConfig struct in firmware.
    """

    # Required single-instance packets
    system: SystemConfig
    manufacturer: ManufacturerData
    power: PowerOption

    # Optional repeatable packets (max 4 each)
    displays: list[DisplayConfig] = field(default_factory=list)
    leds: list[LedConfig] = field(default_factory=list)
    sensors: list[SensorData] = field(default_factory=list)
    data_buses: list[DataBus] = field(default_factory=list)
    binary_inputs: list[BinaryInputs] = field(default_factory=list)
    wifi_config: WifiConfig | None = None
    security_config: SecurityConfig | None = None
    touch_controllers: list[TouchController] = field(default_factory=list)
    buzzers: list[PassiveBuzzer] = field(default_factory=list)
    nfc_configs: list[NfcConfig] = field(default_factory=list)
    flash_configs: list[FlashConfig] = field(default_factory=list)
    data_extended: DataExtended | None = None

    # The FindMy packet (legacy type 0x2D), which this library does not model: the whole
    # packet, [number][0x2D] header included (130 bytes), written back as it was read.
    # A config should have one; if it has more, they are all here, in order.
    findmy_config_raw: bytes | None = None

    # Packets from the length-prefixed range (types 0x80-0xFF), verbatim and in
    # device order. They are written back as they were read; the display_* views
    # below decode the ones this library models.
    length_prefixed_packets: list[LengthPrefixedPacket] = field(default_factory=list)

    # Raw bytes from the first packet this library does not recognise to the end of
    # the blob. Legacy packets carry no length, so parsing stops there; keeping the
    # rest verbatim lets a read-modify-write put it back instead of deleting it.
    unparsed_tail: bytes = b""

    # Metadata
    version: int = 0
    minor_version: int = 0
    loaded: bool = False

    def _decode_packets(self, packet_type: int, decode: Callable[[bytes], _P]) -> list[_P]:
        """Decode every length-prefixed packet of one type, skipping malformed ones."""
        decoded = []
        for packet in self.length_prefixed_packets:
            if packet.packet_type != packet_type:
                continue
            try:
                decoded.append(decode(packet.body))
            except ValueError as err:
                _LOGGER.warning("Ignoring malformed config packet 0x%02x: %s", packet_type, err)
        return decoded

    @property
    def action_table(self) -> LengthPrefixedPacket | None:
        """The action table (packet 0xB2), raw. A config has at most one; the first wins."""
        return next((p for p in self.length_prefixed_packets if p.packet_type == PACKET_TYPE_ACTION_TABLE), None)

    @property
    def display_controllers(self) -> list[LengthPrefixedPacket]:
        """Built-in controller driver selections (packet 0xB3, ESP32 only), raw."""
        return [p for p in self.length_prefixed_packets if p.packet_type == PACKET_TYPE_DISPLAY_CONTROLLER]

    @property
    def display_modes(self) -> list[DisplayMode]:
        """Drive modes the device declares (packet 0xAE); empty on firmware without panel drive data."""
        return self._decode_packets(PACKET_TYPE_DISPLAY_MODE, DisplayMode.from_body)

    @property
    def display_luts(self) -> list[DisplayLut]:
        """Waveform slots (packet 0xAF)."""
        return self._decode_packets(PACKET_TYPE_DISPLAY_LUT, DisplayLut.from_body)

    @property
    def display_calibrations(self) -> list[DisplayCalibration]:
        """Measured palettes, one per calibrated drive mode (packet 0xB0)."""
        return self._decode_packets(PACKET_TYPE_DISPLAY_CALIBRATION, DisplayCalibration.from_body)

    @property
    def display_panels(self) -> list[DisplayPanel]:
        """Per-panel drive properties (packet 0xB1)."""
        return self._decode_packets(PACKET_TYPE_DISPLAY_PANEL, DisplayPanel.from_body)
