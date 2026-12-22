"""Qualified uploads through the public store view and a sealed BLE session."""

from __future__ import annotations

import math
import struct
import time
import zlib
from dataclasses import replace
from unittest.mock import AsyncMock, MagicMock

import pytest
from PIL import Image
from test_device_slots import _KEY_D2H, _KEY_H2D, _sealed
from test_drive_write import ALPHA, _config_reply
from test_named_store import _detail, _frames

from opendisplay import (
    AuthenticationRequiredError,
    DitherMode,
    ImageEncodingError,
    InvalidResponseError,
    NamedStoreIdentity,
    OpenDisplayConnectionError,
    OpenDisplayDevice,
    OpenDisplayTimeoutError,
    ProtocolError,
)
from opendisplay.device import qualified_upload
from opendisplay.device.named_store import NamedStorePayload, NamedStoreVerificationError
from opendisplay.encoding.multipass import SCHEME_BWRY16
from opendisplay.exceptions import StoreRefusedError
from opendisplay.models.config import GlobalConfig
from opendisplay.models.stores import StoreBackend, StoreFlag
from opendisplay.protocol import ENCRYPTED_CHUNK_SIZE
from opendisplay.sec2.session import Sec2Session, open_h2d
from opendisplay.transport import BLEConnection

_H = bytes.fromhex
_IDENT = _H("00 46 0a 03 00 01 30 0c 80 00 00")
_REF = b"\x02store123"
_SLOT = b"\x01"
_FRAME = b"\xa5\x27"
_DIRECTORY = _H("00 58 01 00 00 ff 01 02")
_FLAGS = StoreFlag.ADOPTED | StoreFlag.SLOT_DETAIL | StoreFlag.WRITE_DIRECT | StoreFlag.WRITE_PIPE
_DATA_END_COMPLETE = (_H("00 71"), _H("00 72"), _H("00 73"))


def _info(
    *,
    binding: bytes = _REF[1:],
    flags: StoreFlag = _FLAGS,
    backend: StoreBackend = StoreBackend.RAW,
    stride: int = 4096,
    erase: int = 4096,
) -> bytes:
    geometry = (stride, 6 * stride, erase) if backend == StoreBackend.RAW else (0, 0, 0)
    return _H("00 58 02") + struct.pack("<BBBBHBIIII8s", 2, backend, 2, 4, flags, 5, 2, *geometry, binding)


def _qualified_detail(slot: int, **kwargs) -> bytes:
    return _H("00 58 04") + _REF + _detail(slot, **kwargs)


def _start_ack(family: bytes, body: bytes = b"") -> bytes:
    return _H("00 58 08") + _REF + _SLOT + family + body


def _setup(*responses: bytes | BaseException, info: bytes | None = None) -> tuple[OpenDisplayDevice, MagicMock]:
    ble = MagicMock(spec=BLEConnection, is_connected=True, max_frame=244)
    ble.get_att_mtu.return_value = 247
    replies = (_DIRECTORY, info or _info(), *responses)
    sealed = iter(_sealed(*(reply for reply in replies if isinstance(reply, bytes))))
    ble.read_response.side_effect = [
        _IDENT,
        *[next(sealed) if isinstance(reply, bytes) else reply for reply in replies],
    ]

    async def disconnect() -> None:
        ble.is_connected = False

    ble.disconnect.side_effect = disconnect
    return OpenDisplayDevice(transport=ble, auto_interrogate=False), ble


async def _ref(device: OpenDisplayDevice):
    device._channel.session = Sec2Session(_KEY_H2D, _KEY_D2H, established_at=time.monotonic())
    directory = await device.stores.discover()
    assert directory is not None and directory.ids == (2,)
    ref = (await device.stores.info(2)).ref
    assert ref is not None
    return ref


def _commands(ble: MagicMock) -> list[bytes]:
    writes = [call.args[0] for call in ble.write_command.await_args_list]
    assert writes[0] == b"\x00\x46"
    return [frame[:2] + open_h2d(_KEY_H2D, frame) for frame in writes[1:]]


