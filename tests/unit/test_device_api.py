"""opendisplay.connect() and Device: connect, read version, config and identity, build the profile."""

from __future__ import annotations

import asyncio
import dataclasses
from pathlib import Path
from typing import Any

import pytest

import opendisplay
from opendisplay import Device, Generation, OpenDisplayDevice, SlideshowConfig, redraw
from opendisplay.device import channel
from opendisplay.exceptions import (
    BLEConnectionError,
    ConfigParseError,
    InvalidResponseError,
    NoStoredConfigError,
    OpenDisplayTimeoutError,
)
from opendisplay.models.config import FlashConfig, GlobalConfig
from opendisplay.models.enums import ICType
from opendisplay.models.ident import FirmwareTarget
from opendisplay.models.panel_drive import LengthPrefixedPacket
from opendisplay.protocol.actions import parse_action_table
from opendisplay.protocol.commands import build_write_config_command
from opendisplay.protocol.config_parser import parse_config_response
from opendisplay.protocol.config_serializer import calculate_config_crc, serialize_config

BG22_CONFIG = parse_config_response(
    (Path(__file__).parent.parent / "fixtures" / "configs" / "bg22_alpha_drive_packets.bin").read_bytes()
)
ESP32_CONFIG = dataclasses.replace(
    BG22_CONFIG,
    system=dataclasses.replace(BG22_CONFIG.system, ic_type=ICType.ESP32_S3),
    length_prefixed_packets=[],
)

NO_CONFIG = bytes.fromhex("ff400000")
# SEC_STATUS of an unclaimed 3.0 device (connect() reads it before any handshake, piece 4).
SEC_UNCLAIMED = bytes.fromhex("005402000000000000441bf6c96440100e0100")
IDENT_V3_NO_DISPLAY = bytes.fromhex("004604010029a00f800003")  # E1002, Firmware_Unified 3.0.2, no config

READ_CONFIG = b"\x00\x40"
READ_FW_VERSION = b"\x00\x43"
READ_IDENT = b"\x00\x46"


def _version(major: int, minor: int, patch: int = 0) -> bytes:
    sha = b"0" * 40
    return b"\x00\x43" + bytes([major, minor, len(sha)]) + sha + bytes([patch])


def _config_reply(config: GlobalConfig) -> bytes:
    """One READ_CONFIG frame carrying the whole config: [echo:2][chunk:2][total:2][data]."""
    blob = serialize_config(config)
    return READ_CONFIG + b"\x00\x00" + len(blob).to_bytes(2, "little") + blob


def _opcodes(written: list[bytes]) -> list[bytes]:
    return [frame[:2] for frame in written]


def _blob_with_flash(config: GlobalConfig, flash_bodies: list[bytes]) -> bytes:
    """Build expected wire bytes independently of the serializer's FlashConfig loop."""
    body = serialize_config(config)[:-2] + b"".join(bytes([i, 0x2B]) + flash for i, flash in enumerate(flash_bodies))
    return body + calculate_config_crc(body).to_bytes(2, "little")


