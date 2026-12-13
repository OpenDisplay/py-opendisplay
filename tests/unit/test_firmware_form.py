"""Colour scheme 8 versus BWGBRY + frame_split HALVES: the form each firmware takes.

Firmware 2.x and Unified 3.0/3.1 route a dual-controller panel's halves by scheme 8; 3.2 says it
with scheme 4 + HALVES and refuses 8. The library writes the device's form and refuses an upload
to a device that stores the other one.
"""

from __future__ import annotations

import dataclasses

import pytest
from PIL import Image
from test_device_upload_flow import _FakeConnection, _make_config
from test_profile import FW3, _config, _display, _mode

from opendisplay import OpenDisplayDevice
from opendisplay.exceptions import ProtocolError
from opendisplay.models.capabilities import DeviceCapabilities
from opendisplay.models.enums import ColorScheme
from opendisplay.models.firmware import FirmwareVersion
from opendisplay.models.firmware_form import config_for_firmware
from opendisplay.models.frame_layout import FrameLayout
from opendisplay.models.panel_drive import LengthPrefixedPacket
from opendisplay.panels import PanelDatabase, apply_migration, plan_move

HALVES = FrameLayout(frame_split=1)


def _fw(major: int, minor: int) -> FirmwareVersion:
    return {**FW3, "major": major, "minor": minor}


def _split(**overrides):  # type: ignore[no-untyped-def]
    return _config(displays=[_display(panel_ic_type=0x0042, color_scheme=8, **overrides)])


def _halves():  # type: ignore[no-untyped-def]
    return _config(displays=[_display(panel_ic_type=0x0042, color_scheme=4, frame_split=1)])


@pytest.mark.parametrize(("major", "minor"), [(3, 2), (3, 3), (4, 0)])
def test_layout_aware_firmware_gets_bwgbry_halves(major: int, minor: int) -> None:
    display = config_for_firmware(_split(), _fw(major, minor)).displays[0]
    assert (display.color_scheme, display.frame_layout) == (4, HALVES)


@pytest.mark.parametrize(("major", "minor"), [(3, 1), (3, 0), (2, 27)])
def test_older_firmware_gets_scheme_8(major: int, minor: int) -> None:
    display = config_for_firmware(_halves(), _fw(major, minor)).displays[0]
    assert (display.color_scheme, display.frame_layout) == (8, FrameLayout())


def test_the_two_forms_round_trip() -> None:
    assert config_for_firmware(config_for_firmware(_split(), _fw(3, 2)), _fw(3, 1)) == _split()


@pytest.mark.parametrize(
    ("config", "major", "minor"),
    [
        (_split(), 3, 1),  # already the old form
        (_halves(), 3, 2),  # already the new form
        (_config(displays=[_display(color_scheme=4)]), 3, 1),  # plain BWGBRY
        (_config(displays=[_display(color_scheme=4, frame_split=1, row_order=1)]), 3, 1),  # not just HALVES
        (_split(row_order=1), 3, 2),  # scheme 8 with its own layout: left for the encoder to refuse
    ],
)
def test_anything_else_is_the_same_object(config, major: int, minor: int) -> None:  # type: ignore[no-untyped-def]
    assert config_for_firmware(config, _fw(major, minor)) is config


def test_other_displays_are_left_alone() -> None:
    second = _display(instance_number=1, color_scheme=0)
    config = dataclasses.replace(_split(), displays=[_split().displays[0], second])
    assert config_for_firmware(config, _fw(3, 2)).displays[1] is second


# ── drive modes (0xAE) name their own scheme ────────────────────────────────


def _with_modes(config, *modes):  # type: ignore[no-untyped-def]
    return dataclasses.replace(config, length_prefixed_packets=list(modes))


def _schemes(config) -> list[int]:  # type: ignore[no-untyped-def]
    return [m.color_scheme for m in config.display_modes]


def test_a_mode_naming_scheme_8_follows_the_display_on_3_2() -> None:
    # The EE02 after its update to 3.2.0: display 4 + HALVES, mode 0 still 8, and the firmware
    # flagged it NEEDS_MIGRATION (od_cfg_has_drive_data wants mode 0 = the display's scheme or 0xFF).
    config = _with_modes(_split(), _mode(0, "full", scheme=8), _mode(1, "fast", scheme=8))
    assert _schemes(config_for_firmware(config, _fw(3, 2))) == [4, 4]


