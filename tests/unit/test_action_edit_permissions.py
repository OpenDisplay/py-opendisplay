"""Action edits follow the config-write rules for third-party and read-only displays (§ 11.7)."""

from __future__ import annotations

import logging

import pytest
from test_actions import BOOT, INFO, READ, TIMER, _config, _read_reply, _table

import opendisplay
from opendisplay import ConfigParseError, ConfigReadOnlyError, NotPermittedError, OpenDisplayDevice, SlideshowConfig
from opendisplay.device.channel import FrameLimitError
from opendisplay.models.config import FW_FLAG_CONFIG_READ_ONLY, FW_FLAG_THIRD_PARTY
from opendisplay.protocol.actions import parse_action_table

_IDENT = b"\x00\x46"
_VERSION = b"\x00\x43"
_WRITE = b"\x00\x41"
_COUNTS = INFO + bytes(8)
_SLIDESHOW = SlideshowConfig(timer_minutes=1)
_OPENDISPLAY = _IDENT + b"\x09\x02\x00"
_THIRD = _IDENT + bytes.fromhex("09 80 00 00 a0 0f 00 00 00 00")
_NO_IDENT = b"\xff\x46"
_DRIVE = b"\x00\xb1\x01\x00\xff"


def _packets(flags: int) -> bytes:
    manufacturer = bytes(16) + bytes([flags]) + bytes(5)
    return b"\x00\x01" + bytes(22) + b"\x00\x02" + manufacturer + b"\x00\x04" + bytes(30)


def _version(major: int) -> bytes:
    return _VERSION + bytes([major, 7, 40]) + b"0" * 40 + b"\x02"


def _device(fake) -> OpenDisplayDevice:  # noqa: ANN001
    return OpenDisplayDevice(transport=fake, auto_interrogate=False)


@pytest.mark.parametrize(
    ("edit", "packets"),
    [
        ("set", _packets(FW_FLAG_CONFIG_READ_ONLY)),
        ("write", _packets(FW_FLAG_CONFIG_READ_ONLY)),
        ("write-empty", _packets(FW_FLAG_CONFIG_READ_ONLY)),
        ("off", _packets(FW_FLAG_CONFIG_READ_ONLY) + _table(TIMER)),
        ("set", _packets(FW_FLAG_CONFIG_READ_ONLY)[24:]),
        ("set", _packets(FW_FLAG_CONFIG_READ_ONLY)[:48]),
    ],
    ids=["set", "write", "write-empty", "off", "missing-system", "missing-display"],
)
async def test_read_only_config_takes_no_action_edit(fake_transport, edit, packets) -> None:
    stored = _config(packets)
    fake = fake_transport([_COUNTS, _read_reply(stored)])
    async with _device(fake) as dev:
        with pytest.raises(ConfigReadOnlyError):
            if edit.startswith("write"):
                await dev.write_action_table(parse_action_table(TIMER) if edit == "write" else ())
            else:
                await dev.set_slideshow(_SLIDESHOW if edit == "set" else None)
    assert fake.written == [INFO, READ]


@pytest.mark.parametrize("known", [True, False], ids=["ident-known", "ident-unknown"])
@pytest.mark.parametrize("entries", [parse_action_table(TIMER), ()], ids=["table", "empty-table"])
async def test_third_party_display_takes_no_action_table(fake_transport, known, entries) -> None:
    edit = [_COUNTS, _read_reply(_config(_packets(FW_FLAG_THIRD_PARTY)))]
    fake = fake_transport([_THIRD, *edit] if known else [*edit, _THIRD])
    async with _device(fake) as dev:
        if known:
            await dev.read_ident()
        with pytest.raises(NotPermittedError, match="plain config packets only"):
            await dev.write_action_table(entries)
    assert fake.written == ([_IDENT, INFO, READ] if known else [INFO, READ, _IDENT])