@pytest.mark.parametrize(
    ("records", "expected_counts"),
    [
        ([(0, 1), (1, 0)], []),
        ([(0, 1), (0, 1)], ["2 SD cards, but only one is supported"]),
        ([(0, 1), (1, 1)], ["2 SD cards, but only one is supported"]),
        ([(0, 0), (1, 0), (2, 0)], ["3 flash and SD card records (maximum 2)"]),
        (
            [(0, 1), (1, 1), (2, 0)],
            ["3 flash and SD card records (maximum 2)", "2 SD cards, but only one is supported"],
        ),
        ([(0, 0), (1, 0), (2, 0), (3, 0), (4, 0)], ["5 flash and SD card records (maximum 2)"]),
    ],
    ids=["nor-and-sd", "identical-sd", "two-sd", "three-nor", "both-limits", "five-nor"],
)
async def test_read_modify_write_warns_for_flash_counts_and_preserves_frames(
    records: list[tuple[int, int]], expected_counts: list[str], fake_transport, caplog: pytest.LogCaptureFixture
) -> None:
    base = dataclasses.replace(
        ESP32_CONFIG, flash_configs=[], data_extended=None, nfc_configs=[], findmy_config_raw=None, unparsed_tail=b""
    )
    flash_bodies = [
        bytes([instance, kind, 0, int(kind == 0), 5 + instance, 6, 7, 0xFF, 0, 0, 0, 0, 8]) + bytes(19)
        for instance, kind in records
    ]
    stored = _blob_with_flash(base, flash_bodies)
    reply = READ_CONFIG + b"\x00\x00" + len(stored).to_bytes(2, "little") + stored
    displays = [dataclasses.replace(base.displays[0], rotation=1)]
    expected = _blob_with_flash(dataclasses.replace(base, displays=displays), flash_bodies[:4])
    first, chunks = build_write_config_command(expected)
    frames = [first, *chunks]
    fake = fake_transport([reply, *_opcodes(frames)])

    async with OpenDisplayDevice(transport=fake) as dev:
        config = dev.config
        assert config is not None
        assert config.flash_configs == [FlashConfig.from_bytes(body) for body in flash_bodies]
        assert not caplog.messages
        await dev.write_config(dataclasses.replace(config, displays=displays))

    assert fake.written == [READ_CONFIG, *frames]
    assert len(caplog.messages) == len(expected_counts)
    for message, count in zip(caplog.messages, expected_counts, strict=True):
        assert count in message


async def test_connect_to_a_2x_device_reads_version_and_config_but_not_identity(fake_transport) -> None:
    fake = fake_transport([_version(2, 27, 1), _config_reply(ESP32_CONFIG)])

    async with opendisplay.connect(transport=fake) as dev:
        assert isinstance(dev, Device)
        assert dev.profile.generation is Generation.V2
        assert (dev.profile.width, dev.profile.height) == (184, 360)
        assert (dev.profile.ident, dev.profile.ident_missing) == (None, False)
        assert dev.config.cached is not None

    assert _opcodes(fake.written) == [READ_FW_VERSION, READ_CONFIG]
    assert READ_IDENT not in _opcodes(fake.written)


@pytest.mark.parametrize(
    ("operation", "info_fails"), [("write", False), ("set", True), ("off", False), ("unchanged", False)]
)
async def test_action_edits_keep_config_views_current_for_later_writes(fake_transport, operation, info_fails) -> None:
    info = bytes.fromhex("004c0101000000000001")
    table = LengthPrefixedPacket(0, 0xB2, bytes.fromhex("0a080100010105000000"))
    # The fresh read for the edit can include changes made since the device object connected.
    stored = dataclasses.replace(
        ESP32_CONFIG,
        displays=[dataclasses.replace(ESP32_CONFIG.displays[0], pixel_width=400)],
        length_prefixed_packets=[table] if operation in ("off", "unchanged") else [],
    )
    expected = dataclasses.replace(stored, length_prefixed_packets=[] if operation == "off" else [table])
    from_cache_write, cache_chunks = build_write_config_command(serialize_config(expected))
    cache_frames = [from_cache_write, *cache_chunks]
    edit_frames = []
    if operation != "unchanged":
        raw = serialize_config(expected)
        initial, chunks = build_write_config_command(len(raw).to_bytes(2, "little") + raw[2:])
        edit_frames = [initial, *chunks]
    edit_response = [*_opcodes(edit_frames), b"\x00\x4c" if info_fails else info] if edit_frames else []
    fake = fake_transport([_version(2, 27), info, _config_reply(stored), *edit_response, *_opcodes(cache_frames)])

    async with opendisplay.connect(transport=fake, config=ESP32_CONFIG) as dev:
        legacy = dev.legacy
        assert legacy.width == dev.profile.width == 184
        if operation == "write":
            await legacy.write_action_table(parse_action_table(table.body))
        elif operation == "off":
            await legacy.set_slideshow(None)
        elif info_fails:
            with pytest.raises(InvalidResponseError, match="ACTION_INFO"):
                await legacy.set_slideshow(SlideshowConfig(timer_minutes=1))
        else:
            await legacy.set_slideshow(SlideshowConfig(timer_minutes=1))

        assert legacy.config is dev.config.cached
        assert legacy.config is not None
        assert legacy.config.action_table == expected.action_table
        assert legacy.width == dev.profile.width == 400
        await legacy.write_config(legacy.config)

    edit_commands = [*edit_frames, b"\x00\x4c"] if edit_frames else []
    assert fake.written == [READ_FW_VERSION, b"\x00\x4c", READ_CONFIG, *edit_commands, *cache_frames]


