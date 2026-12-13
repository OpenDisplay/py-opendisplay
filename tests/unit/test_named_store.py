"""Named storage through the public device API and a stop-and-wait transport."""

from __future__ import annotations

import asyncio
import dataclasses
import struct
import time
import zlib
from unittest.mock import AsyncMock, MagicMock

import pytest
from PIL import Image
from test_device_slots import _KEY_D2H, _KEY_H2D, _LEGACY_SESSION_ID, _legacy_sealed, _sealed
from test_drive_write import ALPHA, _config_reply

from opendisplay import (
    AuthenticationRequiredError,
    ConfigParseError,
    DitherMode,
    FlashNamedPreloadError,
    FlashNamedPreloadReason,
    FlashSlotAvailability,
    FlashStoreStatus,
    ImageEncodingError,
    InvalidResponseError,
    NamedStoreCommitError,
    NamedStoreStartError,
    NamedStoreUnavailableError,
    NamedStoreUnconfirmedError,
    NamedStoreVerificationError,
    OpenDisplayConnectionError,
    OpenDisplayDevice,
    OpenDisplayTimeoutError,
    ProtocolError,
)
from opendisplay.device import named_store, slots
from opendisplay.device.channel import LegacySession, SecureChannel
from opendisplay.device.imaging import prepare_multipass
from opendisplay.encoding.compression import zlib_window_bits
from opendisplay.models.config import SecurityConfig
from opendisplay.protocol.commands import build_write_config_command
from opendisplay.protocol.config_serializer import serialize_config
from opendisplay.protocol.responses import parse_read_ident
from opendisplay.sec2.session import Sec2Session
from opendisplay.transport import BLEConnection, TcpTransport

_H = bytes.fromhex
_IDENT = _H("00 46 0D 03 00 01 30 0C 80 00 00")
_ARM = _H("00 4A 00 01")
_ARM_ACK = _H("00 4A 00 01 03")
_START_ACK = _H("00 85 01 03 7F")


def _info(count: int = 5, *, backend: int | None = None, mounted: bool = True) -> bytes:
    return (
        b"\x00\x47"
        + struct.pack("<BBII", mounted, count, 4096, 4096 * (count + 1))
        + (b"" if backend is None else bytes([backend]))
    )