@pytest.mark.parametrize("compressed", [False, True])
async def test_qualified_direct_write_sends_pixels_only_via_data(compressed: bool) -> None:
    device, ble = _setup(_info(), _qualified_detail(1), _start_ack(_H("00 70")), *_DATA_END_COMPLETE)
    async with device:
        ref = await _ref(device)
        await device.stores.write(ref, 1, _FRAME, compressed=compressed)
    commands = _commands(ble)
    start, data, end = commands[-3:]
    assert start == _H("00 58 08") + _REF + _SLOT + bytes(9) + _H("00 70") + (
        struct.pack("<I", len(_FRAME)) if compressed else b""
    )
    assert data[:2] == _H("00 71")
    assert (zlib.decompress(data[2:]) if compressed else data[2:]) == _FRAME
    assert end == _H("00 72 00")
    assert all(command[:2] == _H("00 58") for command in commands[:-2])


@pytest.mark.parametrize("compressed", [False, True])
async def test_qualified_pipe_write_uses_pipe_data_and_end(compressed: bool) -> None:
    ack = _start_ack(_H("00 80"), _H("01 04 08 f4 00 01"))
    device, ble = _setup(_info(), _qualified_detail(1), ack, _H("00 81 00 00 00 00 00"), _H("00 82"), _H("00 73"))
    async with device:
        ref = await _ref(device)
        await device.stores.write(ref, 1, _FRAME, pipe=True, compressed=compressed)
    commands = _commands(ble)
    start, data = commands[4:6]
    assert start[:24] == _H("00 58 08") + _REF + _SLOT + bytes(9) + _H("00 80")
    assert start[24:26] == bytes([1, compressed])
    assert start[27] == 1
    assert int.from_bytes(start[30:34], "little") == len(_FRAME)
    assert data[:3] == _H("00 81 00")
    assert (zlib.decompress(data[3:]) if compressed else data[3:]) == _FRAME
    assert commands[6:] == ([_H("00 82 00")] if compressed else [])


async def test_qualified_ordinary_replacement_sends_observed_exact_guard() -> None:
    info = _info(flags=StoreFlag.ADOPTED | StoreFlag.SLOT_LIST | StoreFlag.WRITE_DIRECT)
    digest = 0x12345678
    page = _H("00 58 03") + _REF + _H("01 01 01 fc") + struct.pack("<I", digest)
    device, ble = _setup(info, page, _start_ack(_H("00 70")), *_DATA_END_COMPLETE, info=info)
    async with device:
        ref = await _ref(device)
        await device.stores.write(ref, 1, _FRAME, replace_digest=digest)
    start = _commands(ble)[-3]
    assert start == _H("00 58 08") + _REF + _SLOT + b"\x01" + struct.pack("<II", digest, 0) + _H("00 70")


def _prepared_named(*, streaming: bool = True) -> tuple[GlobalConfig, bytes]:
    display = replace(ALPHA.displays[0], pixel_width=8, pixel_height=2, rotation=0, transmission_modes=int(streaming))
    config = replace(ALPHA, displays=[display])
    return config, _frames(config, Image.new("RGB", (8, 2)))


