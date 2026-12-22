"""Named storage through the public device API and a stop-and-wait transport."""

from __future__ import annotations

import dataclasses
import struct
from unittest.mock import AsyncMock, MagicMock

import pytest
from test_device_slots import _KEY_D2H, _KEY_H2D, _sealed
from test_drive_write import ALPHA, _config_reply

from opendisplay import (
    DitherMode,
    OpenDisplayConnectionError,
    OpenDisplayDevice,
    OpenDisplayTimeoutError,
)
from opendisplay.device.channel import SecureChannel
from opendisplay.device.imaging import prepare_multipass
from opendisplay.models.panel_drive import PACKET_TYPE_DISPLAY_MODE
from opendisplay.protocol.commands import build_write_config_command
from opendisplay.protocol.config_serializer import serialize_config
from opendisplay.protocol.responses import parse_read_ident
from opendisplay.sec2.session import Sec2Session
from opendisplay.transport import BLEConnection, TcpTransport

_H = bytes.fromhex
_IDENT = _H("00 46 0A 03 00 01 30 0C 80 00 00")


def _detail(
    index: int,
    *,
    state: int = 0xFF,
    role: int = 0,
    mode: int = 0,
    passes: int = 0,
    scheme: int = 0,
    status: int = 1,
    digest: int = 0,
    temperature: int = 0,
    limits: tuple[int, int] = (127, 127),
    head: int | None = None,
) -> bytes:
    return struct.pack(
        "<BBBBBBBBIIbb",
        index,
        state,
        role | (temperature << 6),
        index if head is None else head,
        mode,
        passes,
        scheme,
        status,
        digest,
        0x9A02D9FC if mode else 0,
        *limits,
    )


@pytest.fixture
def named_config():
    display = dataclasses.replace(ALPHA.displays[0], pixel_width=8, pixel_height=2, rotation=0, transmission_modes=1)
    return dataclasses.replace(ALPHA, displays=[display])


def _device(fake, config) -> OpenDisplayDevice:
    return OpenDisplayDevice(transport=fake, config=config)


def _frames(config, image):
    mode = next(mode for mode in config.display_modes if mode.name == "colour16")
    return prepare_multipass(image, config, mode, dither_mode=DitherMode.NONE)[0]


async def test_clear_config_on_minor_9_skips_named_store_checks(fake_transport, named_config):
    fake = fake_transport([_H("00 45")])
    async with _device(fake, named_config) as dev:
        dev._ident = parse_read_ident(_H("00 46 09 03 00"))
        await dev.clear_config()
    assert fake.written == [_H("00 45")]


async def test_clear_config_warns_without_probing_media(fake_transport, named_config, caplog):
    fake = fake_transport([_config_reply(named_config), _H("00 45")])
    async with _device(fake, named_config) as dev:
        dev._ident = parse_read_ident(_IDENT)
        await dev.clear_config()
    assert fake.written == [_H("00 40"), _H("00 45")]
    assert "can make stored images unavailable" in caplog.text


@pytest.mark.parametrize("removed_mode", [0, 1], ids=["single-pass", "multi-pass"])
async def test_config_edit_warns_only_for_affected_multi_pass_modes(fake_transport, named_config, caplog, removed_mode):
    packets = [
        packet
        for packet in named_config.length_prefixed_packets
        if packet.packet_type != PACKET_TYPE_DISPLAY_MODE or packet.body[1] != removed_mode
    ]
    proposed = dataclasses.replace(named_config, length_prefixed_packets=packets)
    first, chunks = build_write_config_command(serialize_config(proposed))
    fake = fake_transport([_IDENT, _config_reply(named_config), _H("00 41"), *([_H("00 42")] * len(chunks))])
    async with _device(fake, named_config) as dev:
        await dev.read_ident()
        await dev.write_config(proposed)
    assert fake.written == [_H("00 46"), _H("00 40"), first, *chunks]
    warnings = [message for message in caplog.messages if "images" in message]
    assert warnings == (["Stored multi-pass images using mode colour16 may become unavailable"] if removed_mode else [])


