"""Qualified uploads through the public store view and a sealed BLE session."""

from __future__ import annotations

import struct
import time
import zlib
from dataclasses import replace
from unittest.mock import MagicMock

import pytest
from PIL import Image
from test_device_slots import _KEY_D2H, _KEY_H2D, _sealed
from test_drive_write import ALPHA, _config_reply
from test_named_store import _detail, _frames

from opendisplay import InvalidResponseError, OpenDisplayDevice, OpenDisplayTimeoutError, ProtocolError
from opendisplay.device.named_store import NamedStoreVerificationError
from opendisplay.encoding.multipass import SCHEME_BWRY16
from opendisplay.exceptions import StoreRefusedError
from opendisplay.models.config import GlobalConfig
from opendisplay.models.stores import StoreBackend, StoreFlag
from opendisplay.sec2.session import Sec2Session, open_h2d
from opendisplay.transport import BLEConnection

_H = bytes.fromhex
_IDENT = _H("00 46 0e 03 00 01 30 0c 80 00 00")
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
    return _H("00 58 04") + _REF + _detail(slot, **kwargs)[2:]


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


@pytest.mark.parametrize("restart", [False, True])
@pytest.mark.parametrize("compressed", [False, True])
async def test_qualified_named_write_validates_config_and_verifies_commit(restart: bool, compressed: bool) -> None:
    config, frames = _prepared_named()
    digest = zlib.crc32(frames)
    info = _info(
        flags=_FLAGS | StoreFlag.WRITE_NAMED,
        backend=StoreBackend.SD if restart else StoreBackend.RAW,
        stride=32768,
        erase=8192,
    )
    mode = dict(mode=1, passes=3, scheme=SCHEME_BWRY16)
    detail = _qualified_detail(1, state=0x00, status=7, **mode) if restart else _qualified_detail(1)
    remaining = [] if restart else [_qualified_detail(2), _qualified_detail(3)]
    device, ble = _setup(
        info,
        _config_reply(config),
        detail,
        *remaining,
        _start_ack(_H("00 85"), _H("01 03 7f")),
        *_DATA_END_COMPLETE,
        _qualified_detail(1, state=0xFC, role=1, status=0, digest=digest, **mode),
        info=info,
    )
    async with device:
        ref = await _ref(device)
        result = await device.stores.write_named(
            ref, 1, frames, compressed=compressed, restart_fingerprint=0x9A02D9FC if restart else None, **mode
        )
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
    assert ble.read_response.await_args_list[-5].kwargs["timeout"] == pytest.approx(20.0 if restart else 24.8)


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