@pytest.mark.parametrize("render", [False, True])
@pytest.mark.parametrize("restart", [False, True])
@pytest.mark.parametrize("compressed", [False, True])
async def test_qualified_named_write_validates_config_and_verifies_commit(
    render: bool, restart: bool, compressed: bool
) -> None:
    config, frames = _prepared_named()
    digest = zlib.crc32(frames)
    info = _info(
        flags=_FLAGS | StoreFlag.WRITE_NAMED,
        backend=StoreBackend.SD if restart else StoreBackend.RAW,
        stride=47 * 4096,
    )
    mode = dict(mode=1, passes=3, scheme=SCHEME_BWRY16)
    detail = _qualified_detail(1, state=0x00, status=7, **mode) if restart else _qualified_detail(1)
    remaining = [] if restart else [_qualified_detail(2), _qualified_detail(3)]
    device, ble = _setup(
        info,
        _config_reply(config),
        *([_config_reply(config)] if render else []),
        detail,
        *remaining,
        _start_ack(_H("00 85"), _H("01 03 7f")),
        *_DATA_END_COMPLETE,
        _qualified_detail(1, state=0xFC, role=1, status=0, digest=digest, **mode),
        info=info,
    )
    async with device:
        ref = await _ref(device)
        # Individual reply timeouts may exceed the lifetime of a fast, successful transaction.
        device._channel.session.timeout_s = 60
        fingerprint = 0x9A02D9FC if restart else None
        if render:
            rendered = await device.stores.store_drive_image(
                ref,
                1,
                Image.new("RGB", (8, 2)),
                mode="colour16",
                dither_mode=DitherMode.NONE,
                compress=compressed,
                restart_fingerprint=fingerprint,
            )
            assert rendered.processed.size == (8, 2)
            result = rendered.detail
        else:
            result = await device.stores.write_named(
                ref, 1, frames, compressed=compressed, restart_fingerprint=fingerprint, **mode
            )
    assert all(cmd[:2] not in (_H("00 4A"), _H("00 85")) for cmd in _commands(ble))
    assert result.digest == digest
    start, data, end, verify = _commands(ble)[-4:]
    guard = b"\x02" + struct.pack("<II", 0, 0x9A02D9FC) if restart else bytes(9)
    start_body = bytes([1, 0, 0x20 | compressed, 1, 3])
    if compressed:
        start_body += struct.pack("<I", len(frames))
    start_body += struct.pack("<I", digest)
    assert start == _H("00 58 08") + _REF + _SLOT + guard + _H("00 85") + start_body
    assert data[:2] == _H("00 71")
    assert (zlib.decompress(data[2:]) if compressed else data[2:]) == frames
    assert end == _H("00 72 00")
    assert verify == _H("00 58 04") + _REF + _SLOT
    waits = [call.kwargs["timeout"] for call in ble.read_response.await_args_list[-5:-1]]
    assert waits == pytest.approx([20.0 if restart else 38.8, 90, 90, 130])


@pytest.mark.parametrize(
    "continuation",
    [
        _qualified_detail(2, state=0xFC, digest=0x12345678),
        _qualified_detail(2, state=0xF8, role=2, head=0, mode=1, passes=3, scheme=SCHEME_BWRY16),
    ],
    ids=["ordinary_image", "named_member"],
)
async def test_qualified_raw_named_write_refuses_occupied_continuation(continuation: bytes) -> None:
    config, frames = _prepared_named()
    info = _info(flags=_FLAGS | StoreFlag.WRITE_NAMED)
    device, ble = _setup(info, _config_reply(config), _qualified_detail(1), continuation, info=info)
    async with device:
        ref = await _ref(device)
        with pytest.raises(ProtocolError, match="Slot 2 is occupied"):
            await device.stores.write_named(ref, 1, frames, mode=1, passes=3, scheme=SCHEME_BWRY16)
    assert _commands(ble)[-2:] == [_H("00 58 04") + _REF + bytes([slot]) for slot in (1, 2)]


async def test_qualified_replacement_refuses_changed_digest() -> None:
    device, ble = _setup(_info(), _qualified_detail(1, state=0xFC, digest=0x33333333))
    async with device:
        ref = await _ref(device)
        with pytest.raises(ProtocolError, match="no VALID ordinary image with the supplied digest"):
            await device.stores.write(ref, 1, _FRAME, replace_digest=0x44444444)
    assert [cmd[:3] for cmd in _commands(ble)] == [_H("00 58") + bytes([sub]) for sub in (1, 2, 2, 4)]


@pytest.mark.parametrize(
    ("answer", "expected", "retired"),
    [
        (_H("ff 58 07 08"), StoreRefusedError, False),
        (_start_ack(_H("00 70")) + b"\x00", InvalidResponseError, True),
        (OpenDisplayTimeoutError("no qualified START response"), OpenDisplayTimeoutError, True),
    ],
)
async def test_qualified_write_stops_if_start_is_unaccepted(answer, expected, retired: bool) -> None:
    device, ble = _setup(_info(), _qualified_detail(1), answer)
    async with device:
        ref = await _ref(device)
        with pytest.raises(expected):
            await device.stores.write(ref, 1, _FRAME, compressed=True)
        assert ble.is_connected is not retired
    assert [cmd[:3] for cmd in _commands(ble)] == [_H("00 58") + bytes([sub]) for sub in (1, 2, 2, 4, 8)]


async def test_qualified_write_rejects_stale_binding_before_start() -> None:
    device, ble = _setup(_info(binding=b"changed!"))
    async with device:
        ref = await _ref(device)
        with pytest.raises(ProtocolError, match="changed"):
            await device.stores.write(ref, 1, _FRAME)
    assert [cmd[:3] for cmd in _commands(ble)] == [_H("00 58") + bytes([sub]) for sub in (1, 2, 2)]