@pytest.mark.parametrize(
    "packets",
    [_packets(FW_FLAG_THIRD_PARTY), _packets(FW_FLAG_THIRD_PARTY)[:48]],
    ids=["complete", "missing-display"],
)
@pytest.mark.parametrize("repeat", [False, True], ids=["normal", "duplicate-config-reply"])
async def test_flagged_config_requires_ident_before_edit(fake_transport, packets, repeat) -> None:
    reply = _read_reply(_config(packets))
    fake = fake_transport([_version(3), _COUNTS, reply, *([reply] if repeat else []), _THIRD])
    async with _device(fake) as dev:
        await dev.read_firmware_version()
        with pytest.raises(NotPermittedError):
            await dev.set_slideshow(_SLIDESHOW)
    assert fake.written == [_VERSION, INFO, READ, _IDENT]


@pytest.mark.parametrize(
    ("replies", "error"),
    [
        ([_IDENT], opendisplay.InvalidResponseError),
        ([opendisplay.OpenDisplayTimeoutError], opendisplay.IdentNotSupportedError),
        ([READ] * (OpenDisplayDevice.MAX_STRAY_CONFIG_FRAMES + 1), FrameLimitError),
    ],
)
async def test_inconclusive_ident_blocks_write_and_is_retried(fake_transport, replies, error) -> None:
    edit = [_COUNTS, _read_reply(_config(_packets(FW_FLAG_THIRD_PARTY)))]
    fake = fake_transport([*edit, *replies, *edit, _THIRD])
    async with _device(fake) as dev:
        with pytest.raises(error) as exc:
            await dev.set_slideshow(_SLIDESHOW)
        if error is opendisplay.IdentNotSupportedError:
            assert exc.value.timed_out and "nothing was written" in str(exc.value)
        with pytest.raises(NotPermittedError):
            await dev.set_slideshow(_SLIDESHOW)
    assert fake.written == [INFO, READ, _IDENT] * 2


async def test_incomplete_third_party_config_takes_no_action_table(fake_transport) -> None:
    fake = fake_transport([_THIRD, _COUNTS, _read_reply(_config(b"\x00\x04" + bytes(30)))])
    async with _device(fake) as dev:
        await dev.read_ident()
        with pytest.raises(NotPermittedError):
            await dev.set_slideshow(_SLIDESHOW)
    assert fake.written == [_IDENT, INFO, READ]


async def test_read_only_wins_on_a_third_party_display(fake_transport) -> None:
    stored = _config(_packets(FW_FLAG_THIRD_PARTY | FW_FLAG_CONFIG_READ_ONLY))
    fake = fake_transport([_version(3), _THIRD, _read_reply(stored), _COUNTS, _read_reply(stored)])
    async with opendisplay.connect(transport=fake) as dev:
        fake.written.clear()
        with pytest.raises(ConfigReadOnlyError):
            await dev.legacy.set_slideshow(_SLIDESHOW)
    assert fake.written == [INFO, READ]


async def test_third_party_display_may_drop_its_table_when_only_plain_packets_remain(fake_transport, caplog) -> None:
    plain = _packets(FW_FLAG_THIRD_PARTY)
    fake = fake_transport([_COUNTS, _read_reply(_config(plain + _table(TIMER))), _THIRD, _WRITE, _COUNTS])
    with caplog.at_level(logging.WARNING):
        async with _device(fake) as dev:
            await dev.set_slideshow(None)
    assert fake.written == [INFO, READ, _IDENT, _WRITE + _config(plain), INFO]
    assert "third-party firmware" in caplog.text


@pytest.mark.parametrize("rest", [_table(BOOT + TIMER), _table(TIMER) + _DRIVE], ids=["other-action", "drive-packet"])
async def test_third_party_slideshow_off_is_refused_when_extended_packets_remain(fake_transport, rest) -> None:
    fake = fake_transport([_COUNTS, _read_reply(_config(_packets(FW_FLAG_THIRD_PARTY) + rest)), _THIRD])
    async with _device(fake) as dev:
        with pytest.raises(NotPermittedError):
            await dev.set_slideshow(None)
    assert fake.written == [INFO, READ, _IDENT]


@pytest.mark.parametrize("flags", [FW_FLAG_CONFIG_READ_ONLY, FW_FLAG_THIRD_PARTY])
async def test_edit_that_changes_nothing_is_not_refused(fake_transport, flags) -> None:
    fake = fake_transport([_COUNTS, _read_reply(_config(_packets(flags) + _table(TIMER)))])
    async with _device(fake) as dev:
        await dev.set_slideshow(_SLIDESHOW)
    assert fake.written == [INFO, READ]


