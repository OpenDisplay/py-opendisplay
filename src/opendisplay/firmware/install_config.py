"""The install-time config: a record a USB install leaves for the first boot (Firmware_Unified 3.4).

A release whose ``usb-install`` flow has a ``factory_config`` area lets the installer put the
display's config into the install itself. The first boot stores it, erases the area, and does not
start claim mode, so the display comes back configured instead of empty and waiting to be claimed.
Format and placement: Firmware_Unified docs/RELEASE_ARTEFACTS.md (``factory_config``):

- the record is ``u32`` magic ``0xFAC70A5A``, ``u32`` length, then the outer config packet (as
  written over Bluetooth) with its own length field filled in, all little-endian; the firmware
  checks that field and the packet's CRC (``factoryPacketValid``);
- ESP32: written at the area's offset, after the merged image;
- nRF52840: it rides in the step-2 image, padded with ``0xFF`` from its image base up to the area,
  with the init packet's CRC-16 recomputed. Nothing in the signed image changes.

Only what an unclaimed display may store: a record that carries a key, a WiFi password or FindMy
keys is refused by the firmware as a whole, so it is refused here first.
"""

from __future__ import annotations

import io
import json
import struct
import zipfile
from typing import Final

from ..models.config import GlobalConfig
from ..protocol.config_serializer import serialize_config
from ..setup.configure import find_secrets
from .releases import FactoryConfigArea

FACTORY_CONFIG_MAGIC: Final = 0xFAC70A5A
_MAX_PACKET: Final = 4096  # OD_CONFIG_MAX_SIZE


def factory_config_record(config: GlobalConfig, size: int) -> bytes:
    """Return the factory-config area's bytes for ``config``: the record, then erased flash.

    Raises:
        ValueError: The config carries a secret, is larger than the firmware takes, or does not
            fit the area.
    """
    secrets = find_secrets(config)
    if secrets:
        raise ValueError(f"An install-time config cannot carry secrets ({', '.join(secrets)})")
    packet = bytearray(serialize_config(config))
    if len(packet) > _MAX_PACKET:
        raise ValueError(f"The config is {len(packet)} bytes; the firmware takes at most {_MAX_PACKET}")
    if 8 + len(packet) > size:
        raise ValueError(f"The config ({len(packet)} bytes) does not fit the {size}-byte area")
    # serialize_config leaves the length field zero; the CRC counts it as zero either way.
    packet[0:2] = len(packet).to_bytes(2, "little")
    record = struct.pack("<II", FACTORY_CONFIG_MAGIC, len(packet)) + packet
    return record + b"\xff" * (size - len(record))


def _record_used(record: bytes) -> bytes:
    """The record without its erased tail, rounded up to a flash word."""
    length = struct.unpack("<I", record[4:8])[0]
    return record[: min(len(record), (8 + length + 3) & ~3)]


def _crc16(data: bytes) -> int:
    """CRC-16/CCITT-FALSE, the CRC of a legacy DFU init packet and its manifest."""
    crc = 0xFFFF
    for byte in data:
        crc ^= byte << 8
        for _ in range(8):
            crc = ((crc << 1) ^ 0x1021) & 0xFFFF if crc & 0x8000 else (crc << 1) & 0xFFFF
    return crc


def nrf_package_with_record(package: bytes, area: FactoryConfigArea, record: bytes) -> bytes:
    """Return the nRF52840 step-2 package (a legacy DFU zip) with ``record`` at the area.

    The image is padded with ``0xFF`` (erased flash: MCUboot's trailer at the end of its slot must
    stay erased) from its image base up to the area, the record follows, and the init packet and
    the zip manifest get the CRC-16 of the new image.

    Raises:
        ValueError: No image base, an image that reaches into the area, or not a dfu 0.5 package.
    """
    if area.image_base is None:
        raise ValueError("The release gives no image base for this install")
    with zipfile.ZipFile(io.BytesIO(package)) as z:
        manifest = json.loads(z.read("manifest.json"))
        app = manifest["manifest"]["application"]
        files = {name: z.read(name) for name in z.namelist()}
    image, init = files[app["bin_file"]], bytearray(files[app["dat_file"]])
    at = area.offset - area.image_base
    if len(image) > at:
        raise ValueError(f"The image ({len(image)} bytes) reaches past the config area")
    if len(init) < 4 or init[-2:] != _crc16(image).to_bytes(2, "little"):
        raise ValueError("The init packet does not end with the image's CRC-16 (not a dfu 0.5 package)")
    new_image = image + b"\xff" * (at - len(image)) + _record_used(record)
    crc = _crc16(new_image)
    init[-2:] = crc.to_bytes(2, "little")
    app.setdefault("init_packet_data", {})["firmware_crc16"] = crc
    files[app["bin_file"]], files[app["dat_file"]] = new_image, bytes(init)
    files["manifest.json"] = json.dumps(manifest, indent=4).encode()
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as z:
        for name, data in files.items():
            z.writestr(name, data)
    return out.getvalue()
