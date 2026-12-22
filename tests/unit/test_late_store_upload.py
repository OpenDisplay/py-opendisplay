"""Store uploads that start late in an owner session's lifetime."""

from __future__ import annotations

import time
import zlib

import pytest
from test_device_slots import _KEY_D2H, _KEY_H2D
from test_drive_write import _config_reply
from test_qualified_store_upload import (
    _DATA_END_COMPLETE,
    _DIRECTORY,
    _FLAGS,
    _FRAME,
    _H,
    _IDENT,
    _commands,
    _info,
    _prepared_named,
    _qualified_detail,
    _ref,
    _sealed,
    _setup,
    _start_ack,
)

from opendisplay import StoreDiscoveryRequiredError
from opendisplay.device import qualified_upload
from opendisplay.device.budget import upload_seconds
from opendisplay.device.channel import LegacySession, SecureChannel
from opendisplay.encoding.multipass import SCHEME_BWRY16
from opendisplay.models.stores import StoreFlag
from opendisplay.sec2.session import Sec2Session

_BEFORE_START = (_info(), _qualified_detail(1))
_UPLOAD = (*_BEFORE_START, _start_ack(_H("00 70")), *_DATA_END_COMPLETE)
_MODE = dict(mode=1, passes=3, scheme=SCHEME_BWRY16)
# A small upload is planned to need about 335 s of the 3240 s before the renewal boundary.
_LATE = 3000


@pytest.fixture
def named():
    """The frames of a small multi-pass image and the replies that precede and answer its START."""
    config, frames = _prepared_named()
    info = _info(flags=_FLAGS | StoreFlag.WRITE_NAMED)
    before = (info, _config_reply(config), *(_qualified_detail(slot) for slot in (1, 2, 3)))
    committed = _qualified_detail(1, state=0xFC, role=1, status=0, digest=zlib.crc32(frames), **_MODE)
    return frames, info, before, (_start_ack(_H("00 85"), _H("01 03 7f")), *_DATA_END_COMPLETE, committed)


def _renewable(channel: SecureChannel, age: float = 0.0, *, timeout_s: int = 3600) -> list[Sec2Session]:
    """Age the session, and let the channel replace it as a new handshake would."""
    renewed: list[Sec2Session] = []

    async def renew() -> None:
        session = Sec2Session(_KEY_H2D, _KEY_D2H, established_at=time.monotonic())
        session.timeout_s = timeout_s
        channel.session = session
        renewed.append(session)

    channel.renew = renew
    assert channel.session is not None
    channel.session.established_at -= age
    channel.session.timeout_s = timeout_s
    return renewed


def _starts(ble) -> int:
    return sum(command[:3] == _H("00 58 08") for command in _commands(ble))


@pytest.mark.parametrize("kind", ["direct", "pipe", "named"])
async def test_late_upload_renews_before_start_and_succeeds_after_discovery(named, kind: str) -> None:
    frames, info, before, answers = named
    if kind != "named":
        info, before, answers = _info(), _BEFORE_START, _UPLOAD[2:]
    if kind == "pipe":
        answers = (_start_ack(_H("00 80"), _H("01 04 08 f4 00 01")), _H("00 81 00 00 00 00 00"), *answers[2:])
        answers = (*answers[:2], _H("00 82"), _H("00 73"))
    device, ble = _setup(*before, info=info)

    async def upload(ref) -> None:
        if kind == "named":
            await device.stores.write_named(ref, 1, frames, **_MODE)
        else:
            await device.stores.write(ref, 1, _FRAME, pipe=kind == "pipe")

    async with device:
        ref = await _ref(device)
        renewed = _renewable(device._channel, _LATE)
        with pytest.raises(StoreDiscoveryRequiredError, match="was renewed. Nothing was stored") as failure:
            await upload(ref)
        assert failure.value.named_store_attempt is None
        assert len(renewed) == 1 and ble.is_connected
        assert _starts(ble) == 0
        with pytest.raises(StoreDiscoveryRequiredError, match="Discover qualified stores"):
            await upload(ref)

        ble.write_command.reset_mock()
        ble.read_response.side_effect = [_IDENT, *_sealed(_DIRECTORY, info, *before, *answers)]
        assert await device.stores.discover() is not None
        new_ref = (await device.stores.info(2)).ref
        assert new_ref is not None
        await upload(new_ref)
        assert len(renewed) == 1
    assert _starts(ble) == 1


@pytest.mark.parametrize("age", [900, 2800])
async def test_discovery_and_upload_leave_a_usable_session_alone(age: int) -> None:
    device, ble = _setup(*_UPLOAD)
    async with device:
        device._channel.session = Sec2Session(_KEY_H2D, _KEY_D2H, established_at=time.monotonic())
        renewed = _renewable(device._channel, age)
        assert await device.stores.discover() is not None
        ref = (await device.stores.info(2)).ref
        assert ref is not None
        await device.stores.write(ref, 1, _FRAME)
    assert not renewed
    assert _starts(ble) == 1


@pytest.mark.parametrize(("timeout_s", "age"), [(300, 5), (300, 100), (60, 5)])
async def test_upload_longer_than_any_session_is_attempted_without_renewing(timeout_s: int, age: int) -> None:
    device, ble = _setup(*_UPLOAD)
    async with device:
        ref = await _ref(device)
        renewed = _renewable(device._channel, age, timeout_s=timeout_s)
        await device.stores.write(ref, 1, _FRAME)
    assert not renewed
    assert _starts(ble) == 1


