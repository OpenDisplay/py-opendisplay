"""The session budget that store_drive_image checks before it reserves a slot."""

from __future__ import annotations

import math
import time
import zlib

import pytest
from PIL import Image
from test_drive_write import _config_reply
from test_qualified_store_upload import (
    _DIRECTORY,
    _FLAGS,
    _H,
    _IDENT,
    _commands,
    _info,
    _prepared_named,
    _qualified_detail,
    _ref,
    _setup,
    _start_ack,
)

from opendisplay import AuthenticationRequiredError, ProtocolError
from opendisplay.device import qualified_upload
from opendisplay.device.channel import LegacySession
from opendisplay.device.named_store import NamedStorePayload
from opendisplay.encoding.multipass import SCHEME_BWRY16
from opendisplay.models.stores import StoreFlag
from opendisplay.protocol import ENCRYPTED_CHUNK_SIZE

_LARGE = 600_000
_PROBE_REPLY = _H("FF 58 01 05")


class PlainLegacySession(LegacySession):
    """A 2.x session without its encryption, so that the fake transport can answer it."""

    def seal(self, frame: bytes) -> bytes:
        return frame

    def is_sealed(self, raw: bytes) -> bool:
        return True

    def open(self, raw: bytes) -> bytes:
        return raw


def _large_upload(monkeypatch, size: int, *, stride: int = 4096, sent: bool = False):
    """Return a device whose rendered payload has ``size`` bytes on the wire."""
    config, frames = _prepared_named()
    payload = NamedStorePayload(bytes(size), zlib.crc32(frames), Image.new("RGB", (8, 2)))
    monkeypatch.setattr(qualified_upload.NamedStorePayload, "render", lambda *_args: payload)
    info = _info(flags=_FLAGS | StoreFlag.WRITE_NAMED, stride=stride)
    replies = [info, _config_reply(config), _config_reply(config), *(_qualified_detail(slot) for slot in (1, 2, 3))]
    if sent:
        mode = dict(mode=1, passes=3, scheme=SCHEME_BWRY16)
        replies += [
            _start_ack(_H("00 85"), _H("01 03 7f")),
            *[_H("00 71")] * math.ceil(size / ENCRYPTED_CHUNK_SIZE),
            _H("00 72"),
            _H("00 73"),
            _qualified_detail(1, state=0xFC, role=1, status=0, digest=payload.digest, **mode),
        ]
    return _setup(*replies, info=info)


async def _store(device, ref, **kwargs):
    return await device.stores.store_drive_image(ref, 1, Image.new("RGB", (8, 2)), mode="colour16", **kwargs)


def _started(ble) -> bool:
    return any(command[:3] == _H("00 58 08") for command in _commands(ble))


async def test_large_image_fits_the_default_session(monkeypatch) -> None:
    device, ble = _large_upload(monkeypatch, _LARGE, sent=True)
    async with device:
        ref = await _ref(device)
        assert device._channel.session.timeout_s == 3600
        await _store(device, ref)
    sent = [command[2:] for command in _commands(ble) if command[:2] == _H("00 71")]
    assert sum(map(len, sent)) == _LARGE


@pytest.mark.parametrize(
    ("size", "stride", "timeout"),
    # The last case has room for the chunks, but not for erasing the later strides.
    [(4_000_000, 4096, 3600), (100, 4096, 60), (100, 400 * 4096, 800)],
    ids=["payload", "short-session", "later-erases"],
)
async def test_image_no_session_can_carry_is_called_too_large(monkeypatch, size, stride, timeout) -> None:
    device, ble = _large_upload(monkeypatch, size, stride=stride)
    async with device:
        ref = await _ref(device)
        device._channel.session.timeout_s = timeout
        with pytest.raises(ProtocolError, match="too large for the display's session") as failure:
            await _store(device, ref)
    assert not isinstance(failure.value, AuthenticationRequiredError)
    assert "fresh" not in str(failure.value)
    assert not _started(ble)


async def test_aged_session_asks_for_a_fresh_one(monkeypatch) -> None:
    device, ble = _large_upload(monkeypatch, _LARGE)
    async with device:
        ref = await _ref(device)
        device._channel.session.established_at -= 2500
        with pytest.raises(AuthenticationRequiredError, match="fresh authenticated attempt"):
            await _store(device, ref)
    assert not _started(ble)


async def test_transfer_slower_than_planned_stops_before_the_session_expires(monkeypatch) -> None:
    device, ble = _large_upload(monkeypatch, _LARGE, sent=True)
    async with device:
        ref = await _ref(device)

        def stall(sent: int, _total: int) -> None:
            if sent == 10 * ENCRYPTED_CHUNK_SIZE:
                device._channel.session.established_at -= 3300

        with pytest.raises(AuthenticationRequiredError, match="insufficient time"):
            await _store(device, ref, progress_callback=stall)
        ble.disconnect.assert_awaited_once()
    assert sum(command[:2] == _H("00 71") for command in _commands(ble)) == 10


@pytest.mark.parametrize(
    ("age", "timeout", "error", "match"),
    [
        (0, 60, ProtocolError, "too large for the display's session"),
        (3000, 3600, AuthenticationRequiredError, "fresh authenticated attempt"),
    ],
    ids=["too-short", "aged"],
)
async def test_legacy_session_gets_the_same_answers(monkeypatch, age, timeout, error, match) -> None:
    config, _ = _prepared_named()
    info = _info(flags=_FLAGS | StoreFlag.WRITE_NAMED)
    device, ble = _setup()
    config_reply = _config_reply(config)
    details = [_qualified_detail(slot) for slot in (1, 2, 3)]
    ble.read_response.side_effect = [
        _IDENT,
        _DIRECTORY,
        info,
        _PROBE_REPLY,
        info,
        config_reply,
        config_reply,
        *details,
    ]
    async with device:
        channel = device._channel
        channel.session = PlainLegacySession(bytes(16), bytes(8), established_at=time.monotonic() - age)
        monkeypatch.setattr(channel, "_session_timeout", lambda: timeout)
        await device.stores.discover()
        ref = (await device.stores.info(2)).ref
        assert ref is not None
        with pytest.raises(error, match=match) as failure:
            await _store(device, ref)
        assert type(failure.value) is error
    assert not any(call.args[0][:3] == _H("00 58 08") for call in ble.write_command.await_args_list)
