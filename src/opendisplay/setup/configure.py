"""Writing a config in the setup flow: the secrets a config carries, and a checked write.

Moved from the CLI's ``migrate`` so the setup runner and the CLI share it. An unclaimed firmware 3.0
device does not store secrets (SECURITY_V2.md § 10.4, § 10.5): a config for one is written without
them, and its 0x27 in the form the device stores.
"""

from __future__ import annotations

import dataclasses
from typing import TYPE_CHECKING

from ..exceptions import OpenDisplayError
from ..models.config import GlobalConfig, SecurityConfig, WifiConfig
from ..models.firmware_form import config_for_firmware
from ..protocol import config_parser as packet_ids
from ..protocol.config_serializer import FINDMY_KEY_FIELDS, FINDMY_KEYS_SET, serialize_config

if TYPE_CHECKING:
    from ..device.api import Device

_SHOW_KEY_ON_SCREEN = 0x02  # SecurityConfig.flags bit 1
_FINDMY_MIN_BODY = 96  # the key check applies to bodies of at least this size
_FINDMY_PACKET = 2 + packet_ids.FINDMY_CONFIG_SIZE  # [number][0x2D][body]


class ConfigMismatchError(OpenDisplayError):
    """The config read back after a write differs from what was written."""


def _findmy_packets(raw: bytes) -> list[bytes]:
    """Split ``findmy_config_raw`` (every 0x2D packet, header included, in order) into packets."""
    return [raw[i : i + _FINDMY_PACKET] for i in range(0, len(raw), _FINDMY_PACKET)]


def _findmy_has_keys(packet: bytes) -> bool:
    body = packet[2:]
    return len(body) >= _FINDMY_MIN_BODY and any(any(body[o : o + n]) for o, n in FINDMY_KEY_FIELDS)


def _findmy_kept(packet: bytes) -> list[tuple[int, int]]:
    """The key fields that read as zero although the display stores them."""
    body = packet[2:]
    if len(body) < _FINDMY_MIN_BODY:
        return []
    return [
        (o, n)
        for bit, (o, n) in enumerate(FINDMY_KEY_FIELDS)
        if body[FINDMY_KEYS_SET] >> bit & 1 and not any(body[o : o + n])
    ]


def _findmy_stored(config: GlobalConfig | None) -> set[tuple[int, int]]:
    raw = config.findmy_config_raw if config is not None else None
    return {key for packet in _findmy_packets(raw or b"") for key in _findmy_kept(packet)}


def _findmy_without_keys(packet: bytes) -> bytes:
    if len(packet) - 2 < _FINDMY_MIN_BODY:
        return packet
    out = bytearray(packet)
    for offset, size in FINDMY_KEY_FIELDS:
        out[2 + offset : 2 + offset + size] = bytes(size)
    return bytes(out)


def find_secrets(config: GlobalConfig) -> list[str]:
    """The secrets a config carries, by name; never their values."""
    found = []
    security = config.security_config
    if security is not None and (security.encryption_enabled or any(security.encryption_key)):
        found.append("encryption key")
    if config.wifi_config is not None and any(config.wifi_config.password):
        found.append("WiFi password")
    if config.findmy_config_raw and any(_findmy_has_keys(p) for p in _findmy_packets(config.findmy_config_raw)):
        found.append("FindMy keys")
    return found


def stored_secrets(config: GlobalConfig) -> list[str]:
    """The secrets that the display stores but did not return (READ_IDENT level 11), by name."""
    found = []
    if config.wifi_config is not None and config.wifi_config.password_stored:
        found.append("WiFi password")
    if _findmy_stored(config):
        found.append("FindMy keys")
    return found


def missing_secrets(config: GlobalConfig, on_device: GlobalConfig | None) -> list[str]:
    """The secrets that ``config`` was read without and that a display with ``on_device`` does not have, by name.

    A display keeps a stored secret when an empty one is written: the WiFi password for the same name and
    encryption type, the FindMy keys always. Firmware that returns its secrets does not.
    """
    missing = stored_secrets(config)
    there = stored_secrets(on_device) if on_device is not None else []
    if "FindMy keys" in there and _findmy_stored(config) - _findmy_stored(on_device):
        there.remove("FindMy keys")
    if "WiFi password" in missing and "WiFi password" in there:
        wifi, stored = config.wifi_config, on_device.wifi_config if on_device is not None else None
        assert wifi is not None and stored is not None
        # A name of 32 bytes and the same name cut to 31 are one network: some clients cut it.
        size = 32 if any(wifi.ssid[31:]) and any(stored.ssid[31:]) else 31
        if (wifi.ssid[:size], wifi.encryption_type) != (stored.ssid[:size], stored.encryption_type):
            there.remove("WiFi password")
    return [name for name in missing if name not in there]