async def test_qualified_write_closes_link_after_lost_completion() -> None:
    device, ble = _setup(
        _info(),
        _qualified_detail(1),
        _start_ack(_H("00 70")),
        _H("00 71"),
        _H("00 72"),
        OpenDisplayTimeoutError("no commit response"),
    )
    async with device:
        ref = await _ref(device)
        with pytest.raises(OpenDisplayTimeoutError, match="no commit response") as failure:
            await device.stores.write(ref, 1, _FRAME)
        assert "inspect slot 1" in failure.value.__notes__[0]
        ble.disconnect.assert_awaited_once()
    assert _commands(ble)[-1] == _H("00 72 00")


@pytest.mark.parametrize(
    ("data", "slot", "replace_digest", "match", "inspects"),
    [
        (b"", 1, None, "Frame length must be positive", False),
        (_FRAME, 1, -1, "Replacement digest must fit", False),
        (b"\x01", 1, None, "expected 2", True),
        (_FRAME, 5, None, "outside the selected store", True),
    ],
)
async def test_qualified_write_checks_frame_and_destination(data, slot, replace_digest, match, inspects) -> None:
    device, ble = _setup(_info())
    async with device:
        ref = await _ref(device)
        with pytest.raises(ValueError, match=match):
            await device.stores.write(ref, slot, data, replace_digest=replace_digest)
    assert [cmd[:3] for cmd in _commands(ble)] == [_H("00 58 01"), _H("00 58 02")] + [_H("00 58 02")] * inspects


@pytest.mark.parametrize(
    ("detail", "match"),
    [
        (None, "no slot metadata"),
        (_qualified_detail(1, state=0xFC, role=1, mode=1, passes=3), "reserved for named storage"),
        (_qualified_detail(1, state=0xFC), "Slot 1 is occupied"),
    ],
    ids=["no_metadata", "named_head", "ordinary_image"],
)
async def test_qualified_ordinary_write_requires_reusable_destination(detail: bytes | None, match: str) -> None:
    flags = _FLAGS if detail is not None else _FLAGS & ~StoreFlag.SLOT_DETAIL
    info = _info(flags=flags)
    device, ble = _setup(info, *([detail] if detail is not None else []), info=info)
    async with device:
        ref = await _ref(device)
        with pytest.raises(ProtocolError, match=match):
            await device.stores.write(ref, 1, _FRAME)
    assert _commands(ble)[-1] == (_H("00 58 04") + _REF + _SLOT if detail is not None else _H("00 58 02 02"))


@pytest.mark.parametrize(
    ("options", "size", "streaming", "error", "match", "reads_config"),
    [
        ({}, 0, True, ValueError, "image length must be positive", False),
        ({"scheme": 0x100}, None, True, ValueError, "scheme must fit", False),
        ({"restart_fingerprint": 1 << 32}, None, True, ValueError, "fingerprint must fit", False),
        ({}, 1, True, ValueError, "expected", True),
        ({"mode": 249}, None, True, ValueError, "absent from the installed config", True),
        ({"passes": 2}, None, True, ValueError, "do not match the installed drive mode", True),
        ({"compressed": True}, None, False, ProtocolError, "requires advertised streaming decompression", True),
    ],
    ids=["empty", "scheme", "fingerprint", "wrong_size", "unknown_mode", "wrong_passes", "no_decompression"],
)
async def test_qualified_named_write_checks_prepared_input(
    options, size, streaming: bool, error, match: str, reads_config: bool
) -> None:
    config, frames = _prepared_named(streaming=streaming)
    info = _info(flags=_FLAGS | StoreFlag.WRITE_NAMED)
    device, ble = _setup(info, _config_reply(config), info=info)
    async with device:
        ref = await _ref(device)
        with pytest.raises(error, match=match):
            await device.stores.write_named(
                ref, 1, frames[:size], **(dict(mode=1, passes=3, scheme=SCHEME_BWRY16) | options)
            )
    assert _commands(ble)[-1] == (_H("00 40") if reads_config else _H("00 58 02 02"))


