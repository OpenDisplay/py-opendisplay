"""The install-time config: the record a USB install leaves for the first boot (Firmware_Unified 3.4).

Format and placement: Firmware_Unified docs/RELEASE_ARTEFACTS.md (``factory_config``); the
firmware's check: targets/esp32-idf/src/factory_config.cpp (``factoryPacketValid``).
"""

from __future__ import annotations

import dataclasses
import io
import json
import struct
import zipfile
from pathlib import Path

import pytest
from test_esp_rom import FakeRom, _connected  # noqa: I001

from opendisplay.firmware.esp_rom import EspRomError
from opendisplay.firmware.install_config import (
    FACTORY_CONFIG_MAGIC,
    factory_config_record,
    nrf_package_with_record,
)
from opendisplay.firmware.releases import FactoryConfigArea, ReleaseManifest
from opendisplay.models.config import SecurityConfig
from opendisplay.models.config_json import config_from_json
from opendisplay.setup.configure import strip_secrets

CONFIG = strip_secrets(
    config_from_json(
        json.loads((Path(__file__).parents[2] / "fixtures" / "configs" / "bg22_2x_od1f9be2.json").read_text())
    )
)
NRF_AREA = FactoryConfigArea(offset=0x7B000, size=8192, image_base=0x1000)


def _firmware_crc(packet: bytes) -> int:
    """The firmware's toolboxOuterCrc: CRC-16/CCITT-FALSE with the two length bytes counted as zero."""
    crc = 0xFFFF
    for i, byte in enumerate(packet[:-2]):
        crc ^= (0 if i < 2 else byte) << 8
        for _ in range(8):
            crc = ((crc << 1) ^ 0x1021) & 0xFFFF if crc & 0x8000 else (crc << 1) & 0xFFFF
    return crc


def test_the_record_is_what_the_firmware_accepts() -> None:
    record = factory_config_record(CONFIG, 8192)

    magic, length = struct.unpack("<II", record[:8])
    packet = record[8 : 8 + length]
    assert magic == FACTORY_CONFIG_MAGIC
    assert 4 <= length <= 4096
    assert packet[0] | packet[1] << 8 == length  # the packet's own length field, filled in
    assert packet[-2] | packet[-1] << 8 == _firmware_crc(packet)
    assert len(record) == 8192 and set(record[8 + length :]) == {0xFF}  # the rest erased


def test_a_config_with_a_secret_is_refused() -> None:
    """An unclaimed display refuses the whole record when it carries a key or a password."""
    keyed = dataclasses.replace(
        CONFIG,
        security_config=SecurityConfig(
            encryption_enabled=1,
            encryption_key=bytes(range(1, 17)),
            session_timeout_seconds=0,
            flags=0,
            reset_pin=0xFF,
            reserved=bytes(43),
        ),
    )
    with pytest.raises(ValueError, match="encryption key"):
        factory_config_record(keyed, 8192)


def test_a_record_larger_than_the_area_is_refused() -> None:
    with pytest.raises(ValueError, match="does not fit"):
        factory_config_record(CONFIG, 64)


def _package(bin_data: bytes) -> bytes:
    """A step-2 usb-install package as adafruit-nrfutil genpkg makes it (dfu 0.5, one SoftDevice id)."""
    crc = 0
    from nrf_ota._zip import crc16_ccitt  # pylint: disable=import-outside-toplevel

    crc = crc16_ccitt(bin_data)
    dat = struct.pack("<HHIHHH", 0x0052, 0xFFFF, 0xFFFFFFFF, 1, 0xFFFE, crc)
    manifest = {
        "manifest": {
            "application": {
                "bin_file": "app.bin",
                "dat_file": "app.dat",
                "init_packet_data": {
                    "application_version": 0xFFFFFFFF,
                    "device_revision": 0xFFFF,
                    "device_type": 0x52,
                    "firmware_crc16": crc,
                    "softdevice_req": [0xFFFE],
                },
            },
            "dfu_version": 0.5,
        }
    }
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w") as z:
        z.writestr("manifest.json", json.dumps(manifest))
        z.writestr("app.bin", bin_data)
        z.writestr("app.dat", dat)
    return out.getvalue()