@pytest.mark.parametrize(("timeout_s", "age"), [(300, 269), (60, 53)])
async def test_short_session_is_renewed_when_start_itself_would_not_fit(timeout_s: int, age: int) -> None:
    # Too short for the full estimate at any age. 1 s before the renewal boundary, not even START fits.
    device, ble = _setup(*_BEFORE_START)
    async with device:
        ref = await _ref(device)
        renewed = _renewable(device._channel, age, timeout_s=timeout_s)
        with pytest.raises(StoreDiscoveryRequiredError, match="was renewed. Nothing was stored"):
            await device.stores.write(ref, 1, _FRAME)
        assert len(renewed) == 1 and ble.is_connected
        assert _starts(ble) == 0

        ble.write_command.reset_mock()
        ble.read_response.side_effect = [_IDENT, *_sealed(_DIRECTORY, _info(), *_UPLOAD)]
        assert await device.stores.discover() is not None
        new_ref = (await device.stores.info(2)).ref
        assert new_ref is not None
        await device.stores.write(new_ref, 1, _FRAME)
        assert len(renewed) == 1
    assert _starts(ble) == 1


@pytest.mark.parametrize(("timeout_s", "age"), [(60, 40), (90, 65)])
async def test_slow_rediscovery_does_not_renew_a_short_session_again(timeout_s: int, age: int) -> None:
    device, ble = _setup(*_BEFORE_START)
    async with device:
        ref = await _ref(device)
        renewed = _renewable(device._channel, age, timeout_s=timeout_s)
        with pytest.raises(StoreDiscoveryRequiredError):
            await device.stores.write(ref, 1, _FRAME)

        for uploads in (1, 2):
            # The first upload is attempted late in the renewed session. Once it has started, the next may renew.
            ble.write_command.reset_mock()
            ble.read_response.side_effect = [_IDENT, *_sealed(_DIRECTORY, _info(), *_UPLOAD, *_BEFORE_START)]
            assert await device.stores.discover() is not None
            new_ref = (await device.stores.info(2)).ref
            assert new_ref is not None
            device._channel.session.established_at = time.monotonic() - age
            await device.stores.write(new_ref, 1, _FRAME)
            assert len(renewed) == uploads
            assert _starts(ble) == 1
            with pytest.raises(StoreDiscoveryRequiredError):
                await device.stores.write(new_ref, 1, _FRAME)
            assert len(renewed) == uploads + 1
            assert _starts(ble) == 1


async def test_session_that_cannot_be_renewed_still_uploads() -> None:
    device, ble = _setup(*_UPLOAD)
    async with device:
        ref = await _ref(device)
        device._channel.session.established_at -= _LATE
        await device.stores.write(ref, 1, _FRAME)
    assert _starts(ble) == 1


@pytest.mark.parametrize("compressed", [False, True])
async def test_estimate_uses_the_wire_payload_chunk_size_and_start_allowance(named, monkeypatch, compressed) -> None:
    frames, _, before, answers = named
    info = _info(flags=_FLAGS | StoreFlag.WRITE_NAMED, stride=47 * 4096)
    device, ble = _setup(info, *before[1:], *answers, info=info)
    calls = []

    def estimate(*args, **kwargs) -> float:
        calls.append((*args, kwargs))
        return upload_seconds(*args, **kwargs)

    monkeypatch.setattr(qualified_upload, "upload_seconds", estimate)
    async with device:
        await device.stores.write_named(await _ref(device), 1, frames, compressed=compressed, **_MODE)
    wire = sum(len(command) - 2 for command in _commands(ble) if command[:2] == _H("00 71"))
    assert (wire == len(frames)) is not compressed
    assert calls == [(wire, 154, pytest.approx(38.8), {"later_erase_bytes": 2 * 47 * 4096})]


class PlainLegacySession(LegacySession):
    """A 2.x session without its encryption, so that the fake transport can answer it."""

    def seal(self, frame: bytes) -> bytes:
        return frame

    def is_sealed(self, raw: bytes) -> bool:
        return True

    def open(self, raw: bytes) -> bytes:
        return raw


async def test_late_upload_renews_a_legacy_session(monkeypatch) -> None:
    device, ble = _setup()
    ble.read_response.side_effect = [_IDENT, _DIRECTORY, _info(), _H("FF 58 01 05"), *_BEFORE_START]
    async with device:
        channel = device._channel
        channel._reauth_key = bytes(16)
        monkeypatch.setattr(channel, "_session_timeout", lambda: 3600)
        channel.session = PlainLegacySession(bytes(16), bytes(8), established_at=time.monotonic() - _LATE)
        keys: list[bytes] = []

        async def authenticate(key: bytes) -> None:
            keys.append(key)
            channel.session = PlainLegacySession(bytes(16), bytes(8), established_at=time.monotonic())

        monkeypatch.setattr(channel, "authenticate", authenticate)
        await device.stores.discover()
        ref = (await device.stores.info(2)).ref
        assert ref is not None
        with pytest.raises(StoreDiscoveryRequiredError, match="was renewed"):
            await device.stores.write(ref, 1, _FRAME)
        assert keys == [bytes(16)] and ble.is_connected
    assert not any(call.args[0][:3] == _H("00 58 08") for call in ble.write_command.await_args_list)