@pytest.mark.parametrize(
    ("detail", "restart", "match"),
    [
        (None, None, "require indexed slot detail"),
        (_qualified_detail(1, status=8), None, "unavailable at slot 1"),
        (
            _qualified_detail(1, state=0, status=7, mode=1, passes=3, scheme=SCHEME_BWRY16),
            0xF00,
            "no matching unfinished SD reservation",
        ),
    ],
    ids=["no_detail", "read_only", "changed_sd_reservation"],
)
async def test_qualified_named_write_checks_guard_before_start(detail: bytes | None, restart, match: str) -> None:
    config, frames = _prepared_named()
    flags = _FLAGS | StoreFlag.WRITE_NAMED
    if detail is None:
        flags &= ~StoreFlag.SLOT_DETAIL
    info = _info(flags=flags, backend=StoreBackend.SD if restart is not None else StoreBackend.RAW)
    device, ble = _setup(info, _config_reply(config), *([detail] if detail is not None else []), info=info)
    async with device:
        ref = await _ref(device)
        with pytest.raises(ProtocolError, match=match):
            await device.stores.write_named(
                ref, 1, frames, mode=1, passes=3, scheme=SCHEME_BWRY16, restart_fingerprint=restart
            )
    assert _commands(ble)[-1] == (_H("00 58 04") + _REF + _SLOT if detail is not None else _H("00 40"))


@pytest.mark.parametrize("verification_times_out", [False, True], ids=["wrong_metadata", "lost_detail"])
async def test_qualified_named_write_reports_inconclusive_verification(verification_times_out: bool) -> None:
    config, frames = _prepared_named()
    info = _info(flags=_FLAGS | StoreFlag.WRITE_NAMED)
    verification = OpenDisplayTimeoutError("no detail reply") if verification_times_out else _qualified_detail(1)
    device, ble = _setup(
        info,
        _config_reply(config),
        *(_qualified_detail(index) for index in (1, 2, 3)),
        _start_ack(_H("00 85"), _H("01 03 7f")),
        *_DATA_END_COMPLETE,
        verification,
        info=info,
    )
    async with device:
        ref = await _ref(device)
        with pytest.raises(NamedStoreVerificationError, match="confirmed commit") as failure:
            await device.stores.write_named(ref, 1, frames, mode=1, passes=3, scheme=SCHEME_BWRY16)
        assert (failure.value.detail is None) == verification_times_out
        assert ble.is_connected is not verification_times_out
    assert _commands(ble)[-1] == _H("00 58 04") + _REF + _SLOT


async def test_qualified_write_aborts_if_link_budget_shrinks_before_start() -> None:
    device, ble = _setup(_info(), _qualified_detail(1))
    ble.get_att_mtu.side_effect = [247, 247, 247, 247, 21]
    async with device:
        ref = await _ref(device)
        with pytest.raises(ProtocolError, match="cannot carry qualified upload DATA"):
            await device.stores.write(ref, 1, _FRAME)
    assert _commands(ble)[-1] == _H("00 58 04") + _REF + _SLOT


async def test_qualified_pipe_write_retires_if_peer_accepts_an_unusable_frame() -> None:
    ack = _start_ack(_H("00 80"), _H("01 04 08 13 00 01"))
    device, ble = _setup(_info(), _qualified_detail(1), ack)
    async with device:
        ref = await _ref(device)
        with pytest.raises(InvalidResponseError, match="cannot carry a DATA byte"):
            await device.stores.write(ref, 1, _FRAME, pipe=True)
        ble.disconnect.assert_awaited_once()
    assert _commands(ble)[-1][:3] == _H("00 58 08")


async def test_qualified_write_reports_commit_refusal() -> None:
    device, ble = _setup(_info(), _qualified_detail(1), _start_ack(_H("00 70")), _H("00 71"), _H("00 72"), _H("00 74"))
    async with device:
        ref = await _ref(device)
        with pytest.raises(ProtocolError, match="Store 2 slot 1 did not confirm commit"):
            await device.stores.write(ref, 1, _FRAME)
        ble.disconnect.assert_awaited_once()
    assert _commands(ble)[-1] == _H("00 72 00")


