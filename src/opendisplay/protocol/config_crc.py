"""Whether a config read from a display is undamaged, also where the display is claimed."""

from __future__ import annotations

import zlib
from typing import Final

from ..exceptions import ConfigParseError
from ..sec2.kdf import k_v1_at_rest
from .config_parser import PACKET_TYPE_SECURITY_CONFIG, iter_config_packets
from .config_serializer import calculate_config_crc

_AT_REST_SEC2: Final = 0x02  # OD_SEC27_AT_REST_SEC2, in reserved[0]
# Offsets in a 0x27 packet, after its number and type.
_ENABLED: Final = 2
_KEY: Final = slice(3, 19)
_RESET_PIN: Final = 22
_RESERVED_0: Final = 23


def _security_packets(raw: bytes) -> list[slice]:
    """The 0x27 packets, if they are as a claimed display sends them: enabled, one key, no marker."""
    found, offset = [], 3
    for packet_type, packet in iter_config_packets(raw[3:-2]):
        if packet_type == PACKET_TYPE_SECURITY_CONFIG:
            found.append(slice(offset, offset + len(packet)))
        offset += len(packet)
    keys = {raw[packet][_KEY] for packet in found}
    if len(keys) != 1 or not any(next(iter(keys))) or any(raw[p][_ENABLED] != 1 or raw[p][_RESERVED_0] for p in found):
        return []
    return found


def _with_security(raw: bytes, enabled: int, key: bytes, marker: int) -> bytes:
    """``raw`` with these values in every 0x27 packet."""
    image = bytearray(raw)
    for packet in _security_packets(raw):
        image[packet.start + _ENABLED] = enabled
        image[packet.start + _KEY.start : packet.start + _KEY.stop] = key
        image[packet.start + _RESERVED_0] = marker
    return bytes(image)


def _without_inserted_security(raw: bytes) -> bytes:
    """``raw`` without the 0x27 that a claim inserts: zeros behind the key, but for the reset pin."""
    packets = _security_packets(raw)
    if len(packets) != 1:
        return raw
    packet = raw[packets[0]]
    if any(packet[_KEY.stop : _RESET_PIN]) or packet[_RESET_PIN] not in (0x00, 0xFF) or any(packet[_RESERVED_0:]):
        return raw
    return raw[: packets[0].start] + raw[packets[0].stop :]


def config_crc_matches(raw: bytes, uid: bytes | None = None) -> bool:
    """Whether ``raw`` matches its CRC, as sent or as a claimed display with this ``uid`` stores it.

    A claimed display on firmware 3.x stores a derived key and a marker in 0x27, but sends the device
    key and no marker. It does not compute the CRC again (SECURITY_V3.md § 10.2), so the CRC fits only
    the stored form. A key kept from 2.x and never rotated is stored as it is and needs no ``uid``.
    """
    images = [raw]
    if packets := _security_packets(raw):
        key = raw[packets[0]][_KEY]
        images.append(_with_security(raw, 1, key, _AT_REST_SEC2))
        if uid is not None:
            images.append(_with_security(raw, 1, k_v1_at_rest(key, uid, legacy_unrotated=False), _AT_REST_SEC2))
        # From the claim until the display has stored 0x27 again, which it retries at every boot.
        images.append(_with_security(raw, 0, bytes(16), 0))
    stored = int.from_bytes(raw[-2:], "little")
    return any(calculate_config_crc(image[:-2]) == stored for image in images)


def _old_crc_matches(raw: bytes) -> bool:
    """Whether ``raw`` has the CRC of releases before 7.11, the low half of a CRC-32.

    Firmware only warns about it, so displays still run such configs. A claim changes or inserts 0x27
    but renews only a valid CRC, so this one still fits the config from before the claim. After a
    rotation nothing is left to check it with.
    """
    images = (raw, _with_security(raw, 0, bytes(16), 0), _without_inserted_security(raw))
    return int.from_bytes(raw[-2:], "little") in [zlib.crc32(image[:-2]) & 0xFFFF for image in images]


def config_crc_needs_uid(raw: bytes) -> bool:
    """Whether only the display's uid can tell if ``raw`` matches its CRC."""
    return bool(_security_packets(raw)) and not config_crc_matches(raw) and not _old_crc_matches(raw)


def require_config_crc(raw: bytes, uid: bytes | None = None) -> None:
    """Refuse a damaged config, which an edit would store again under a valid CRC.

    The length field is not checked: the CRC excludes it, encoders may leave it zero, and firmware
    that inserts a security packet leaves it stale. ``uid`` is needed where ``config_crc_needs_uid()``.
    """
    if not config_crc_matches(raw, uid) and not _old_crc_matches(raw):
        raise ConfigParseError(
            "The config read from the display does not match its CRC, so it was not changed. Try again. "
            "If this keeps happening, the stored config is damaged or has an outdated CRC: "
            "export it, check it and write it back."
        )
