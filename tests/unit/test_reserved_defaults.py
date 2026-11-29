"""A config packet's ``reserved`` bytes need not be named: empty is all zero, whatever the size.

The protocol carves fields out of reserved bytes (the display packet's 13 became 4 in structs
2.5), so a caller that had to pass the exact count broke with every such revision.
"""

from __future__ import annotations

import dataclasses
import inspect
from collections.abc import Callable
from typing import Any

import pytest

from opendisplay.exceptions import FrameLayoutError
from opendisplay.models import config as models
from opendisplay.models.config_json import config_from_json, config_to_json
from opendisplay.models.frame_layout import FrameLayout
from opendisplay.protocol import config_serializer as ser

PACKETS: list[tuple[type[Any], Callable[[Any], bytes]]] = [
    (models.SystemConfig, ser.serialize_system_config),
    (models.ManufacturerData, ser.serialize_manufacturer_data),
    (models.PowerOption, ser.serialize_power_option),
    (models.DisplayConfig, ser.serialize_display_config),
    (models.LedConfig, ser.serialize_led_config),
    (models.DataBus, ser.serialize_data_bus),
    (models.SecurityConfig, ser.serialize_security_config),
    (models.TouchController, ser.serialize_touch_controller),
    (models.PassiveBuzzer, ser.serialize_passive_buzzer),
    (models.NfcConfig, ser.serialize_nfc_config),
    (models.FlashConfig, ser.serialize_flash_config),
    (models.WifiConfig, ser.serialize_wifi_config),
]


@pytest.mark.parametrize(("cls", "serialize"), PACKETS, ids=lambda p: getattr(p, "__name__", ""))
def test_reserved_defaults_to_empty_and_serializes_as_zeros(cls: type[Any], serialize: Callable[[Any], bytes]) -> None:
    assert inspect.signature(cls).parameters["reserved"].default == b""
    read = cls.from_bytes(bytes(cls.SIZE))  # as a device would return it: reserved at full size
    assert serialize(dataclasses.replace(read, reserved=b"")) == serialize(read)


@pytest.mark.parametrize("reserved", [b"", bytes(4), bytes(13)], ids=["empty", "4", "13 (8.4 and earlier)"])
def test_zero_reserved_of_any_size_is_the_default_layout(reserved: bytes) -> None:
    layout = FrameLayout(reserved=reserved)
    layout.check_defined()
    assert layout == FrameLayout()
    assert layout.is_default


@pytest.mark.parametrize("reserved", [b"\x01", bytes(4) + b"\x01", bytes(12) + b"\x01"])
def test_non_zero_reserved_is_still_refused(reserved: bytes) -> None:
    with pytest.raises(FrameLayoutError, match="reserved bytes must be zero"):
        FrameLayout(reserved=reserved).check_defined()


def test_a_display_built_without_reserved_round_trips_through_json() -> None:
    display = models.DisplayConfig.from_bytes(bytes(models.DisplayConfig.SIZE))
    config = models.GlobalConfig(
        system=models.SystemConfig.from_bytes(bytes(models.SystemConfig.SIZE)),
        manufacturer=dataclasses.replace(models.ManufacturerData.from_bytes(bytes(22)), reserved=b""),
        power=models.PowerOption.from_bytes(bytes(models.PowerOption.SIZE)),
        displays=[dataclasses.replace(display, reserved=b"")],
    )
    assert ser.serialize_config(config_from_json(config_to_json(config))) == ser.serialize_config(config)
