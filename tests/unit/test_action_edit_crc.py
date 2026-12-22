"""An action edit never stores a damaged config again under a valid CRC."""

import zlib
from contextlib import asynccontextmanager
from types import SimpleNamespace

import pytest

from opendisplay import ConfigParseError, OpenDisplayDevice, SlideshowConfig, cli, cli_slideshow
from opendisplay.protocol.actions import action_table_from_config, edit_action_table_config, parse_action_table
from opendisplay.protocol.config_serializer import calculate_config_crc

TIMER = bytes.fromhex("0a 08 01 00 01 01 05 00 00 00")
HOST = bytes.fromhex("0a 05 34 12 01 01 03 07 00 00")
INFO = b"\x00\x4c"
READ = b"\x00\x40"
SYSTEM = b"\x00\x01" + bytes(range(22))
TIMER_TABLE = b"\x00\xb2" + len(TIMER).to_bytes(2, "little") + TIMER
HOST_TABLE = b"\x00\xb2" + len(HOST).to_bytes(2, "little") + HOST


def _config(packets: bytes, length: int | None = None) -> bytes:
    size = len(packets) + 5 if length is None else length
    data = size.to_bytes(2, "little") + b"\x01" + packets
    return data + calculate_config_crc(data).to_bytes(2, "little")


def _flip(raw: bytes, offset: int) -> bytes:
    damaged = bytearray(raw)
    damaged[offset] ^= 0x10
    return bytes(damaged)


def _device(fake_transport, raw: bytes):
    fake = fake_transport([INFO + bytes(8), READ + b"\x00\x00" + len(raw).to_bytes(2, "little") + raw])
    return fake, OpenDisplayDevice(transport=fake, auto_interrogate=False)


@pytest.mark.parametrize("offset", [2, 10, -1], ids=["version", "packet", "crc"])
def test_damaged_config_is_refused_before_the_edit_runs(offset: int) -> None:
    def edit(_):
        pytest.fail("the edit saw a damaged config")

    with pytest.raises(ConfigParseError, match="does not match its CRC"):
        edit_action_table_config(_flip(_config(SYSTEM), offset), edit)


@pytest.mark.parametrize(
    "call",
    [
        pytest.param(lambda dev: dev.set_slideshow(SlideshowConfig(timer_minutes=1)), id="set-slideshow"),
        pytest.param(lambda dev: dev.write_action_table(parse_action_table(TIMER)), id="write-table"),
        # Nothing would change, but "no slideshow" cannot be trusted either.
        pytest.param(lambda dev: dev.set_slideshow(None), id="nothing-to-change"),
    ],
)
async def test_nothing_is_written_over_a_damaged_config(fake_transport, call) -> None:
    fake, device = _device(fake_transport, _flip(_config(SYSTEM), 10))
    async with device as dev:
        with pytest.raises(ConfigParseError, match="does not match its CRC"):
            await call(dev)
    assert fake.written == [INFO, READ]


def test_damaged_config_can_still_be_read() -> None:
    raw = _flip(_config(SYSTEM + HOST_TABLE), 10)
    assert action_table_from_config(raw) == parse_action_table(HOST)


# Zero from serialize_config; too short once firmware 3.x has inserted a 0x27 packet.
@pytest.mark.parametrize("length", [0, 5], ids=["zero", "stale"])
def test_length_field_does_not_block_an_edit(length: int) -> None:
    updated = edit_action_table_config(_config(SYSTEM, length), lambda _: parse_action_table(TIMER))
    assert updated == _config(SYSTEM + TIMER_TABLE)


def test_config_with_the_crc_of_old_releases_stays_editable() -> None:
    data = b"\x00\x00\x01" + SYSTEM
    raw = data + (zlib.crc32(data) & 0xFFFF).to_bytes(2, "little")
    assert edit_action_table_config(raw, lambda _: None) == raw
    assert edit_action_table_config(raw, lambda _: parse_action_table(TIMER)) == _config(SYSTEM + TIMER_TABLE)
    with pytest.raises(ConfigParseError, match="does not match its CRC"):
        edit_action_table_config(_flip(raw, 10), lambda _: None)


def test_cli_reports_a_damaged_config(monkeypatch, capsys, fake_transport) -> None:
    fake, device = _device(fake_transport, _flip(_config(SYSTEM), 10))

    @asynccontextmanager
    async def open_device(_):
        async with device as dev:
            yield SimpleNamespace(legacy=dev, profile=SimpleNamespace(target=None))

    monkeypatch.setattr(cli_slideshow, "_open_device", open_device)
    args = cli._build_parser().parse_args(["slideshow", "set", "--device", "OD123456", "--timer", "1"])
    with pytest.raises(SystemExit):
        args.func(args)
    output = " ".join(capsys.readouterr().err.split())
    assert "does not match its CRC" in output
    assert "Slideshow configured." not in output
    assert fake.written == [INFO, READ]