@pytest.mark.parametrize("flags", [0, FW_FLAG_CONFIG_READ_ONLY, FW_FLAG_THIRD_PARTY])
async def test_empty_table_before_store_bindings_is_unchanged(fake_transport, flags) -> None:
    # Replacing the empty table inserts it after the bindings until the final sort.
    stored = _config(_packets(flags) + _table(b"") + b"\x00\xb6\x00\x00")
    fake = fake_transport([_COUNTS, _read_reply(stored)])
    async with _device(fake) as dev:
        await dev.write_action_table(())
    assert fake.written == [INFO, READ]


async def test_opendisplay_firmware_is_edited_without_extra_round_trips(fake_transport) -> None:
    packets = _packets(0)
    fake = fake_transport([_COUNTS, _read_reply(_config(packets)), _WRITE, _COUNTS])
    async with _device(fake) as dev:
        await dev.set_slideshow(_SLIDESHOW)
    assert fake.written == [INFO, READ, _WRITE + _config(packets + _table(TIMER)), INFO]


@pytest.mark.parametrize("ident", [_OPENDISPLAY, _NO_IDENT], ids=["opendisplay", "no-ident"])
async def test_copied_third_party_flag_does_not_refuse_the_edit(fake_transport, ident) -> None:
    """fw_target decides, and it is asked once per device object."""
    raw = _config(_packets(FW_FLAG_THIRD_PARTY))
    edit = [_WRITE, _COUNTS]
    fake = fake_transport([_COUNTS, _read_reply(raw), ident, *edit, _COUNTS, _read_reply(raw), *edit])
    async with _device(fake) as dev:
        await dev.set_slideshow(_SLIDESHOW)
        await dev.set_slideshow(_SLIDESHOW)
    # OpenDisplay firmware refuses a config with the flag; every other byte stays (od_cfg_policy_admit).
    write = _WRITE + _config(_packets(0) + _table(TIMER))
    assert fake.written == [INFO, READ, _IDENT, write, INFO, INFO, READ, write, INFO]
    assert dev.config is not None
    assert dev.config.manufacturer.firmware_flags == 0  # the config as written, not as read


async def test_clearing_the_copied_flag_keeps_every_other_byte(fake_transport) -> None:
    def packets(flags: int) -> bytes:
        manufacturer = bytes(range(0x40, 0x50)) + bytes([flags]) + b"\x91\x92\x93\x94\x95"
        return b"\x07\x02" + manufacturer + _DRIVE + b"\x08\x02" + manufacturer

    # Unknown flag bits stay, duplicates are all cleared, and the drive packet keeps its place.
    raw = _config(packets(0xF0 | FW_FLAG_THIRD_PARTY))
    fake = fake_transport([_OPENDISPLAY, _COUNTS, _read_reply(raw), _WRITE, _COUNTS])
    async with _device(fake) as dev:
        await dev.read_ident()
        await dev.set_slideshow(_SLIDESHOW)
    assert fake.written[3] == _WRITE + _config(packets(0xF0) + _table(TIMER))


async def test_short_manufacturer_packet_is_not_edited(fake_transport) -> None:
    fake = fake_transport([_COUNTS, _read_reply(_config(b"\x00\x02" + bytes(16)))])
    async with _device(fake) as dev:
        with pytest.raises(ConfigParseError, match="0x02 truncated"):
            await dev.set_slideshow(_SLIDESHOW)
    assert fake.written == [INFO, READ]


async def test_firmware_2x_ignores_and_keeps_the_flags(fake_transport) -> None:
    packets = _packets(FW_FLAG_CONFIG_READ_ONLY | FW_FLAG_THIRD_PARTY)
    raw = _config(packets)
    fake = fake_transport([_version(2), _COUNTS, _read_reply(raw), _WRITE, _COUNTS])
    async with _device(fake) as dev:
        await dev.read_firmware_version()
        await dev.set_slideshow(_SLIDESHOW)
    assert fake.written == [_VERSION, INFO, READ, _WRITE + _config(packets + _table(TIMER)), INFO]
