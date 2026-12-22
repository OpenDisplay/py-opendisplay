"""Whether a config read from a display is undamaged, also where the display is claimed."""

from __future__ import annotations

import zlib
from collections.abc import Iterator
from typing import Final

from ..exceptions import ConfigParseError
from ..sec2.kdf import k_v1_at_rest
from .config_parser import PACKET_TYPE_SECURITY_CONFIG, iter_config_packets
from .config_serializer import calculate_config_crc

_AT_REST_SEC2: Final = 0x02  # OD_SEC27_AT_REST_SEC2, in reserved[0]
# Offsets in a 0x27 packet, after its number and type.
_ENABLED: Final = 2
_KEY: Final = slice(3, 19)
_RESERVED_0: Final = 23


def _security_packets(raw: bytes) -> list[int]:
    """The offsets of the 0x27 packets with which a claimed display sends its key."""
    offsets, offset = [], 3
    for packet_type, packet in iter_config_packets(raw[3:-2]):
        if packet_type == PACKET_TYPE_SECURITY_CONFIG:
            # Firmware sends no marker, so a marker here is damage or another firmware's config.
            if packet[_ENABLED] != 1 or packet[_RESERVED_0] or not any(packet[_KEY]):
                return []
            offsets.append(offset)
        offset += len(packet)
    return offsets


def _stored_images(raw: bytes, uid: bytes | None) -> Iterator[bytes]:
    """The forms in which a claimed display may store the config that it sent as ``raw``.

    A claimed display on firmware 3.x stores a derived key and a marker in 0x27, but sends the device
    key and no marker. It does not compute the CRC again (SECURITY_V3.md § 10.2), so the CRC fits only
    the stored form. A key kept from 2.x and never rotated is stored as it is and needs no ``uid``.
    """
    offsets = _security_packets(raw)
    if not offsets:
        return
    key = raw[offsets[0] :][_KEY]
    keys = [key] if uid is None else [key, k_v1_at_rest(key, uid, legacy_unrotated=False)]
    for stored_key in keys:
        image = bytearray(raw)
        for offset in offsets:
            image[offset + _KEY.start : offset + _KEY.stop] = stored_key
            image[offset + _RESERVED_0] = _AT_REST_SEC2
        yield bytes(image)


def config_crc_matches(raw: bytes, uid: bytes | None = None) -> bool:
    """Whether ``raw`` matches its CRC, as sent or as a claimed display with this ``uid`` stores it."""
    stored = int.from_bytes(raw[-2:], "little")
    return calculate_config_crc(raw[:-2]) == stored or any(
        calculate_config_crc(image[:-2]) == stored for image in _stored_images(raw, uid)
    )


def config_crc_needs_uid(raw: bytes) -> bool:
    """Whether only the display's uid can tell if ``raw`` matches its CRC."""
    return bool(_security_packets(raw)) and not config_crc_matches(raw)


def require_config_crc(raw: bytes, uid: bytes | None = None) -> None:
    """Refuse a damaged config, which an edit would store again under a valid CRC.

    The length field is not checked: the CRC excludes it, encoders may leave it zero, and firmware
    that inserts a security packet leaves it stale. ``uid`` is needed where ``config_crc_needs_uid()``.
    """
    # Releases before 7.11 stored the low half of a CRC-32. Firmware only warns about it, so
    # displays still run such configs.
    old_crc = zlib.crc32(raw[:-2]) & 0xFFFF
    if int.from_bytes(raw[-2:], "little") != old_crc and not config_crc_matches(raw, uid):
        raise ConfigParseError(
            "The config read from the display does not match its CRC, so it was not changed. Try again. "
            "If this keeps happening, the stored config is damaged or has an outdated CRC: "
            "export it, check it and write it back."
        )