def test_a_mode_follows_back_to_scheme_8_before_3_2() -> None:
    config = _with_modes(_halves(), _mode(0, "full", scheme=4))
    assert _schemes(config_for_firmware(config, _fw(3, 1))) == [8]


def test_converting_a_mode_removes_its_alternate_in_the_same_write() -> None:
    mode = _mode(0, "full", scheme=8)
    own = LengthPrefixedPacket(7, 0xB4, b"\x00\x01")
    other = LengthPrefixedPacket(0, 0xB5, b"\x01\xb1")
    config = _with_modes(_split(), mode, own, other)
    config.displays.append(_display(instance_number=1))
    written = config_for_firmware(config, _fw(3, 2))
    assert written.length_prefixed_packets == [_mode(0, "full", scheme=4), other]
    assert config_for_firmware(_with_modes(_split(), own, other), _fw(3, 2)).length_prefixed_packets == [own, other]

    # Given the existing panel packet, migration only needs the firmware-form rewrite.
    panel = LengthPrefixedPacket(0, 0xB1, bytes(13))
    config.length_prefixed_packets.insert(0, panel)
    plan = plan_move(config, PanelDatabase.load(), firmware=_fw(3, 2))
    assert plan.needed and not plan.blocked and plan.remove == (own,) and not plan.add
    assert config_for_firmware(apply_migration(config, plan), _fw(3, 2)).length_prefixed_packets == [
        panel,
        *written.length_prefixed_packets,
    ]


def test_inheriting_modes_other_schemes_and_other_displays_modes_are_kept() -> None:
    config = _with_modes(
        _split(),
        _mode(0, "full"),  # inherit
        _mode(1, "mono", scheme=0),
        _mode(0, "full", instance=1, scheme=8),  # a display that was not converted
    )
    assert config_for_firmware(config, _fw(3, 2)).length_prefixed_packets[1:] == config.length_prefixed_packets[1:]
    assert _schemes(config_for_firmware(config, _fw(3, 2))) == [0xFF, 0, 8]


def test_modes_round_trip_with_their_display() -> None:
    config = _with_modes(_split(), _mode(0, "full", scheme=8), _mode(1, "mono", scheme=0))
    assert config_for_firmware(config_for_firmware(config, _fw(3, 2)), _fw(3, 1)) == config


# ── the device: writes the firmware's form, refuses uploads in the other one ────


def _device(firmware: FirmwareVersion | None, scheme: int = 8) -> tuple[OpenDisplayDevice, _FakeConnection]:
    config = _make_config(color_scheme=scheme)
    caps = DeviceCapabilities(width=4, height=4, color_scheme=ColorScheme(scheme))
    device = OpenDisplayDevice(mac_address="AA:BB:CC:DD:EE:FF", config=config, capabilities=caps, max_queue_size=1)
    fake = _FakeConnection([b"\x00\x41"] * 8)
    device._attach(fake)
    device._fw_version = firmware
    return device, fake


@pytest.mark.parametrize(("minor", "scheme", "split"), [(2, 4, 1), (1, 8, 0)])
async def test_write_config_stores_the_firmware_form(
    minor: int, scheme: int, split: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    from opendisplay.device import facade  # pylint: disable=import-outside-toplevel

    serialized = []
    real = facade.serialize_config
    monkeypatch.setattr(facade, "serialize_config", lambda c: serialized.append(c) or real(c))
    device, _ = _device(_fw(3, minor))

    await device.write_config(_make_config(color_scheme=8))

    display = serialized[0].displays[0]
    assert (display.color_scheme, display.frame_split) == (scheme, split)


async def test_upload_to_a_3_2_device_storing_scheme_8_is_refused_before_sending() -> None:
    device, fake = _device(_fw(3, 2))

    with pytest.raises(ProtocolError, match="form this firmware cannot draw.*opendisplay migrate"):
        await device.upload_image(Image.new("RGB", (4, 4), "white"))
    assert fake.written == []


async def test_upload_to_a_3_1_device_storing_scheme_8_goes_ahead() -> None:
    device, fake = _device(_fw(3, 1))
    fake._responses = []

    with pytest.raises(RuntimeError, match="no responses left"):
        await device.upload_image(Image.new("RGB", (4, 4), "white"))
    assert fake.written


async def test_an_unknown_firmware_version_is_not_guessed() -> None:
    device, fake = _device(None)
    fake._responses = []

    with pytest.raises(RuntimeError, match="no responses left"):
        await device.upload_image(Image.new("RGB", (4, 4), "white"))
    assert fake.written