@pytest.mark.parametrize("compressed", [False, True])
async def test_qualified_pipe_write_rejects_early_end_ack(compressed: bool) -> None:
    # The window holds one DATA frame, and each frame holds a single byte.
    ack = _start_ack(_H("00 80"), _H("01 01 01 14 00 01"))
    device, ble = _setup(_info(), _qualified_detail(1), ack, _H("00 82"))
    async with device:
        ref = await _ref(device)
        with pytest.raises(ProtocolError, match="Unexpected END ACK during qualified PIPE_WRITE DATA"):
            await device.stores.write(ref, 1, _FRAME, pipe=True, compressed=compressed)
        ble.disconnect.assert_awaited_once()
    assert [cmd[:2] for cmd in _commands(ble)[-2:]] == [_H("00 58"), _H("00 81")]


def _slot_page(start: int, states: list[int]) -> bytes:
    return (
        _H("00 58 03")
        + _REF
        + bytes([start, len(states)])
        + b"".join(struct.pack("<BBI", start + i, state, 0) for i, state in enumerate(states))
    )


@pytest.mark.parametrize("render", [False, True], ids=["prepared", "automatic"])
@pytest.mark.parametrize("stage", ["start", "end", "completion"])
async def test_named_timeout_preserves_selected_store_and_expected_occupant(render, stage):
    config, frames = _prepared_named()
    info = _info(flags=_FLAGS | StoreFlag.SLOT_LIST | StoreFlag.WRITE_NAMED)
    placement = [_config_reply(config), _slot_page(0, [0xFC, 0xFF, 0xFF, 0xFF, 0xFF])] if render else []
    replies = [_start_ack(_H("00 85"), _H("01 03 7F")), *_DATA_END_COMPLETE]
    lost = {"start": 0, "end": 2, "completion": 3}[stage]
    device, ble = _setup(
        info,
        _config_reply(config),
        *placement,
        *(_qualified_detail(i) for i in (1, 2, 3)),
        *replies[:lost],
        OpenDisplayTimeoutError("lost reply"),
        info=info,
    )
    async with device:
        ref = await _ref(device)
        with pytest.raises(OpenDisplayTimeoutError, match="lost reply") as failure:
            if render:
                await device.stores.store_drive_image(
                    ref,
                    None,
                    Image.new("RGB", (8, 2)),
                    mode="colour16",
                    dither_mode=DitherMode.NONE,
                )
            else:
                await device.stores.write_named(ref, 1, frames, mode=1, passes=3, scheme=SCHEME_BWRY16)
        assert failure.value.named_store_attempt == NamedStoreIdentity(
            1, 1, 3, SCHEME_BWRY16, zlib.crc32(frames), store_id=2
        )
        assert any("store 2 slot 1" in note for note in failure.value.__notes__)
        assert not ble.is_connected
        ble.disconnect.assert_awaited_once()
    commands = _commands(ble)
    assert sum(cmd.startswith(_H("00 58 08")) for cmd in commands) == 1
    assert commands[-1].startswith(_H("00 58 08") if stage == "start" else _H("00 72"))


@pytest.mark.parametrize(("slot", "fingerprint"), [(None, 1), (1, -1), (1, 1 << 32)])
async def test_rendered_restart_requires_explicit_slot_and_valid_fingerprint(slot, fingerprint):
    device, ble = _setup(info=_info(flags=_FLAGS | StoreFlag.WRITE_NAMED, backend=StoreBackend.SD))
    async with device:
        ref = await _ref(device)
        before = _commands(ble)
        with pytest.raises(ValueError, match="explicit slot and a four-byte fingerprint"):
            await device.stores.store_drive_image(
                ref, slot, Image.new("RGB", (8, 2)), mode="colour16", restart_fingerprint=fingerprint
            )
        assert _commands(ble) == before


@pytest.mark.parametrize("render", [False, True], ids=["prepared", "rendered"])
async def test_named_upload_requires_current_device_identity(render):
    info = _info(flags=_FLAGS | StoreFlag.WRITE_NAMED)
    device, ble = _setup(info, info=info)
    async with device:
        ref = await _ref(device)
        device._ident = None
        with pytest.raises(ProtocolError, match="current device identity"):
            if render:
                await device.stores.store_drive_image(ref, 1, Image.new("RGB", (8, 2)), mode="colour16")
            else:
                _, frames = _prepared_named()
                await device.stores.write_named(ref, 1, frames, mode=1, passes=3, scheme=SCHEME_BWRY16)
    assert _commands(ble)[-1] == _H("00 58 02 02")