def test_the_nrf_package_carries_the_record_at_the_area() -> None:
    from nrf_ota._zip import _parse_zip_bytes, crc16_ccitt  # pylint: disable=import-outside-toplevel

    image = bytes(range(256)) * 10
    record = factory_config_record(CONFIG, NRF_AREA.size)

    info = _parse_zip_bytes(nrf_package_with_record(_package(image), NRF_AREA, record))  # checks the CRC

    at = NRF_AREA.offset - NRF_AREA.image_base
    assert info.firmware[: len(image)] == image
    assert set(info.firmware[len(image) : at]) == {0xFF}  # MCUboot's slot trailer stays erased
    length = struct.unpack("<I", record[4:8])[0]
    used = (8 + length + 3) & ~3
    assert info.firmware[at:] == record[:used]
    assert info.init_packet[-2:] == crc16_ccitt(info.firmware).to_bytes(2, "little")
    assert info.init_packet[:-2] == struct.pack("<HHIHH", 0x0052, 0xFFFF, 0xFFFFFFFF, 1, 0xFFFE)


def test_an_nrf_image_reaching_the_area_is_refused() -> None:
    too_long = b"\x00" * (NRF_AREA.offset - NRF_AREA.image_base + 1)
    with pytest.raises(ValueError, match="past the config area"):
        nrf_package_with_record(_package(too_long), NRF_AREA, factory_config_record(CONFIG, NRF_AREA.size))


def _manifest(board: str, chip: str, flow: dict[str, object], artefacts: list[dict[str, object]]) -> ReleaseManifest:
    return ReleaseManifest.parse(
        json.dumps(
            {
                "schema": "opendisplay-release/1",
                "version": "3.4.0",
                "boards": [{"board": board, "target": "t", "chip": chip, "flows": {"usb-install": flow}}],
                "artefacts": artefacts,
            }
        ).encode()
    )


def test_the_area_is_read_from_the_usb_install_flow() -> None:
    manifest = _manifest(
        "s3-n16r8",
        "esp32s3",
        {"files": ["m.bin"], "factory_config": {"offset": 0xFEE000, "size": 8192}},
        [{"file": "m.bin", "board": "s3-n16r8", "type": "merged", "size": 1, "sha256": "0", "offset": 0}],
    )
    assert manifest.boards[0].usb_install_factory_config == FactoryConfigArea(0xFEE000, 8192, None)


def test_an_nrf_area_starts_where_its_install_package_is_written() -> None:
    """The image base of a serial DFU install is its last package's load_address."""
    manifest = _manifest(
        "xiao_nrf52840",
        "nrf52840",
        {"files": ["s1.zip", "s2.zip"], "factory_config": {"offset": 0x7B000, "size": 8192}},
        [
            {
                "file": "s1.zip",
                "board": "x",
                "type": "nrfutil-dfu-zip",
                "size": 1,
                "sha256": "0",
                "load_address": 0x27000,
            },
            {
                "file": "s2.zip",
                "board": "x",
                "type": "nrfutil-dfu-zip",
                "size": 1,
                "sha256": "0",
                "load_address": 0x1000,
            },
        ],
    )
    assert manifest.boards[0].usb_install_factory_config == NRF_AREA


def test_a_flow_without_an_area_has_none() -> None:
    manifest = _manifest("b", "esp32s3", {"files": []}, [])
    assert manifest.boards[0].usb_install_factory_config is None


async def test_the_rom_loader_does_not_write_above_16_mb() -> None:
    """The ROM loader's 24-bit flash addresses: above 16 MB needs the stub flasher."""
    rom = FakeRom()
    esp = await _connected(rom)
    await esp.identify()

    with pytest.raises(EspRomError, match="16 MB"):
        await esp.flash(0x1FEE000, b"\x00" * 16)
    assert 0x10 not in rom.commands