async def test_connect_to_a_2x_efr32bg22_does_not_ask_for_the_identity(fake_transport) -> None:  # decision 3
    fake = fake_transport([_version(2, 26), _config_reply(BG22_CONFIG)])

    async with opendisplay.connect(transport=fake) as dev:
        assert dev.profile.generation is Generation.V2
        assert (dev.profile.ident, dev.profile.ident_missing) == (None, False)
        assert dev.profile.target is FirmwareTarget.EFR32BG22

    assert READ_IDENT not in _opcodes(fake.written)


async def test_connect_to_a_3_0_device_reads_its_identity(fake_transport) -> None:
    fake = fake_transport([_version(3, 0, 2), IDENT_V3_NO_DISPLAY, SEC_UNCLAIMED, NO_CONFIG])

    async with opendisplay.connect(transport=fake) as dev:
        assert dev.profile.generation is Generation.V3
        assert dev.profile.configured is False
        assert dev.profile.max_config == 4000
        assert dev.profile.target is FirmwareTarget.ESP32
        assert dev.config.cached is None

    assert _opcodes(fake.written) == [READ_FW_VERSION, READ_IDENT, b"\x00\x54", READ_CONFIG]


async def test_3_0_device_that_does_not_answer_the_identity_is_still_v3(fake_transport) -> None:  # Review Focus 1
    fake = fake_transport([_version(3, 0), OpenDisplayTimeoutError("silent"), _config_reply(ESP32_CONFIG)])

    async with opendisplay.connect(transport=fake) as dev:
        assert dev.profile.generation is Generation.V3
        assert (dev.profile.ident, dev.profile.ident_missing) == (None, True)
        assert dev.profile.configured is True

    # § 11.2(4): no identity and no key means an open display; SEC_STATUS is not asked.
    assert _opcodes(fake.written) == [READ_FW_VERSION, READ_IDENT, READ_CONFIG]


async def test_a_key_still_asks_sec_status_when_the_identity_is_missing(fake_transport) -> None:
    """A claimed display whose identity answer was lost still gets its session when a key is given."""
    fake = fake_transport(
        [_version(3, 0), OpenDisplayTimeoutError("silent"), SEC_UNCLAIMED, _config_reply(ESP32_CONFIG)]
    )

    async with opendisplay.connect(transport=fake, encryption_key=bytes(16)) as dev:
        assert dev.profile.ident_missing is True

    assert _opcodes(fake.written) == [READ_FW_VERSION, READ_IDENT, b"\x00\x54", READ_CONFIG]


async def test_stored_config_without_displays_connects_unconfigured_and_keeps_its_other_packets(
    fake_transport,
) -> None:
    # Firmware 3.0 stores a config write as sent, so a config without 0x20 is a real state. The
    # new entry point reads it leniently so that a repair keeps the other packets.
    stored = dataclasses.replace(BG22_CONFIG, displays=[])
    fake = fake_transport([_version(3, 0), IDENT_V3_NO_DISPLAY, SEC_UNCLAIMED, _config_reply(stored)])

    async with opendisplay.connect(transport=fake) as dev:
        assert dev.profile.configured is False
        assert dev.config.cached == parse_config_response(serialize_config(stored), require_display=False)
        assert dev.config.cached is not None
        assert dev.config.cached.security_config is not None
        assert dev.config.cached.length_prefixed_packets == BG22_CONFIG.length_prefixed_packets
        with pytest.raises(RuntimeError, match="capabilities unknown"):
            _ = dev.legacy.width