@pytest.mark.parametrize("can_list", [False, True], ids=["no-list", "fragmented"])
async def test_automatic_placement_requires_a_known_contiguous_run(can_list):
    config, _ = _prepared_named()
    flags = _FLAGS | StoreFlag.WRITE_NAMED
    pages = []
    if can_list:
        flags |= StoreFlag.SLOT_LIST
        pages = [_slot_page(0, [0xFF, 0xFF, 0xFC, 0xFF, 0xFF])]
    info = _info(flags=flags)
    device, ble = _setup(info, _config_reply(config), _config_reply(config), *pages, info=info)
    async with device:
        ref = await _ref(device)
        reason = "No reusable run of 3 slots on store 2" if can_list else "requires SLOT_LIST"
        with pytest.raises(ProtocolError, match=reason):
            await device.stores.store_drive_image(ref, None, Image.new("RGB", (8, 2)), mode="colour16")
    assert _commands(ble)[-1] == (_H("00 58 03") + _REF + _H("00 20") if can_list else _H("00 40"))


async def test_rendered_upload_selects_first_run_across_pages_and_keeps_playback_restrictions():
    config, frames = _prepared_named()
    info = _info(flags=_FLAGS | StoreFlag.SLOT_LIST | StoreFlag.WRITE_NAMED)
    device, ble = _setup(
        info,
        _config_reply(config),
        _config_reply(config),
        _slot_page(0, [0xFC, 0xFF]),
        _slot_page(2, [0xFF] * 3),
        *(_qualified_detail(i) for i in (1, 2, 3)),
        _start_ack(_H("00 85"), _H("01 03 7F")),
        *_DATA_END_COMPLETE,
        _qualified_detail(
            1,
            state=0xFC,
            role=1,
            mode=1,
            passes=3,
            scheme=SCHEME_BWRY16,
            status=3,
            limits=(20, 29),
            digest=zlib.crc32(frames),
        ),
        info=info,
    )
    async with device:
        ref = await _ref(device)
        result = await device.stores.store_drive_image(
            ref,
            None,
            Image.new("RGB", (8, 2)),
            mode="colour16",
            dither_mode=DitherMode.NONE,
        )
    assert result.detail.index == 1 and result.detail.availability == 3
    assert (result.detail.sensor_min_c, result.detail.sensor_max_c) == (20, 29)
    assert _commands(ble)[-4][:22] == _H("00 58 08") + _REF + _SLOT + bytes(9)


@pytest.mark.parametrize(
    ("backend", "state", "role", "status", "fingerprint"),
    [
        (StoreBackend.RAW, 0xFC, 1, 0, None),
        (StoreBackend.RAW, 0, 0, 1, None),
        (StoreBackend.SD, 0xFC, 1, 0, None),
        (StoreBackend.SD, 0, 0, 7, None),
        (StoreBackend.SD, 0, 0, 7, 0x12345678),
    ],
)
async def test_rendered_upload_never_overwrites_an_occupied_slot(backend, state, role, status, fingerprint):
    config, _ = _prepared_named()
    info = _info(flags=_FLAGS | StoreFlag.WRITE_NAMED, backend=backend)
    detail = _qualified_detail(1, state=state, role=role, mode=1, passes=3, scheme=SCHEME_BWRY16, status=status)
    device, ble = _setup(info, _config_reply(config), _config_reply(config), detail, info=info)
    async with device:
        ref = await _ref(device)
        with pytest.raises(ProtocolError, match="occupied|no matching"):
            await device.stores.store_drive_image(
                ref,
                1,
                Image.new("RGB", (8, 2)),
                mode="colour16",
                restart_fingerprint=fingerprint,
            )
    assert _commands(ble)[-1] == _H("00 58 04") + _REF + _SLOT