def _page(start: int, states: list[int]) -> bytes:
    return (
        b"\x00\x48"
        + bytes([len(states)])
        + b"".join(struct.pack("<BBI", start + offset, state, 0) for offset, state in enumerate(states))
    )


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
    return b"\x00\x4e" + struct.pack(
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


@pytest.fixture
def named_image():
    return Image.new("RGB", (8, 2), (220, 85, 35))


def _device(fake, config) -> OpenDisplayDevice:
    return OpenDisplayDevice(transport=fake, config=config)


def _raw_discovery(config):
    return [
        _IDENT,
        _info(),
        _detail(0),
        _config_reply(config),
        _info(),
        _page(0, [0xFF] * 5),
        _detail(0),
        _detail(1),
        _detail(2),
    ]


def _frames(config, image):
    mode = next(mode for mode in config.display_modes if mode.name == "colour16")
    return prepare_multipass(image, config, mode, dither_mode=DitherMode.NONE)[0]


@pytest.mark.parametrize("streaming", [False, True])
async def test_named_store_verifies_the_fresh_render_and_preserves_playback_status(
    fake_transport, named_config, named_image, streaming
) -> None:
    expected = dataclasses.replace(
        named_config,
        displays=[dataclasses.replace(named_config.displays[0], transmission_modes=1 if streaming else 8)],
    )
    frames = _frames(expected, named_image)
    digest = zlib.crc32(frames)
    detail = _detail(0, state=0xFC, role=1, mode=1, passes=3, scheme=10, status=3, digest=digest, limits=(27, 29))
    fake = fake_transport(
        [
            *_raw_discovery(expected),
            _ARM_ACK,
            _config_reply(expected),
            _START_ACK,
            b"\x00\x71",
            b"\x00\x72",
            b"\x00\x73",
            detail,
        ]
    )
    async with _device(fake, ALPHA) as dev:
        result = await dev.store_drive_image(None, named_image, mode="colour16", dither_mode=DitherMode.NONE)
    config_reads = [i for i, wire in enumerate(fake.written) if wire == b"\x00\x40"]
    assert len(config_reads) == 2 and fake.written[config_reads[-1] - 1] == _ARM
    start, data, end, verify = fake.written[-4:]
    assert start[:7] == bytes([0, 0x85, 1, 0, 0x21 if streaming else 0x20, 0, 3])
    assert start[-4:] == digest.to_bytes(4, "little")
    if streaming:
        assert start[7:11] == len(frames).to_bytes(4, "little")
        assert zlib_window_bits(data[2:]) <= 9
        assert zlib.decompress(data[2:]) == frames
    else:
        assert len(start) == 11 and data[2:] == frames
    assert end == b"\x00\x72\x00" and verify == b"\x00\x4e\x00"
    assert fake.timeouts[-5:-1] == [20.4, 90, 90, 130]
    assert result.detail.availability == FlashSlotAvailability.OUTSIDE_WINDOW
    assert result.detail.digest == digest


@pytest.mark.parametrize(
    ("responses", "writes", "status"),
    [
        ([_H("00 46 0C 03 00")], [_H("00 46")], None),
        ([_IDENT, _info(backend=2)], [_H("00 46"), _H("00 47")], None),
        (
            [_IDENT, _info(), b"\xff\x4e", _H("00 4E FF 07 00")],
            [_H("00 46"), _H("00 47"), _H("00 4E 00"), _H("00 4E FF")],
            FlashStoreStatus.NAMED_UNSUPPORTED,
        ),
        (
            [_IDENT, _info(), _detail(0, status=8), _H("00 4E FF 01 00")],
            [_H("00 46"), _H("00 47"), _H("00 4E 00"), _H("00 4E FF")],
            FlashStoreStatus.LEGACY_READ_ONLY,
        ),
    ],
)
async def test_named_store_discovery_requires_indexed_support(
    fake_transport, named_config, named_image, responses, writes, status
) -> None:
    fake = fake_transport(responses)
    async with _device(fake, named_config) as dev:
        with pytest.raises(NamedStoreUnavailableError) as refusal:
            await dev.store_drive_image(0, named_image, mode="colour16")
    assert fake.written == writes
    assert (refusal.value.diagnostic.status if refusal.value.diagnostic else None) == status


async def test_map_diagnostic_reports_saved_and_installed_values(fake_transport, named_config, named_image) -> None:
    fake = fake_transport([_IDENT, _info(0, mounted=False), _H("00 4E FF 02 E4"), _config_reply(named_config)])
    async with _device(fake, named_config) as dev:
        with pytest.raises(NamedStoreUnavailableError, match=r"0xE4 \(0, 1, 2, 3\); installed map \("):
            await dev.store_drive_image(0, named_image, mode="colour16")
    assert fake.written == [_H("00 46"), _H("00 47"), _H("00 4E FF"), _H("00 40")]


@pytest.mark.parametrize("ack", [_H("00 4A 00"), _H("00 4A 01 01 03"), OpenDisplayTimeoutError])
async def test_ambiguous_preload_confirms_disarm_without_start_then_retires(
    fake_transport, named_config, named_image, ack
) -> None:
    fake = fake_transport([*_raw_discovery(named_config), ack, b"\x00\x4a"])
    async with _device(fake, named_config) as dev:
        with pytest.raises((InvalidResponseError, OpenDisplayTimeoutError)):
            await dev.store_drive_image(0, named_image, mode="colour16")
        assert not fake.is_connected
    assert fake.written[-2:] == [_ARM, b"\x00\x4a\xff"]


async def test_detailed_identification_refusal_permits_only_explicit_retry(
    fake_transport, named_config, named_image
) -> None:
    fake = fake_transport([*_raw_discovery(named_config), _H("FF 4A 00 01 01"), b"\x00\x4a"])
    async with _device(fake, named_config) as dev:
        with pytest.raises(FlashNamedPreloadError, match="same connection after five seconds") as refusal:
            await dev.store_drive_image(0, named_image, mode="colour16")
        assert refusal.value.reason == FlashNamedPreloadReason.IDENTIFICATION_PENDING
        assert fake.is_connected
    assert fake.written[-2:] == [_ARM, b"\x00\x4a\xff"]


async def test_changed_raw_config_after_preload_disarms_even_when_mode_is_unchanged(
    fake_transport, named_config, named_image
) -> None:
    changed = dataclasses.replace(named_config, displays=[dataclasses.replace(named_config.displays[0], rotation=1)])
    fake = fake_transport([*_raw_discovery(named_config), _ARM_ACK, _config_reply(changed), b"\x00\x4a"])
    async with _device(fake, named_config) as dev:
        with pytest.raises(ProtocolError, match="config changed after PRELOAD"):
            await dev.store_drive_image(0, named_image, mode="colour16")
        assert fake.is_connected
    assert fake.written[-3:] == [_ARM, b"\x00\x40", b"\x00\x4a\xff"]


@pytest.mark.parametrize("ack", [_START_ACK + b"\x00", OpenDisplayTimeoutError])
async def test_ambiguous_start_disarms_and_retires_without_data(fake_transport, named_config, named_image, ack) -> None:
    fake = fake_transport([*_raw_discovery(named_config), _ARM_ACK, _config_reply(named_config), ack, b"\x00\x4a"])
    async with _device(fake, named_config) as dev:
        with pytest.raises((InvalidResponseError, OpenDisplayTimeoutError)):
            await dev.store_drive_image(0, named_image, mode="colour16")
        assert not fake.is_connected
    assert sum(frame[:2] == b"\x00\x85" for frame in fake.written) == 1
    assert fake.written[-1] == b"\x00\x4a\xff"
    assert not any(frame.startswith(b"\x00\x71") for frame in fake.written)


@pytest.mark.parametrize("ack", [_H("00 72"), _H("00 71 00"), _H("00 73")])
async def test_named_data_rejects_legacy_or_malformed_ack(fake_transport, named_config, named_image, ack) -> None:
    fake = fake_transport([*_raw_discovery(named_config), _ARM_ACK, _config_reply(named_config), _START_ACK, ack])
    async with _device(fake, named_config) as dev:
        with pytest.raises(InvalidResponseError):
            await dev.store_drive_image(0, named_image, mode="colour16")
        assert not fake.is_connected
    assert fake.written[-1][:2] == b"\x00\x71"


async def test_commit_mismatch_does_not_report_verified_preview(fake_transport, named_config, named_image) -> None:
    detail = _detail(0, state=0xFC, role=1, mode=1, passes=3, scheme=10, status=0, digest=1)
    fake = fake_transport(
        [
            *_raw_discovery(named_config),
            _ARM_ACK,
            _config_reply(named_config),
            _START_ACK,
            b"\x00\x71",
            b"\x00\x72",
            b"\x00\x73",
            detail,
        ]
    )
    async with _device(fake, named_config) as dev:
        with pytest.raises(NamedStoreVerificationError, match="confirmed commit.*metadata differs") as error:
            await dev.store_drive_image(0, named_image, mode="colour16")
        assert error.value.detail.digest == 1
    assert fake.written[-1] == b"\x00\x4e\x00"


async def test_lost_completion_carries_the_intended_identity_for_rediscovery(fake_transport, named_config, named_image):
    fake = fake_transport(
        [
            *_raw_discovery(named_config),
            _ARM_ACK,
            _config_reply(named_config),
            _START_ACK,
            b"\x00\x71",
            b"\x00\x72",
            OpenDisplayTimeoutError,
        ]
    )
    dev = _device(fake, named_config)
    async with dev:
        with pytest.raises(
            NamedStoreUnconfirmedError, match="Multi-pass image storage is unconfirmed at slot 0"
        ) as failed:
            await dev.store_drive_image(0, named_image, mode="colour16", dither_mode=DitherMode.NONE)
        assert not fake.is_connected
    expected = failed.value.expected
    assert expected.digest == zlib.crc32(_frames(named_config, named_image))
    from opendisplay.protocol.slots import parse_flash_slot_detail

    record = _detail(0, state=0xFC, role=1, mode=1, passes=3, scheme=10, status=0, digest=expected.digest)
    assert expected.matches(parse_flash_slot_detail(record, 0))
    assert fake.written[-1] == b"\x00\x72\x00"


@pytest.mark.parametrize("refusal", [_H("FF 72"), _H("00 74")])
async def test_late_commit_refusal_is_typed(fake_transport, named_config, named_image, refusal) -> None:
    fake = fake_transport(
        [
            *_raw_discovery(named_config),
            _ARM_ACK,
            _config_reply(named_config),
            _START_ACK,
            b"\x00\x71",
            b"\x00\x72",
            refusal,
        ]
    )
    async with _device(fake, named_config) as dev:
        with pytest.raises(NamedStoreCommitError, match="multi-pass image storage failure") as failed:
            await dev.store_drive_image(0, named_image, mode="colour16")
        assert not fake.is_connected
    assert "Inspect fresh indexed detail" in failed.value.__notes__[0]


async def test_definite_end_refusal_does_not_report_unconfirmed_commit(fake_transport, named_config, named_image):
    fake = fake_transport(
        [
            *_raw_discovery(named_config),
            _ARM_ACK,
            _config_reply(named_config),
            _START_ACK,
            b"\x00\x71",
            b"\xff\x72",
        ]
    )
    async with _device(fake, named_config) as dev:
        with pytest.raises(ProtocolError, match="refused command 0x72") as failed:
            await dev.store_drive_image(0, named_image, mode="colour16")
        assert type(failed.value) is ProtocolError
        assert not fake.is_connected


async def test_named_data_respects_small_transport_frame_budget(fake_transport, named_config) -> None:
    config = dataclasses.replace(
        named_config, displays=[dataclasses.replace(named_config.displays[0], pixel_height=24)]
    )
    image = Image.new("RGB", (8, 24), (220, 85, 35))
    frames = _frames(config, image)
    digest = zlib.crc32(frames)
    fake = fake_transport(
        [
            *_raw_discovery(config),
            _ARM_ACK,
            _config_reply(config),
            _START_ACK,
            *([b"\x00\x71"] * 4),
            b"\x00\x72",
            b"\x00\x73",
            _detail(0, state=0xFC, role=1, mode=1, passes=3, scheme=10, status=0, digest=digest),
        ],
        max_frame=40,
    )
    async with _device(fake, config) as dev:
        await dev.store_drive_image(0, image, mode="colour16", compress=False, dither_mode=DitherMode.NONE)
    chunks = [wire for wire in fake.written if wire.startswith(b"\x00\x71")]
    assert [len(chunk) for chunk in chunks] == [40, 40, 40, 32]
    assert b"".join(chunk[2:] for chunk in chunks) == frames


async def test_raw_blocker_reports_only_ungrouped_bad(fake_transport, named_config, named_image) -> None:
    discovery = _raw_discovery(named_config)
    discovery[-4:] = [
        _page(0, [0xFF, 0x00, 0xFE, 0xFF, 0xFF]),
        _detail(0),
        _detail(1, state=0),
        _detail(2, state=0xFE),
    ]
    fake = fake_transport(discovery)
    async with _device(fake, named_config) as dev:
        with pytest.raises(ProtocolError, match=r"Ungrouped BAD raw slots block reuse: 1\."):
            await dev.store_drive_image(0, named_image, mode="colour16")
    assert fake.written[-3:] == [_H("00 4E 00"), _H("00 4E 01"), _H("00 4E 02")]


async def test_automatic_raw_run_spans_list_pages(fake_transport, named_config, named_image) -> None:
    fake = fake_transport(
        [
            _IDENT,
            _info(35),
            _detail(0, state=0),
            _config_reply(named_config),
            _info(35),
            _page(0, [0] * 31 + [0xFF]),
            _page(32, [0xFE, 0xFF, 0xFF]),
            _detail(31),
            _detail(32, state=0xFE),
            _detail(33),
            _H("FF 4A 1F 01 05"),
            b"\x00\x4a",
        ]
    )
    async with _device(fake, named_config) as dev:
        with pytest.raises(FlashNamedPreloadError, match="busy"):
            await dev.store_drive_image(None, named_image, mode="colour16")
    assert fake.written[-5:] == [
        _H("00 4E 1F"),
        _H("00 4E 20"),
        _H("00 4E 21"),
        _H("00 4A 1F 01"),
        _H("00 4A FF"),
    ]


async def test_sd_restart_requires_matching_reservation_and_exact_restart_ack(
    fake_transport, named_config, named_image
) -> None:
    reserved = _detail(0, state=0, mode=1, passes=3, scheme=10, status=7)
    info = _info(backend=1)
    fake = fake_transport(
        [
            _IDENT,
            info,
            reserved,
            _config_reply(named_config),
            info,
            _page(0, [0, 0xFF, 0xFF, 0xFF, 0xFF]),
            reserved,
            _ARM_ACK,
            b"\x00\x4a",
        ]
    )
    async with _device(fake, named_config) as dev:
        with pytest.raises(InvalidResponseError):
            await dev.store_drive_image(0, named_image, mode="colour16", restart_sd=True)
    assert fake.written[-2:] == [_ARM + b"\x01", _H("00 4A FF")]


async def test_connection_replacement_during_render_discards_payload(
    fake_transport, named_config, named_image, monkeypatch
) -> None:
    fake = fake_transport(_raw_discovery(named_config))
    fake.link_identity = object()

    def render(*args, **kwargs):
        fake.link_identity = object()
        return prepare_multipass(*args, **kwargs)

    monkeypatch.setattr(slots, "prepare_multipass", render)
    async with _device(fake, named_config) as dev:
        with pytest.raises(OpenDisplayConnectionError, match="connection changed during multi-pass image storage"):
            await dev.store_drive_image(0, named_image, mode="colour16")
        assert fake.is_connected
    assert fake.written[-1] == b"\x00\x40"


async def test_session_without_enough_time_refuses_before_arm(fake_transport, named_config, named_image) -> None:
    scripted = _raw_discovery(named_config)
    fake = fake_transport([scripted[0], *_sealed(*scripted[1:])])
    async with _device(fake, named_config) as dev:
        dev._channel.session = Sec2Session(_KEY_H2D, _KEY_D2H, timeout_s=60, established_at=time.monotonic())
        with pytest.raises(AuthenticationRequiredError, match="insufficient time"):
            await dev.store_drive_image(0, named_image, mode="colour16")
    assert len(fake.written) == len(scripted)


async def test_malformed_compressor_output_is_refused_before_arm(
    fake_transport, named_config, named_image, monkeypatch
) -> None:
    monkeypatch.setattr(named_store, "compress_image_data", lambda data, **_: zlib.compress(data))
    fake = fake_transport(_raw_discovery(named_config))
    async with _device(fake, named_config) as dev:
        with pytest.raises(ImageEncodingError, match="oversized zlib window"):
            await dev.store_drive_image(0, named_image, mode="colour16")
    assert fake.written[-1] == b"\x00\x40"


@pytest.mark.parametrize("busy", [False, True])
async def test_raw_replacement_checks_every_group_member(fake_transport, named_config, named_image, busy) -> None:
    head = _detail(0, state=0xFC, role=1, mode=1, passes=3, scheme=10, status=0)
    members = [_detail(i, state=0xF8, role=2, head=0, mode=1, passes=3, scheme=10, status=0) for i in (1, 2)]
    frames = _frames(named_config, named_image)
    success = _detail(0, state=0xFC, role=1, mode=1, passes=3, scheme=10, status=0, digest=zlib.crc32(frames))
    exchange = (
        [_H("FF 85 08 01"), _H("00 4A")]
        if busy
        else [
            _START_ACK,
            b"\x00\x71",
            b"\x00\x72",
            b"\x00\x73",
            success,
        ]
    )
    fake = fake_transport(
        [
            _IDENT,
            _info(),
            head,
            _config_reply(named_config),
            _info(),
            _page(0, [0xFC, 0xF8, 0xF8, 0xFF, 0xFF]),
            head,
            *members,
            _ARM_ACK,
            _config_reply(named_config),
            *exchange,
        ]
    )
    async with _device(fake, named_config) as dev:
        if busy:
            with pytest.raises(NamedStoreStartError, match="busy"):
                await dev.store_drive_image(0, named_image, mode="colour16", dither_mode=DitherMode.NONE)
            assert fake.is_connected
            assert fake.written[-1] == _H("00 4A FF")
        else:
            result = await dev.store_drive_image(0, named_image, mode="colour16", dither_mode=DitherMode.NONE)
            assert result.detail.digest == zlib.crc32(frames)
    arm = fake.written.index(_ARM)
    assert fake.written[arm - 3 : arm] == [_H("00 4E 00"), _H("00 4E 01"), _H("00 4E 02")]


@pytest.mark.parametrize("restart", [False, True])
async def test_fresh_sd_store_and_explicit_restart_verify_commit(fake_transport, named_config, named_image, restart):
    info = _info(backend=1)
    destination = _detail(0, state=0, mode=1, passes=3, scheme=10, status=7) if restart else _detail(0)
    digest = zlib.crc32(_frames(named_config, named_image))
    stored = _detail(0, state=0xFC, role=1, mode=1, passes=3, scheme=10, status=0, digest=digest)
    fake = fake_transport(
        [
            _IDENT,
            info,
            destination,
            _config_reply(named_config),
            info,
            _page(0, [0x00 if restart else 0xFF, 0xFF, 0xFF, 0xFF, 0xFF]),
            destination,
            _ARM_ACK + (b"\x01" if restart else b""),
            _config_reply(named_config),
            _START_ACK,
            b"\x00\x71",
            b"\x00\x72",
            b"\x00\x73",
            stored,
        ]
    )
    async with _device(fake, named_config) as dev:
        result = await dev.store_drive_image(
            0 if restart else None, named_image, mode="colour16", restart_sd=restart, dither_mode=DitherMode.NONE
        )
    assert result.detail.digest == digest
    assert fake.written[-6] == _ARM + (b"\x01" if restart else b"")


@pytest.mark.parametrize("fault", ["crc", "tail"])
async def test_named_store_rejects_incomplete_config_evidence(fake_transport, named_config, named_image, fault):
    if fault == "crc":
        reply = _config_reply(named_config)
        reply = reply[:-1] + bytes([reply[-1] ^ 1])
    else:
        reply = _config_reply(dataclasses.replace(named_config, unparsed_tail=b"\x00\x7c"))
    fake = fake_transport([_IDENT, _info(), _detail(0), reply])
    async with _device(fake, named_config) as dev:
        with pytest.raises(ConfigParseError, match="complete stored config"):
            await dev.store_drive_image(0, named_image, mode="colour16")
    assert fake.written[-1] == _H("00 40")


async def test_named_store_requires_unchanged_geometry_at_placement(fake_transport, named_config, named_image):
    fake = fake_transport(
        [
            _IDENT,
            _info(),
            _detail(0),
            _config_reply(named_config),
            _info(4),
            _H("00 4E FF 00 00"),
        ]
    )
    async with _device(fake, named_config) as dev:
        with pytest.raises(NamedStoreUnavailableError, match="geometry or backend changed"):
            await dev.store_drive_image(0, named_image, mode="colour16")
    assert fake.written[-2:] == [_H("00 47"), _H("00 4E FF")]


async def test_budget_recheck_after_arm_disarms_with_the_original_session(fake_transport, named_config, named_image):
    scripted = _raw_discovery(named_config) + [_ARM_ACK, _config_reply(named_config), b"\x00\x4a"]
    fake = fake_transport([scripted[0], *_sealed(*scripted[1:])])
    session = Sec2Session(_KEY_H2D, _KEY_D2H, timeout_s=500, established_at=time.monotonic())
    read_response = fake.read_response

    async def advance_during_second_config_read(timeout):
        response = await read_response(timeout)
        if sum(frame.startswith(b"\x00\x40") for frame in fake.written) == 2:
            session.established_at = min(session.established_at, time.monotonic() - 150)
        return response

    fake.read_response = advance_during_second_config_read
    async with _device(fake, named_config) as dev:
        dev._channel.session = session
        with pytest.raises(AuthenticationRequiredError, match="insufficient time"):
            await dev.store_drive_image(0, named_image, mode="colour16")
        assert fake.is_connected
    assert fake.written[-1][:2] == _H("00 4A")
    assert not any(frame.startswith(_H("00 85")) for frame in fake.written)


async def test_legacy_session_uses_lifetime_from_fresh_config(fake_transport, named_config, named_image):
    security = SecurityConfig(1, bytes(range(16)), 60, 0, 0xFF)
    config = dataclasses.replace(named_config, security_config=security)
    scripted = _raw_discovery(config)
    raw_config_reply = scripted[3]
    scripted[3:4] = [
        raw_config_reply[:156],
        *(
            b"\x00\x40" + index.to_bytes(2, "little") + raw_config_reply[offset : offset + 150]
            for index, offset in enumerate(range(156, len(raw_config_reply), 150), 1)
        ),
    ]
    fake = fake_transport([scripted[0], *_legacy_sealed(*scripted[1:])])
    async with _device(fake, named_config) as dev:
        dev._channel.session = LegacySession(_KEY_H2D, _LEGACY_SESSION_ID, established_at=time.monotonic())
        with pytest.raises(AuthenticationRequiredError, match="insufficient time"):
            await dev.store_drive_image(0, named_image, mode="colour16")
        assert dev._channel.direct_chunk_size(max_frame=65) == 34
    assert sum(frame.startswith(_H("00 40")) for frame in fake.written) == 1
    assert not any(frame.startswith(_H("00 4A")) for frame in fake.written)


async def test_reusing_facade_after_retire_attaches_a_fresh_channel(fake_transport, named_config, named_image):
    fake = fake_transport([*_raw_discovery(named_config), _H("00 4A 00"), b"\x00\x4a", _info()])
    dev = _device(fake, named_config)
    async with dev:
        old_channel = dev._channel
        with pytest.raises(InvalidResponseError):
            await dev.store_drive_image(0, named_image, mode="colour16")
        with pytest.raises(OpenDisplayConnectionError, match="retired"):
            await old_channel.write(_H("00 47"))
    async with dev:
        assert dev._channel is not old_channel
        assert (await dev.flash_info()).mounted


async def test_named_destination_rejects_disagreement_between_list_and_detail(
    fake_transport, named_config, named_image
) -> None:
    fake = fake_transport([*_raw_discovery(named_config)[:-1], _detail(2, state=0xFE)])
    async with _device(fake, named_config) as dev:
        with pytest.raises(ProtocolError, match="LIST and indexed detail disagree"):
            await dev.store_drive_image(0, named_image, mode="colour16")
    assert fake.written[-1] == _H("00 4E 02")


async def test_near_expiry_session_renews_before_pinning_and_discovery(
    fake_transport, named_config, named_image
) -> None:
    fake = fake_transport([_IDENT, *_sealed(_info(), _detail(0), _config_reply(named_config), _info())])
    async with _device(fake, named_config) as dev:
        old = Sec2Session(_KEY_H2D, _KEY_D2H, timeout_s=10, established_at=time.monotonic() - 9.5)
        fresh = Sec2Session(_KEY_H2D, _KEY_D2H, timeout_s=3600, established_at=time.monotonic())
        dev._channel.session = old

        async def renew() -> None:
            assert not fake.written
            dev._channel.session = fresh

        dev._channel.renew = renew
        with pytest.raises(ValueError, match="requires a nonzero drive mode"):
            await dev.store_drive_image(0, named_image, mode="full")
        assert dev._channel.session is fresh
    assert old.send_counter == 0


async def test_clear_config_warns_about_named_heads_before_sending_clear(fake_transport, named_config, caplog) -> None:
    head = _detail(0, state=0xFC, role=1, mode=1, passes=3, scheme=10, status=0)
    fake = fake_transport(
        [
            _config_reply(named_config),
            _info(),
            _H("00 4E FF 00 00"),
            _page(0, [0xFC, 0xF8, 0xF8, 0xFF, 0xFF]),
            head,
            _H("00 45"),
        ]
    )
    async with _device(fake, named_config) as dev:
        dev._ident = parse_read_ident(_IDENT)
        await dev.clear_config()
    assert [frame[:2] for frame in fake.written] == [
        _H("00 40"),
        _H("00 47"),
        _H("00 4E"),
        _H("00 48"),
        _H("00 4E"),
        _H("00 45"),
    ]
    assert "can make multi-pass images at slots 0 BAD" in caplog.text


async def test_config_edit_with_unavailable_enumeration_warns_and_preserves_requested_commit(
    fake_transport, named_config, caplog
) -> None:
    fake = fake_transport([_config_reply(named_config), _info(), _H("00 4E FF 00 00"), b"\xff\x48", _H("00 45")])
    async with _device(fake, named_config) as dev:
        dev._ident = parse_read_ident(_IDENT)
        await dev.clear_config()
    assert fake.written[-1] == _H("00 45")
    assert "Could not check stored multi-pass images before the config edit" in caplog.text


async def test_named_metadata_api_queries_index_and_unmounted_backend(fake_transport, named_config):
    stored = _detail(2, state=0xFC, role=1, mode=1, passes=3, scheme=10, status=3, digest=42, limits=(27, 29))
    fake = fake_transport([_IDENT, _info(), stored, _IDENT, _H("00 4E FF 08 05")])
    async with _device(fake, named_config) as dev:
        detail = await dev.flash_slot_detail(2)
        diagnostic = await dev.flash_store_diagnostic()
    assert (detail.index, detail.digest, detail.sensor_min_c, detail.sensor_max_c) == (2, 42, 27, 29)
    assert (diagnostic.status, diagnostic.arg) == (FlashStoreStatus.UNKNOWN_VERSION, 5)
    assert fake.written == [_H("00 46"), _H("00 47"), _H("00 4E 02"), _H("00 46"), _H("00 4E FF")]


@pytest.mark.parametrize(
    ("replies", "writes", "error", "message"),
    [
        ([_H("00 4E FE")], [_H("00 4E 00")], AuthenticationRequiredError, "requires an encryption key"),
        (
            [_H("FF 4E"), _H("00 4E FE")],
            [_H("00 4E 00"), _H("00 4E FF")],
            AuthenticationRequiredError,
            "requires an encryption key",
        ),
        (
            [_H("FF 4E"), OpenDisplayTimeoutError],
            [_H("00 4E 00"), _H("00 4E FF")],
            NamedStoreUnavailableError,
            "Store diagnostic unavailable",
        ),
    ],
)
async def test_failed_discovery_preserves_admission_errors_without_arming(
    fake_transport, named_config, named_image, replies, writes, error, message
):
    fake = fake_transport([_IDENT, _info(), *replies])
    async with _device(fake, named_config) as dev:
        with pytest.raises(error, match=message):
            await dev.store_drive_image(0, named_image, mode="colour16")
    assert fake.written == [_H("00 46"), _H("00 47"), *writes]


@pytest.mark.parametrize(
    ("backend", "states", "slot", "error", "message"),
    [
        (None, [0xFF, 0, 0xFF, 0, 0xFF], None, ProtocolError, "A multi-pass image needs 3 adjacent slots"),
        (1, [0, 0, 0, 0, 0], None, ProtocolError, "A multi-pass image needs one free SD slot"),
        (None, [0xFF] * 5, 4, ValueError, "A multi-pass image needs 3 adjacent slots starting at 4"),
    ],
)
async def test_named_destination_requires_full_space(
    fake_transport, named_config, named_image, backend, states, slot, error, message
):
    info = _info(backend=backend)
    fake = fake_transport([_IDENT, info, _detail(0), _config_reply(named_config), info, _page(0, states)])
    async with _device(fake, named_config) as dev:
        with pytest.raises(error, match=message):
            await dev.store_drive_image(slot, named_image, mode="colour16")
    assert fake.written[-1] == _H("00 48")


@pytest.mark.parametrize("slot", [None, 0])
async def test_restart_requires_explicit_sd_slot(fake_transport, named_config, named_image, slot):
    fake = fake_transport([_IDENT, _info(), _detail(0)])
    async with _device(fake, named_config) as dev:
        with pytest.raises(ValueError, match="explicit slot index|Only an SD backend"):
            await dev.store_drive_image(slot, named_image, mode="colour16", restart_sd=True)
    assert fake.written == ([] if slot is None else [_H("00 46"), _H("00 47"), _H("00 4E 00")])


async def test_identical_config_skips_named_inventory(fake_transport, named_config, caplog):
    first, chunks = build_write_config_command(serialize_config(named_config))
    fake = fake_transport([_IDENT, _config_reply(named_config), _H("00 41"), *([_H("00 42")] * len(chunks))])
    async with _device(fake, named_config) as dev:
        await dev.read_ident()
        await dev.write_config(named_config)
    assert fake.written == [_H("00 46"), _H("00 40"), first, *chunks]
    assert "images" not in caplog.text


@pytest.mark.parametrize(
    ("diagnostic", "inventory", "warning", "checks_incomplete"),
    [
        (_H("00 4E FF 01 00"), [], "Changing the legacy store map", True),
        (_H("00 4E FF 07 00"), [], "Changing the store selection", False),
        (
            _H("00 4E FF 00 00"),
            [_page(0, [0xFC, 0xFF, 0xFF, 0xFF, 0xFF]), _detail(0)],
            "Stored slot changed during config impact inspection",
            True,
        ),
        (
            _H("00 4E FF 00 00"),
            [_page(0, [0xFC, 0xFF, 0xFF, 0xFF, 0xFF]), _detail(0, state=0xFC, passes=1, status=0)],
            "Changing the store selection",
            False,
        ),
    ],
)
async def test_config_impact_uses_available_storage_evidence(
    fake_transport, named_config, caplog, diagnostic, inventory, warning, checks_incomplete
):
    fake = fake_transport([_IDENT, _config_reply(named_config), _info(), diagnostic, *inventory, _H("00 45")])
    async with _device(fake, named_config) as dev:
        await dev.read_ident()
        await dev.clear_config()
    assert fake.written[-1] == _H("00 45")
    assert warning in caplog.text
    assert ("Could not check stored multi-pass images" in caplog.text) == checks_incomplete
    assert "can make multi-pass images at slots" not in caplog.text


@pytest.mark.parametrize(
    ("replaced", "error", "message"),
    [
        ("facade attachment", OpenDisplayConnectionError, "attachment changed during multi-pass image storage"),
        ("authenticated session", AuthenticationRequiredError, "session changed during multi-pass image storage"),
    ],
)
async def test_named_store_checks_owner_and_session_again_after_render(
    fake_transport, named_config, named_image, monkeypatch, replaced, error, message
):
    fake = fake_transport(_raw_discovery(named_config))
    dev = _device(fake, named_config)
    to_thread = asyncio.to_thread

    async def render_then_replace(render, *args, **kwargs):
        result = await to_thread(render, *args, **kwargs)
        if replaced == "facade attachment":
            dev._attach(fake)
        else:
            dev._channel.session = Sec2Session(_KEY_H2D, _KEY_D2H, established_at=time.monotonic())
        return result

    monkeypatch.setattr(slots.asyncio, "to_thread", render_then_replace)
    async with dev:
        with pytest.raises(error, match=message):
            await dev.store_drive_image(0, named_image, mode="colour16")
        assert fake.is_connected
    assert fake.written[-1] == _H("00 40")


@pytest.mark.parametrize(
    ("disarm_reply", "error"),
    [(OpenDisplayTimeoutError, FlashNamedPreloadError), (asyncio.CancelledError, asyncio.CancelledError)],
)
async def test_unconfirmed_arm_clearance_retires_connection(
    fake_transport, named_config, named_image, caplog, disarm_reply, error
):
    fake = fake_transport([*_raw_discovery(named_config), _H("FF 4A 00 01 05"), disarm_reply])
    async with _device(fake, named_config) as dev:
        with pytest.raises(error):
            await dev.store_drive_image(0, named_image, mode="colour16")
        assert not fake.is_connected
    assert fake.written[-2:] == [_ARM, _H("00 4A FF")]
    if disarm_reply is OpenDisplayTimeoutError:
        assert "Could not confirm PRELOAD clearance for multi-pass image storage" in caplog.text


async def test_commit_without_detail_is_inconclusive_and_leaves_healthy_link(fake_transport, named_config, named_image):
    fake = fake_transport(
        [
            *_raw_discovery(named_config),
            _ARM_ACK,
            _config_reply(named_config),
            _START_ACK,
            _H("00 71"),
            _H("00 72"),
            _H("00 73"),
            OpenDisplayTimeoutError,
        ]
    )
    async with _device(fake, named_config) as dev:
        with pytest.raises(NamedStoreVerificationError, match="confirmed commit.*inconclusive") as failure:
            await dev.store_drive_image(0, named_image, mode="colour16")
        assert failure.value.detail is None and failure.value.expected.slot == 0
        assert fake.is_connected
    assert fake.written[-1] == _H("00 4E 00")


async def test_named_config_snapshot_rejects_trailing_wire_bytes(fake_transport, named_config, named_image):
    reply = _config_reply(named_config) + b"\x00"
    fake = fake_transport([_IDENT, _info(), _detail(0), reply])
    async with _device(fake, named_config) as dev:
        with pytest.raises(ProtocolError, match="differs from announced length"):
            await dev.store_drive_image(0, named_image, mode="colour16")
    assert fake.written == [_H("00 46"), _H("00 47"), _H("00 4E 00"), _H("00 40")]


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