async def test_legacy_object_still_works_after_a_normal_connect(fake_transport) -> None:
    fake = fake_transport([_version(2, 27), _config_reply(ESP32_CONFIG)])

    async with opendisplay.connect(transport=fake) as dev:
        assert (dev.legacy.width, dev.legacy.height) == (184, 360)
        assert dev.legacy.config is dev.config.cached


async def test_legacy_open_display_device_stays_strict(fake_transport) -> None:
    fake = fake_transport([_config_reply(dataclasses.replace(ESP32_CONFIG, displays=[]))])

    with pytest.raises(ConfigParseError, match="display"):
        async with OpenDisplayDevice(transport=fake):
            pytest.fail("entered")


async def test_unknown_colour_scheme_does_not_stop_the_connect(fake_transport) -> None:  # Review Focus 3
    # An unknown 0x20 value, as a newer firmware might define. (Mode-level schemes such as
    # BWRY16 live in 0xAE packets and never in 0x20.)
    display = dataclasses.replace(ESP32_CONFIG.displays[0], color_scheme=0x7E)
    config = dataclasses.replace(ESP32_CONFIG, displays=[display])
    fake = fake_transport([_version(3, 0), IDENT_V3_NO_DISPLAY, SEC_UNCLAIMED, _config_reply(config)])

    async with opendisplay.connect(transport=fake) as dev:
        assert dev.profile.color_scheme == 0x7E
        assert dev.profile.configured is True
        assert dev.config.cached == parse_config_response(serialize_config(config))
        assert dev.legacy.config is dev.config.cached
        # The legacy object has the config but no capabilities (documented on Device.legacy).
        with pytest.raises(RuntimeError, match="capabilities unknown"):
            _ = dev.legacy.width


async def test_errors_from_the_config_read_propagate(fake_transport, monkeypatch) -> None:
    fake = fake_transport([_version(2, 27)])

    async def not_connected(self: OpenDisplayDevice) -> bytes:
        raise RuntimeError("Not connected")

    monkeypatch.setattr(OpenDisplayDevice, "_read_config_bytes", not_connected)

    with pytest.raises(RuntimeError, match="Not connected"):
        async with opendisplay.connect(transport=fake):
            pytest.fail("entered despite the failed config read")

    assert fake.is_connected is False


async def test_a_config_the_parser_rejects_for_another_reason_still_fails(fake_transport) -> None:
    reply = bytearray(_config_reply(ESP32_CONFIG))
    reply[6 + 3 + 1] = 0x7D  # first packet's type byte: an unknown legacy id where the system packet was
    fake = fake_transport([_version(2, 27), bytes(reply)])

    with pytest.raises(ConfigParseError, match="system"):
        async with opendisplay.connect(transport=fake):
            pytest.fail("entered")

    assert fake.is_connected is False


async def test_failure_while_building_the_profile_closes_the_link(fake_transport) -> None:  # Review Focus 4
    fake = fake_transport([b"\x00\x43\x01"])  # truncated version reply

    with pytest.raises(InvalidResponseError):
        async with opendisplay.connect(transport=fake):
            pytest.fail("entered despite the failed version read")

    assert fake.is_connected is False


async def test_cancellation_while_building_the_profile_closes_the_link(fake_transport) -> None:  # Review Focus 4
    import asyncio

    fake = fake_transport([_version(2, 27), asyncio.CancelledError()])

    with pytest.raises(asyncio.CancelledError):
        async with opendisplay.connect(transport=fake):
            pytest.fail("entered despite the cancelled config read")

    assert fake.is_connected is False