async def test_large_upload_finishes_before_session_renewal(monkeypatch):
    config, frames = _prepared_named()
    payload = NamedStorePayload(bytes(600_000), zlib.crc32(frames), Image.new("RGB", (8, 2)))
    monkeypatch.setattr(qualified_upload.NamedStorePayload, "render", lambda *_args: payload)
    info = _info(flags=_FLAGS | StoreFlag.WRITE_NAMED, stride=64 * 4096)
    device, ble = _setup(
        info,
        _config_reply(config),
        _config_reply(config),
        *(_qualified_detail(slot) for slot in (1, 2, 3)),
        _start_ack(_H("00 85"), _H("01 03 7f")),
        *[_H("00 71")] * math.ceil(600_000 / ENCRYPTED_CHUNK_SIZE),
        _H("00 72"),
        _H("00 73"),
        _qualified_detail(
            1, state=0xFC, role=1, status=0, digest=payload.digest, mode=1, passes=3, scheme=SCHEME_BWRY16
        ),
        info=info,
    )
    async with device:
        ref = await _ref(device)
        channel = device._channel
        session = channel.session
        session.timeout_s = 60
        session.established_at -= 50
        renew = AsyncMock()
        channel.renew = renew

        def progress(sent: int, _total: int) -> None:
            if sent == 10 * ENCRYPTED_CHUNK_SIZE:
                session.established_at -= 11  # Past the reported lifetime, but the device still accepts DATA.

        result = await device.stores.store_drive_image(
            ref, 1, Image.new("RGB", (8, 2)), mode="colour16", progress_callback=progress
        )
        assert result.detail.digest == payload.digest
        assert channel.session is session
        renew.assert_not_awaited()
        await channel.prepare_session()
        renew.assert_awaited_once_with()
    sent = sum(len(cmd) - 2 for cmd in _commands(ble) if cmd[:2] == _H("00 71"))
    assert sent == 600_000


async def test_active_upload_stops_on_device_session_expiration():
    device, ble = _setup(_info(), _qualified_detail(1), _start_ack(_H("00 70")))
    # The device reports SESSION_REQUIRED in plaintext instead of acknowledging DATA.
    ble.read_response.side_effect = [*ble.read_response.side_effect, _H("00 71 FE")]
    async with device:
        ref = await _ref(device)
        with pytest.raises(AuthenticationRequiredError):
            await device.stores.write(ref, 1, _FRAME)
        ble.disconnect.assert_awaited_once()
    assert _commands(ble)[-1][:2] == _H("00 71")


@pytest.mark.parametrize("failure", ["render", "config"])
async def test_rendered_upload_stops_before_start_on_failure(monkeypatch, failure):
    config, _ = _prepared_named()
    other, _ = _prepared_named(streaming=False)
    info = _info(flags=_FLAGS | StoreFlag.WRITE_NAMED)
    device, ble = _setup(
        info,
        _config_reply(config),
        _config_reply(other if failure == "config" else config),
        *(_qualified_detail(i) for i in (1, 2, 3)),
        info=info,
    )
    async with device:
        ref = await _ref(device)
        if failure == "render":
            monkeypatch.setattr(qualified_upload, "prepare_multipass", lambda image, *_args, **_kw: (b"", image))
            error, match = ImageEncodingError, "renderer returned"
        else:
            error, match = ProtocolError, "changed during rendering"
        with pytest.raises(error, match=match):
            await device.stores.store_drive_image(ref, 1, Image.new("RGB", (8, 2)), mode="colour16")
    assert all(cmd[:3] in (_H("00 58 01"), _H("00 58 02"), _H("00 58 04"), _H("00 40")) for cmd in _commands(ble))


@pytest.mark.parametrize("failure", ["connection", "session"])
async def test_rendered_upload_does_not_cross_an_attachment_or_session_change(monkeypatch, failure):
    config, _ = _prepared_named()
    info = _info(flags=_FLAGS | StoreFlag.WRITE_NAMED)
    device, ble = _setup(info, _config_reply(config), info=info)
    async with device:
        ref = await _ref(device)
        render = qualified_upload.prepare_multipass

        def swap(*args, **kwargs):
            result = render(*args, **kwargs)
            if failure == "connection":
                device._attached_channel = MagicMock()
            else:
                device._channel.session = None
            return result

        monkeypatch.setattr(qualified_upload, "prepare_multipass", swap)
        original = device._channel
        try:
            with pytest.raises((OpenDisplayConnectionError, AuthenticationRequiredError), match="changed"):
                await device.stores.store_drive_image(ref, 1, Image.new("RGB", (8, 2)), mode="colour16")
        finally:
            device._attached_channel = original
    assert _commands(ble)[-1] == _H("00 40")