async def test_identical_config_skips_named_inventory(fake_transport, named_config, caplog):
    first, chunks = build_write_config_command(serialize_config(named_config))
    fake = fake_transport([_IDENT, _config_reply(named_config), _H("00 41"), *([_H("00 42")] * len(chunks))])
    async with _device(fake, named_config) as dev:
        await dev.read_ident()
        await dev.write_config(named_config)
    assert fake.written == [_H("00 46"), _H("00 40"), first, *chunks]
    assert "images" not in caplog.text


@pytest.mark.parametrize("transport_kind", ["ble", "tcp"])
async def test_retiring_an_old_link_cannot_disconnect_its_replacement(monkeypatch, transport_kind):
    if transport_kind == "ble":
        transport = BLEConnection("AA:BB:CC:DD:EE:FF")
        underlying = "_client"
    else:
        transport = TcpTransport("127.0.0.1", 2446)
        underlying = "_writer"
    first, replacement = (MagicMock(is_connected=True, is_closing=lambda: False) for _ in range(2))
    disconnect = AsyncMock()
    monkeypatch.setattr(transport, "disconnect", disconnect)
    monkeypatch.setattr(transport, underlying, first)
    channel = SecureChannel(transport)
    original = channel.link_identity
    monkeypatch.setattr(transport, underlying, replacement)
    with pytest.raises(OpenDisplayConnectionError, match="connection changed"):
        channel.require_link(original)
    await channel.retire(original)
    disconnect.assert_not_awaited()
    assert transport.is_connected


@pytest.mark.parametrize("clear", [False, True], ids=["write", "clear"])
@pytest.mark.parametrize("failure", ["gap", "duplicates", "foreign"])
async def test_an_interrupted_config_read_does_not_answer_the_edit(
    fake_transport, named_config, caplog, clear, failure
):
    raw = serialize_config(named_config)
    parts = [raw[i : i + 100] for i in range(0, len(raw), 100)]
    first, second, *rest = [
        _H("00 40") + i.to_bytes(2, "little") + (b"" if i else len(raw).to_bytes(2, "little")) + part
        for i, part in enumerate(parts)
    ]
    assert len(rest) > 1  # chunks are still arriving when the gap is noticed
    frames = [first]
    if failure != "gap":
        frames.extend(
            [first if failure == "duplicates" else _H("00 43")] * (OpenDisplayDevice.MAX_STRAY_CONFIG_FRAMES + 1)
        )
        frames.append(second)
    frames.extend(rest)
    edited = dataclasses.replace(named_config, displays=[dataclasses.replace(named_config.displays[0], rotation=1)])
    command, more = build_write_config_command(serialize_config(edited))
    acks = [_H("00 45")] if clear else [_H("00 41"), *[_H("00 42")] * len(more)]
    fake = fake_transport([*frames, OpenDisplayTimeoutError, *acks])
    async with _device(fake, named_config) as dev:
        dev._ident = parse_read_ident(_IDENT)
        await (dev.clear_config() if clear else dev.write_config(edited))
    assert fake.written == [_H("00 40"), *([_H("00 45")] if clear else [command, *more])]
    assert "Could not compare playback settings" in caplog.text


@pytest.mark.parametrize("clear", [False, True], ids=["write", "clear"])
@pytest.mark.parametrize("copies", [9, 18], ids=["discard-limit", "limit-again-during-drain"])
async def test_discarded_session_frames_leave_no_config_chunks_for_the_edit(
    fake_transport, named_config, caplog, clear, copies
):
    _, more = build_write_config_command(serialize_config(named_config))
    acks = [_H("00 45")] if clear else [_H("00 41"), *[_H("00 42")] * len(more)]
    first, last, *sealed_acks = _sealed(_H("00 40 00 00 02 00 01"), _H("00 40 01 00 02"), *acks)
    fake = fake_transport([first, *[first] * copies, last, OpenDisplayTimeoutError, *sealed_acks])
    async with _device(fake, named_config) as dev:
        dev._ident = parse_read_ident(_IDENT)
        dev._channel.session = Sec2Session(_KEY_H2D, _KEY_D2H)
        await (dev.clear_config() if clear else dev.write_config(named_config))

    assert [frame[:2] for frame in fake.written] == [_H("00 40"), *acks]
    assert "frames were discarded while waiting for an answer" in caplog.text