async def test_leaving_the_context_closes_the_link(fake_transport) -> None:
    fake = fake_transport([_version(2, 27), _config_reply(ESP32_CONFIG)])

    async with opendisplay.connect(transport=fake):
        assert fake.is_connected is True

    assert fake.is_connected is False


async def test_config_read_on_a_device_without_config_raises(fake_transport) -> None:
    fake = fake_transport([_version(3, 0), IDENT_V3_NO_DISPLAY, SEC_UNCLAIMED, NO_CONFIG, NO_CONFIG])

    async with opendisplay.connect(transport=fake) as dev:
        with pytest.raises(NoStoredConfigError):
            await dev.config.read()


async def test_config_read_returns_and_caches_the_stored_config(fake_transport) -> None:
    fake = fake_transport([_version(2, 27), _config_reply(ESP32_CONFIG), _config_reply(BG22_CONFIG)])

    async with opendisplay.connect(transport=fake) as dev:
        config = await dev.config.read()

        assert config.system.ic_type == ICType.EFR32BG22
        assert dev.config.cached is config


async def test_config_write_refreshes_the_profile(fake_transport) -> None:
    blob = serialize_config(ESP32_CONFIG)
    chunks = 1 + max(0, (len(blob) - 200 + 199) // 200)
    acks = [b"\x00\x41"] + [b"\x00\x42"] * (chunks - 1)
    fake = fake_transport(
        [_version(3, 0), IDENT_V3_NO_DISPLAY, SEC_UNCLAIMED, NO_CONFIG]
        + acks
        + [_version(3, 0), _config_reply(ESP32_CONFIG), IDENT_V3_NO_DISPLAY]
    )

    async with opendisplay.connect(transport=fake) as dev:
        assert dev.profile.configured is False

        await dev.config.write(ESP32_CONFIG)

        assert dev.profile.configured is True
        assert dev.config.cached is not None


CONFIG_CLEAR = b"\x00\x45"


async def test_clearing_the_config_sends_config_clear_and_refreshes_the_profile(fake_transport) -> None:
    fake = fake_transport(
        [_version(3, 0), IDENT_V3_NO_DISPLAY, SEC_UNCLAIMED, _config_reply(ESP32_CONFIG)]
        + [bytes.fromhex("00450000")]
        + [_version(3, 0), NO_CONFIG, IDENT_V3_NO_DISPLAY]
    )

    async with opendisplay.connect(transport=fake) as dev:
        assert dev.profile.configured is True
        written_before = len(fake.written)

        await dev.config.clear()

        assert fake.written[written_before] == CONFIG_CLEAR
        assert dev.config.cached is None
        assert dev.profile.configured is False


async def test_a_refused_config_clear_raises_and_reads_nothing_more(fake_transport) -> None:
    from opendisplay.exceptions import ConfigClearError

    fake = fake_transport(
        [_version(3, 0), IDENT_V3_NO_DISPLAY, SEC_UNCLAIMED, _config_reply(ESP32_CONFIG), bytes.fromhex("ff450000")]
    )

    async with opendisplay.connect(transport=fake) as dev:
        with pytest.raises(ConfigClearError):
            await dev.config.clear()

        assert _opcodes(fake.written)[-1] == CONFIG_CLEAR
        assert dev.config.cached is not None


async def test_a_raw_command_is_sent_verbatim_and_its_reply_returned(fake_transport) -> None:
    fake = fake_transport([bytes.fromhex("00450000")])
    device = OpenDisplayDevice(transport=fake, auto_interrogate=False)
    await device.__aenter__()

    assert await device.send_raw(bytes.fromhex("0045")) == bytes.fromhex("00450000")
    assert await device.send_raw(bytes.fromhex("000f"), reply=False) is None

    assert fake.written == [bytes.fromhex("0045"), bytes.fromhex("000f")]


def _write_acks(config: GlobalConfig) -> list[bytes]:
    blob = serialize_config(config)
    chunks = 1 + max(0, (len(blob) - 200 + 199) // 200)
    return [b"\x00\x41"] + [b"\x00\x42"] * (chunks - 1)


# Spectra and similar panels may redraw after a config write and answer nothing meanwhile. The
# write notes the redraw (opendisplay.redraw); the library's own transports then wait for the
# read-back's replies. ConfigView.write itself sends the read-back once and never retries it.

ADDRESS = "AA:BB:CC:DD:EE:FF"


def _with_address(fake: Any) -> Any:
    fake.mac_address = ADDRESS
    return fake


async def test_config_write_notes_a_redraw_and_reads_back_once(fake_transport) -> None:
    fake = _with_address(
        fake_transport(
            [_version(3, 0), IDENT_V3_NO_DISPLAY, SEC_UNCLAIMED, NO_CONFIG]
            + _write_acks(ESP32_CONFIG)
            + [_version(3, 0), _config_reply(ESP32_CONFIG), IDENT_V3_NO_DISPLAY]
        )
    )

    async with opendisplay.connect(transport=fake) as dev:
        written_before = len(fake.written)
        await dev.config.write(ESP32_CONFIG)

        assert dev.profile.configured is True
        assert redraw.remaining(ADDRESS) > 0
        read_back = [f[:2] for f in fake.written[written_before:] if f[:2] == READ_FW_VERSION]
        assert len(read_back) == 1


async def test_a_silent_read_back_is_not_retried_by_the_config_view(fake_transport) -> None:
    fake = _with_address(
        fake_transport(
            [_version(3, 0), IDENT_V3_NO_DISPLAY, SEC_UNCLAIMED, NO_CONFIG]
            + _write_acks(ESP32_CONFIG)
            + [OpenDisplayTimeoutError("silent")] * 5
        )
    )

    async with opendisplay.connect(transport=fake) as dev:
        with pytest.raises(OpenDisplayTimeoutError):
            await dev.config.write(ESP32_CONFIG)

    assert len(fake._responses) == 4  # one read-back attempt consumed one scripted silence


async def test_a_refused_config_write_notes_nothing(fake_transport) -> None:
    from opendisplay.exceptions import ConfigWriteBusyError

    fake = _with_address(
        fake_transport([_version(3, 0), IDENT_V3_NO_DISPLAY, SEC_UNCLAIMED, NO_CONFIG, bytes.fromhex("ff410100")])
    )

    async with opendisplay.connect(transport=fake) as dev:
        with pytest.raises(ConfigWriteBusyError):
            await dev.config.write(ESP32_CONFIG)

    assert redraw.remaining(ADDRESS) == 0


def test_the_config_view_has_no_retry_loop_left() -> None:
    from opendisplay.device import api

    assert not hasattr(api, "_REDRAW_RETRIES") and not hasattr(api, "_REDRAW_WAIT_S")


async def test_a_reboot_notes_a_redraw(fake_transport) -> None:
    fake = _with_address(fake_transport([]))
    device = OpenDisplayDevice(transport=fake, auto_interrogate=False)
    await device.__aenter__()

    await device.reboot()

    assert redraw.remaining(ADDRESS) > 0


async def test_a_reboot_whose_write_is_cut_off_by_the_reset_succeeds(fake_transport) -> None:
    """The device resets before it confirms the write: the link drops under the write itself."""
    fake = _with_address(fake_transport([]))
    device = OpenDisplayDevice(transport=fake, auto_interrogate=False)
    await device.__aenter__()

    async def dropped(data: bytes, response: bool = True, drain_stale: bool = True) -> None:
        fake.written.append(data)
        raise BLEConnectionError("link dropped")

    fake.write_command = dropped

    await device.reboot()

    assert fake.written  # the command went out
    assert redraw.remaining(ADDRESS) > 0


@pytest.mark.parametrize("command", ["reboot", "trigger_dfu_bootloader", "deep_sleep", "power_off"])
async def test_a_last_write_that_is_never_confirmed_does_not_hang(fake_transport, monkeypatch, command: str) -> None:
    """The device is gone before it confirms the write, and CoreBluetooth never completes it (seen on an E1002)."""
    fake = _with_address(fake_transport([]))
    device = OpenDisplayDevice(transport=fake, auto_interrogate=False)
    await device.__aenter__()
    monkeypatch.setattr(channel, "LAST_WRITE_TIMEOUT", 0.05)

    async def never_confirmed(data: bytes, response: bool = True, drain_stale: bool = True) -> None:
        fake.written.append(data)
        await asyncio.Event().wait()

    fake.write_command = never_confirmed

    async with asyncio.timeout(2):
        await getattr(device, command)()

    assert fake.written  # the command went out


def test_conflicting_addressing_is_rejected() -> None:  # Review Focus 5
    with pytest.raises(ValueError, match="exactly one addressing mode"):
        opendisplay.connect("AA:BB:CC:DD:EE:FF", host="10.0.0.5")


def test_address_and_name_together_are_rejected() -> None:
    with pytest.raises(ValueError, match="mac_address or device_name"):
        opendisplay.connect("AA:BB:CC:DD:EE:FF", name="OD4064C9")


async def test_auto_interrogate_false_sends_no_config_read(fake_transport) -> None:
    fake = fake_transport([])

    async with OpenDisplayDevice(transport=fake, auto_interrogate=False) as device:
        assert device.config is None

    assert fake.written == []


async def test_default_still_interrogates(fake_transport) -> None:
    fake = fake_transport([_config_reply(ESP32_CONFIG)])

    async with OpenDisplayDevice(transport=fake) as device:
        assert device.config is not None

    assert _opcodes(fake.written) == [READ_CONFIG]


@pytest.mark.parametrize(
    "replies",
    [[bytes.fromhex("00460401")], [READ_CONFIG] * (OpenDisplayDevice.MAX_STRAY_CONFIG_FRAMES + 1)],
    ids=["malformed", "too-many-strays"],
)
async def test_3_0_device_with_an_unusable_identity_reply_still_connects(fake_transport, caplog, replies) -> None:
    fake = fake_transport([_version(3, 0), *replies, _config_reply(ESP32_CONFIG)])

    async with opendisplay.connect(transport=fake) as dev:
        assert dev.profile.generation is Generation.V3
        assert (dev.profile.ident, dev.profile.ident_missing) == (None, True)

    assert "identity" in caplog.text.lower()


async def test_link_loss_during_the_identity_read_still_fails_the_connect(fake_transport) -> None:
    fake = fake_transport([_version(3, 0), BLEConnectionError("link lost"), SEC_UNCLAIMED, _config_reply(ESP32_CONFIG)])

    with pytest.raises(BLEConnectionError):
        async with opendisplay.connect(transport=fake):
            pytest.fail("entered despite the lost link")

    assert fake.is_connected is False


# Piece 4 changed this on purpose (piece 2b pinned the old failure). connect() now reads the
# firmware version and, on 3.0, READ_IDENT and SEC_STATUS before any handshake, and picks the scheme from them:
# a 2.x key no longer reaches the 2.x handshake on a 3.0 device, so the caller learns what the
# device is instead of failing with status 0x03 / 0x05 before a profile exists.


async def test_a_key_on_an_unclaimed_3_0_device_needs_no_handshake(fake_transport) -> None:
    fake = fake_transport([_version(3, 0, 2), IDENT_V3_NO_DISPLAY, SEC_UNCLAIMED, NO_CONFIG])

    async with opendisplay.connect(transport=fake, encryption_key=bytes(16)) as dev:
        assert dev.profile.generation is Generation.V3

    assert _opcodes(fake.written) == [READ_FW_VERSION, READ_IDENT, b"\x00\x54", READ_CONFIG]
    assert b"\x00\x50" not in _opcodes(fake.written)


async def test_only_a_2x_key_for_a_claimed_3_0_device_fails_after_reading_what_it_is(fake_transport) -> None:
    from opendisplay import LegacyKey
    from opendisplay.sec2.errors import Sec2KeyRequiredError

    claimed = bytes.fromhex("005402020000000000441bf6c96440100e0100")
    fake = fake_transport([_version(3, 0, 2), IDENT_V3_NO_DISPLAY, claimed])

    with pytest.raises(Sec2KeyRequiredError):
        async with opendisplay.connect(transport=fake, encryption_key=LegacyKey(bytes(16))):
            pytest.fail("entered")

    assert _opcodes(fake.written) == [READ_FW_VERSION, READ_IDENT, b"\x00\x54"]  # never the 2.x handshake
    assert fake.is_connected is False


# ── a config kept from an earlier connection ─────────────────────────────────


def _ident_for(config: GlobalConfig) -> bytes:
    """READ_IDENT of an ESP32 on 3.0 whose display records repeat ``config``'s displays."""
    records = b"".join(
        d.panel_ic_type.to_bytes(2, "little")
        + d.pixel_width.to_bytes(2, "little")
        + d.pixel_height.to_bytes(2, "little")
        + bytes([d.color_scheme])
        for d in config.displays
    )
    return READ_IDENT + bytes([4, FirmwareTarget.ESP32, len(config.displays)]) + records + bytes.fromhex("29a00f800003")


async def test_a_kept_config_that_matches_the_identity_is_not_read_again(fake_transport) -> None:
    # A config read is a long burst of notifications that a Bluetooth proxy can lose
    # (Home_Assistant_Integration#206); a caller that kept it hands it over instead.
    fake = fake_transport([_version(3, 0, 2), _ident_for(ESP32_CONFIG), SEC_UNCLAIMED])

    async with opendisplay.connect(transport=fake, config=ESP32_CONFIG) as dev:
        assert dev.config.cached is ESP32_CONFIG
        assert dev.legacy.config is ESP32_CONFIG
        assert (dev.legacy.width, dev.legacy.height) == (184, 360)
        assert dev.profile.configured is True

    assert READ_CONFIG not in _opcodes(fake.written)


async def test_a_kept_config_the_identity_contradicts_is_read_again(fake_transport) -> None:
    resized = dataclasses.replace(ESP32_CONFIG.displays[0], pixel_width=400, pixel_height=300)
    on_device = dataclasses.replace(ESP32_CONFIG, displays=[resized])
    fake = fake_transport([_version(3, 0, 2), _ident_for(on_device), SEC_UNCLAIMED, _config_reply(on_device)])

    async with opendisplay.connect(transport=fake, config=ESP32_CONFIG) as dev:
        assert dev.config.cached is not None
        assert (dev.config.cached.displays[0].pixel_width, dev.config.cached.displays[0].pixel_height) == (400, 300)

    assert _opcodes(fake.written)[-1] == READ_CONFIG


async def test_a_kept_config_is_used_on_a_2x_device_with_nothing_to_check_it_against(fake_transport) -> None:
    fake = fake_transport([_version(2, 27, 1)])

    async with opendisplay.connect(transport=fake, config=ESP32_CONFIG) as dev:
        assert dev.config.cached is ESP32_CONFIG

    assert _opcodes(fake.written) == [READ_FW_VERSION]


async def test_a_kept_config_is_used_on_the_first_entry_only(fake_transport) -> None:
    # update() enters the same Device again after the reboot, when the config may have changed.
    fake = fake_transport(
        [
            _version(3, 0, 2),
            _ident_for(ESP32_CONFIG),
            SEC_UNCLAIMED,
            _version(3, 0, 2),
            _ident_for(ESP32_CONFIG),
            SEC_UNCLAIMED,
            _config_reply(ESP32_CONFIG),
        ]
    )
    dev = opendisplay.connect(transport=fake, config=ESP32_CONFIG)

    async with dev:
        pass
    assert READ_CONFIG not in _opcodes(fake.written)
    async with dev:
        pass

    assert _opcodes(fake.written).count(READ_CONFIG) == 1
