"""Identity and the frame layout under the OpenDisplay standard (opendisplay_protocol.h § 11.2-11.3).

A layout that reorders pixels goes only to a display that applies it: one that reports the
standard (READ_IDENT proto_minor >= 9), or OpenDisplay firmware (fw_target 0x01-0x06) on 3.2 or
later. A third-party display (fw_target 0x80) derives nothing from its 0x0043 version.
"""

from __future__ import annotations

import dataclasses

import pytest
from PIL import Image
from test_profile import FW3, _config, _display

from opendisplay import OpenDisplayDevice
from opendisplay.exceptions import DeepSleepCycleNotSupportedError, FrameLayoutError, OpenDisplayTimeoutError
from opendisplay.models.enums import ColorScheme, FrameSplit, RowOrder
from opendisplay.models.firmware import FirmwareVersion
from opendisplay.models.firmware_form import config_for_firmware, honours_frame_layout
from opendisplay.models.ident import DeviceIdent, FirmwareTarget
from opendisplay.protocol.responses import parse_read_ident

FW32: FirmwareVersion = {**FW3, "minor": 2}
FW31: FirmwareVersion = {**FW3, "minor": 1}

READ_FW_VERSION = b"\x00\x43"
READ_IDENT = b"\x00\x46"


def _version_reply(major: int, minor: int) -> bytes:
    return b"\x00\x43" + bytes([major, minor, 40]) + b"0" * 40 + b"\x02"


def _ident_reply(proto_minor: int, target: int) -> bytes:
    """No display records; tail with no flags, max_config 4000; board_len 0."""
    return bytes([0x00, 0x46, proto_minor, target, 0]) + bytes.fromhex("00a00f00000000")


def _ident(proto_minor: int, target: int) -> DeviceIdent:
    return parse_read_ident(_ident_reply(proto_minor, target))


# ── the rule (§ 11.3) ────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("firmware", "ident", "honours"),
    [
        (FW32, _ident(5, FirmwareTarget.ESP32), True),  # OpenDisplay firmware 3.2
        (FW31, _ident(5, FirmwareTarget.ESP32), False),  # 3.1 ignores bytes 33-41
        (FW31, _ident(9, FirmwareTarget.ESP32), True),  # reports the standard
        (FW32, _ident(5, FirmwareTarget.TELINK), True),
        ({**FW3, "major": 4, "minor": 0}, _ident(5, FirmwareTarget.NRF52840), True),
        (FW32, None, False),  # no identity: nothing shows it applies the layout
        (None, _ident(5, FirmwareTarget.ESP32), False),  # version unknown
        (FW32, _ident(5, FirmwareTarget.THIRD_PARTY), False),  # its 3.2 is its own version
        (FW3, _ident(9, FirmwareTarget.THIRD_PARTY), True),  # third party meeting the standard
        (FW32, _ident(5, 0x7F), False),  # neither OpenDisplay firmware nor third party
    ],
)
def test_which_displays_apply_a_reordering_layout(
    firmware: FirmwareVersion | None, ident: DeviceIdent | None, honours: bool
) -> None:
    assert honours_frame_layout(firmware, ident) is honours


def test_third_party_target_and_standard_flags() -> None:
    third = _ident(9, 0x80)
    assert third.fw_target is FirmwareTarget.THIRD_PARTY
    assert (third.third_party, third.opendisplay_firmware, third.conforms) == (True, False, True)
    od = _ident(5, FirmwareTarget.TELINK)
    assert (od.third_party, od.opendisplay_firmware, od.conforms) == (False, True, False)


def test_a_third_party_display_is_never_given_scheme_8() -> None:
    """Its 0x0043 might read 3.0, but that is its own version: the standard retires scheme 8."""
    halves = _config(displays=[_display(color_scheme=ColorScheme.BWGBRY, frame_split=FrameSplit.HALVES)])
    assert config_for_firmware(halves, FW3) is not halves  # OpenDisplay 3.0 takes scheme 8
    assert config_for_firmware(halves, FW3, _ident(9, FirmwareTarget.THIRD_PARTY)) is halves


def test_a_third_party_display_gets_no_deep_sleep_cycle() -> None:
    from opendisplay.device.sleep import require_deep_sleep_cycle  # pylint: disable=import-outside-toplevel
    from opendisplay.models.enums import ICType  # pylint: disable=import-outside-toplevel

    config = _config(ic_type=ICType.ESP32_S3)
    require_deep_sleep_cycle(config, {**FW3, "minor": 3})  # OpenDisplay 3.3 on an ESP32
    with pytest.raises(DeepSleepCycleNotSupportedError, match="third-party"):
        require_deep_sleep_cycle(config, {**FW3, "minor": 3}, third_party=True)


# ── the upload path ──────────────────────────────────────────────────────────

FOLDED = _config(
    displays=[
        _display(pixel_width=16, pixel_height=4, color_scheme=ColorScheme.MONO, rotation=0, row_order=RowOrder.FOLD)
    ]
)
LINEAR = _config(displays=[_display(pixel_width=16, pixel_height=4, color_scheme=ColorScheme.MONO, rotation=0)])
UPLOAD_ACKS = [b"\x00\x70", b"\x00\x71", b"\x00\x72", b"\x00\x73"]


def _opcodes(written: list[bytes]) -> list[bytes]:
    return [w[:2] for w in written]


async def _upload(device: OpenDisplayDevice) -> None:
    await device.upload_image(Image.new("RGB", (16, 4), "white"), compress=False)


