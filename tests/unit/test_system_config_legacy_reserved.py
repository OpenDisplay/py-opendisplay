"""Callers that still set SystemConfig's old 15-byte ``reserved`` on a config read from a device."""

from __future__ import annotations

from dataclasses import replace

import pytest

from opendisplay.models.config import SystemConfig
from opendisplay.models.config_json import _system_config_from_json, _system_config_to_json
from opendisplay.protocol.config_serializer import serialize_system_config

_HEAD = bytes.fromhex("02000100ff")
_PINS_2_3 = bytes.fromhex("0607")
# Two held pins, their mask and a nonzero tail, in the old bytes 5-19 layout.
_HOLD_BLOB = bytes.fromhex("2726000000000000" + "02" + "010203040506")


def _payload(blob: bytes) -> bytes:
    return _HEAD + blob + _PINS_2_3


@pytest.mark.parametrize("legacy", [bytes(15), _HOLD_BLOB], ids=["zero", "hold-pins"])
@pytest.mark.parametrize(
    "slots",
    [bytes(8), b"\xff" * 8, b"\x00\xff" * 4],
    ids=["zero-slots", "ff-slots", "mixed-slots"],
)
def test_legacy_reserved_replaces_unused_slots(slots: bytes, legacy: bytes) -> None:
    parsed = SystemConfig.from_bytes(_payload(slots + bytes(7)))
    system = replace(parsed, reserved=legacy)

    assert serialize_system_config(system) == _payload(legacy)
    fields = _system_config_to_json(system)
    assert fields["reserved"] == (legacy.hex() if any(legacy) else "0x0")
    assert serialize_system_config(_system_config_from_json(fields)) == _payload(legacy)


def test_legacy_reserved_matching_hold_fields_is_accepted() -> None:
    parsed = SystemConfig.from_bytes(_payload(_HOLD_BLOB))
    legacy = _HOLD_BLOB[:9] + bytes(6)

    assert serialize_system_config(replace(parsed, reserved=legacy)) == _payload(legacy)


@pytest.mark.parametrize(
    "legacy",
    [bytes(15), b"\x28" + _HOLD_BLOB[1:], _HOLD_BLOB[:8] + b"\x01" + _HOLD_BLOB[9:]],
    ids=["zero", "other-pin", "other-mask"],
)
def test_legacy_reserved_conflicting_with_parsed_hold_pins_is_rejected(legacy: bytes) -> None:
    system = replace(SystemConfig.from_bytes(_payload(_HOLD_BLOB)), reserved=legacy)

    with pytest.raises(ValueError, match="legacy reserved bytes are ambiguous"):
        serialize_system_config(system)
    with pytest.raises(ValueError, match="legacy reserved bytes are ambiguous"):
        _system_config_to_json(system)