def unclaimed_form(config: GlobalConfig) -> GlobalConfig:
    """The config with its 0x27 as an unclaimed 3.0 device stores every 0x27 it is written.

    The firmware's ``unclaimed_form`` (od_cfg_policy.c) clears ``encryption_enabled``, the key,
    the show-key flag and the first reserved byte on every write to an unclaimed device.
    """
    security: SecurityConfig | None = config.security_config
    if security is None:
        return config
    return dataclasses.replace(
        config,
        security_config=dataclasses.replace(
            security,
            encryption_enabled=0,
            encryption_key=bytes(16),
            flags=security.flags & ~_SHOW_KEY_ON_SCREEN,
            reserved=bytes(1) + security.reserved[1:],
        ),
    )


def strip_secrets(config: GlobalConfig) -> GlobalConfig:
    """The config without secrets, in the form an unclaimed 3.0 device stores.

    The 0x27 in its unclaimed form (``unclaimed_form``), the 0x26 password zeroed, and the key
    fields of every 0x2D zeroed in place; the other FindMy settings stay.
    """
    config = unclaimed_form(config)
    wifi: WifiConfig | None = config.wifi_config
    if wifi is not None:
        wifi = dataclasses.replace(wifi, password=bytes(32))
    findmy = config.findmy_config_raw
    if findmy:
        findmy = b"".join(_findmy_without_keys(p) for p in _findmy_packets(findmy))
    return dataclasses.replace(config, wifi_config=wifi, findmy_config_raw=findmy)


# ── a checked write ──────────────────────────────────────────────────────────


def without_security(config: GlobalConfig) -> bytes:
    """The serialised config without its 0x27, which the firmware rewrites on store."""
    return serialize_config(dataclasses.replace(config, security_config=None))


def _as_returned(written: GlobalConfig, stored: GlobalConfig) -> GlobalConfig:
    """``written`` without the secrets that ``stored`` says the display has but does not return."""
    wifi, findmy = written.wifi_config, written.findmy_config_raw
    if wifi is not None and stored.wifi_config is not None and stored.wifi_config.password_stored:
        wifi = dataclasses.replace(wifi, password=bytes(32), reserved=b"")
    if findmy and stored.findmy_config_raw and len(findmy) == len(stored.findmy_config_raw):
        packets = []
        for packet, back in zip(_findmy_packets(findmy), _findmy_packets(stored.findmy_config_raw), strict=True):
            out = bytearray(packet)
            for offset, size in _findmy_kept(back):
                out[2 + offset : 2 + offset + size] = bytes(size)
            packets.append(bytes(out))
        findmy = b"".join(packets)
    return dataclasses.replace(written, wifi_config=wifi, findmy_config_raw=findmy)


async def write_and_verify(dev: Device, config: GlobalConfig) -> bool:
    """Write ``config``, read it back and compare. A secret that reads as "stored" counts as written.

    Returns:
        Whether the device stored the security packet (0x27) in its own form, which the firmware
        does on every store (``unclaimed_form`` unclaimed, the key at rest claimed; od_cfg_policy.c).

    Raises:
        ConfigMismatchError: Anything but the 0x27 differs; the write may have been interrupted.
    """
    config = config_for_firmware(config, dev.profile.firmware)  # the form the write stores
    await dev.config.write(config)
    stored = await dev.config.read()
    config = _as_returned(config, stored)
    if without_security(stored) != without_security(config):
        raise ConfigMismatchError(
            f"The config read back ({len(serialize_config(stored))} bytes) does not match what was written "
            f"({len(serialize_config(config))} bytes). Keep your backup; the write may have been interrupted."
        )
    return serialize_config(stored) != serialize_config(config)
