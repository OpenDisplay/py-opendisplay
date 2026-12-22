"""Store uploads that start late in an owner session's lifetime."""

from __future__ import annotations

import time

import pytest
from test_device_slots import _KEY_D2H, _KEY_H2D
from test_qualified_store_upload import (
    _DATA_END_COMPLETE,
    _DIRECTORY,
    _FRAME,
    _H,
    _IDENT,
    _commands,
    _info,
    _qualified_detail,
    _ref,
    _sealed,
    _setup,
    _start_ack,
)

from opendisplay import StoreDiscoveryRequiredError
from opendisplay.device import stores
from opendisplay.device.channel import LegacySession, SecureChannel
from opendisplay.sec2.session import Sec2Session

_LIFETIME = 300
_UPLOAD = (_info(), _qualified_detail(1), _start_ack(_H("00 70")), *_DATA_END_COMPLETE)
_START = _H("00 58 08")


def _age(channel: SecureChannel, seconds: float) -> None:
    """Make the current session ``seconds`` old in a 300 s lifetime."""
    session = channel.session
    assert session is not None
    if isinstance(session, Sec2Session):
        session.timeout_s = _LIFETIME
    session.established_at = time.monotonic() - seconds


def _renewable(channel: SecureChannel) -> list[Sec2Session]:
    renewed: list[Sec2Session] = []

    async def renew() -> None:
        session = Sec2Session(_KEY_H2D, _KEY_D2H, established_at=time.monotonic(), timeout_s=_LIFETIME)
        channel.session = session
        renewed.append(session)

    channel.renew = renew
    return renewed


def _reseal(ble, *frames: bytes) -> None:
    """Answer discovery and what follows it again."""
    ble.read_response.side_effect = [_IDENT, *_sealed(*frames)]


@pytest.mark.parametrize("named", [False, True])
async def test_late_upload_renews_before_anything_is_sent_and_succeeds_after_discovery(named: bool) -> None:
    device, ble = _setup()
    async with device:
        ref = await _ref(device)
        renewed = _renewable(device._channel)
        _age(device._channel, 269.8)
        sent = ble.write_command.await_count
        with pytest.raises(StoreDiscoveryRequiredError):
            if named:
                await device.stores.write_named(ref, 1, _FRAME, mode=1, passes=3, scheme=1)
            else:
                await device.stores.write(ref, 1, _FRAME)
        assert len(renewed) == 1
        assert ble.write_command.await_count == sent and ble.is_connected

        _reseal(ble, _DIRECTORY, _info(), *_UPLOAD)
        assert await device.stores.discover() is not None
        new_ref = (await device.stores.info(2)).ref
        assert new_ref is not None
        await device.stores.write(new_ref, 1, _FRAME)
        assert len(renewed) == 1


async def test_upload_after_late_discovery_succeeds() -> None:
    device, ble = _setup(*_UPLOAD)
    async with device:
        device._channel.session = Sec2Session(_KEY_H2D, _KEY_D2H)
        renewed = _renewable(device._channel)
        _age(device._channel, 260)
        assert await device.stores.discover() is not None
        ref = (await device.stores.info(2)).ref
        assert ref is not None
        await device.stores.write(ref, 1, _FRAME)
    assert len(renewed) == 1
    assert sum(command[:3] == _START for command in _commands(ble)) == 1


async def test_upload_longer_than_any_session_is_attempted_right_after_discovery(monkeypatch) -> None:
    monkeypatch.setattr(stores, "_UPLOAD_FIXED_S", 10_000.0)
    device, _ = _setup(*_UPLOAD)
    async with device:
        ref = await _ref(device)
        renewed = _renewable(device._channel)
        # The oldest session that discovery keeps, and then some time to inspect the store.
        _age(device._channel, 0.23 * _LIFETIME + 45)
        await device.stores.write(ref, 1, _FRAME)
    assert not renewed


async def test_session_that_cannot_be_renewed_still_uploads() -> None:
    device, _ = _setup(*_UPLOAD)
    async with device:
        ref = await _ref(device)
        _age(device._channel, 260)
        await device.stores.write(ref, 1, _FRAME)


async def test_other_store_operations_keep_the_late_session() -> None:
    device, _ = _setup(_info())
    async with device:
        ref = await _ref(device)
        renewed = _renewable(device._channel)
        _age(device._channel, 260)
        assert (await device.stores.info(2)).ref == ref
    assert not renewed


@pytest.mark.parametrize(
    ("lifetime", "age", "needed", "renews"),
    [
        (300, 200, 60, False),
        (300, 215, 60, True),
        (300, 100, 10_000, False),  # capped at half the lifetime
        (300, 130, 10_000, True),
        (0, 10_000, 10_000, False),  # no timeout
    ],
)
async def test_legacy_session_renews_for_the_time_needed(
    fake_transport, monkeypatch, lifetime, age, needed, renews
) -> None:
    channel = SecureChannel(fake_transport(), reauth_key=bytes(16), session_timeout=lambda: lifetime)
    channel.session = LegacySession(bytes(16), bytes(8), established_at=time.monotonic() - age)
    calls: list[bytes] = []

    async def authenticate(key: bytes) -> None:
        calls.append(key)

    monkeypatch.setattr(channel, "authenticate", authenticate)
    await channel.prepare_session(needed, max_share=0.5)
    assert bool(calls) is renews


async def test_plaintext_connection_has_nothing_to_renew(fake_transport) -> None:
    channel = SecureChannel(fake_transport(), reauth_key=bytes(16), session_timeout=lambda: 300)
    await channel.prepare_session(10_000)
    assert not channel.transport.written