async def test_a_reordering_layout_reads_version_and_identity_first(fake_transport) -> None:
    fake = fake_transport([_version_reply(3, 2), _ident_reply(5, FirmwareTarget.ESP32), *UPLOAD_ACKS])
    async with OpenDisplayDevice(transport=fake, config=FOLDED) as device:
        await _upload(device)

    assert _opcodes(fake.written) == [READ_FW_VERSION, READ_IDENT, b"\x00\x70", b"\x00\x71", b"\x00\x72"]


@pytest.mark.parametrize(
    ("replies", "match"),
    [
        (
            [_version_reply(3, 1), _ident_reply(5, FirmwareTarget.ESP32)],
            "applies it from 3.2, and this display runs 3.1",
        ),
        ([_version_reply(3, 2), OpenDisplayTimeoutError("silent")], "did not identify itself"),
        ([_version_reply(3, 2), _ident_reply(5, FirmwareTarget.THIRD_PARTY)], "third-party firmware but reports"),
    ],
)
async def test_a_reordering_layout_is_refused_where_it_is_not_applied(fake_transport, replies, match) -> None:
    fake = fake_transport(replies)
    async with OpenDisplayDevice(transport=fake, config=FOLDED) as device:
        with pytest.raises(FrameLayoutError, match=match):
            await _upload(device)

    assert b"\x00\x70" not in _opcodes(fake.written)  # nothing was sent


async def test_2x_firmware_is_not_asked_for_its_identity(fake_transport) -> None:
    """2.x is silent on READ_IDENT; it does not apply the layout either way, so it is not asked."""
    fake = fake_transport([_version_reply(2, 27)])
    async with OpenDisplayDevice(transport=fake, config=FOLDED) as device:
        with pytest.raises(FrameLayoutError, match="did not identify itself"):
            await _upload(device)

    assert _opcodes(fake.written) == [READ_FW_VERSION]


async def test_a_linear_layout_reads_nothing_first(fake_transport) -> None:
    fake = fake_transport(UPLOAD_ACKS)
    async with OpenDisplayDevice(transport=fake, config=LINEAR) as device:
        await _upload(device)

    assert _opcodes(fake.written) == [b"\x00\x70", b"\x00\x71", b"\x00\x72"]


async def test_plane_invert_alone_is_linear(fake_transport) -> None:
    inverted = dataclasses.replace(LINEAR, displays=[dataclasses.replace(LINEAR.displays[0], plane_invert=1)])
    fake = fake_transport(UPLOAD_ACKS)
    async with OpenDisplayDevice(transport=fake, config=inverted) as device:
        await _upload(device)

    assert READ_FW_VERSION not in _opcodes(fake.written)


@pytest.mark.parametrize(
    "replies",
    [
        [OpenDisplayTimeoutError("silent")],
        [READ_IDENT],
        [READ_FW_VERSION] * (OpenDisplayDevice.MAX_STRAY_CONFIG_FRAMES + 1),
    ],
    ids=["silent", "malformed", "too-many-strays"],
)
async def test_inconclusive_layout_probe_is_not_repeated(fake_transport, replies) -> None:
    fake = fake_transport([_version_reply(3, 2), *replies])
    async with OpenDisplayDevice(transport=fake, config=FOLDED) as device:
        for _ in range(2):
            with pytest.raises(FrameLayoutError, match="did not identify itself"):
                await _upload(device)
    assert fake.written == [READ_FW_VERSION, READ_IDENT]


async def test_identity_is_read_once_per_object(fake_transport) -> None:
    fake = fake_transport([_version_reply(3, 2), _ident_reply(5, FirmwareTarget.ESP32), *UPLOAD_ACKS, *UPLOAD_ACKS])
    async with OpenDisplayDevice(transport=fake, config=FOLDED) as device:
        await _upload(device)
        await _upload(device)

    assert _opcodes(fake.written).count(READ_IDENT) == 1
    assert _opcodes(fake.written).count(READ_FW_VERSION) == 1


def _config_reply(config) -> bytes:  # noqa: ANN001
    from opendisplay.protocol import serialize_config  # pylint: disable=import-outside-toplevel

    blob = serialize_config(config)
    return b"\x00\x40\x00\x00" + len(blob).to_bytes(2, "little") + blob


async def test_connect_reuses_its_identity_for_the_layout(fake_transport) -> None:
    """opendisplay.connect() (Home Assistant's path) reads 0x0043 and READ_IDENT once, on connect."""
    import opendisplay  # pylint: disable=import-outside-toplevel

    fake = fake_transport(
        [_version_reply(3, 2), _ident_reply(5, FirmwareTarget.ESP32), _config_reply(FOLDED), *UPLOAD_ACKS]
    )
    async with opendisplay.connect(transport=fake) as dev:
        fake.written.clear()
        await dev.display.show(Image.new("RGB", (16, 4), "white"), compress=False)

    assert _opcodes(fake.written) == [b"\x00\x70", b"\x00\x71", b"\x00\x72"]


async def test_connect_refuses_the_layout_on_firmware_3_1(fake_transport) -> None:
    import opendisplay  # pylint: disable=import-outside-toplevel

    fake = fake_transport([_version_reply(3, 1), _ident_reply(5, FirmwareTarget.ESP32), _config_reply(FOLDED)])
    async with opendisplay.connect(transport=fake) as dev:
        fake.written.clear()
        with pytest.raises(FrameLayoutError, match="runs 3.1"):
            await dev.display.show(Image.new("RGB", (16, 4), "white"), compress=False)

    assert fake.written == []
