"""Store discovery on a display that does not answer READ_IDENT in time."""

from __future__ import annotations

import asyncio

import pytest
from queue_link import QueueLink
from test_qualified_stores import _H, _IDENT, _IDENT_REQUEST, _INVENTORY, _LIST, _device

from opendisplay import OpenDisplayConnectionError, OpenDisplayDevice, OpenDisplayTimeoutError, redraw

_VERSION = _H("00 43")


def _firmware(major: int) -> bytes:
    return _VERSION + bytes([major, 0, 40]) + b"0" * 40


@pytest.mark.parametrize("cached", [False, True])
async def test_legacy_silence_leaves_connection_available(fake_transport, cached) -> None:
    fake = fake_transport([_firmware(2), OpenDisplayTimeoutError])
    async with OpenDisplayDevice(transport=fake, auto_interrogate=False) as dev:
        if cached:
            await dev.read_firmware_version()
        assert await dev.stores.discover() is None
        assert fake.is_connected
    assert fake.written == [_VERSION, _IDENT_REQUEST]


@pytest.mark.parametrize("major", [2, 3])
async def test_a_previous_ident_reply_establishes_support_even_on_older_builds(fake_transport, major) -> None:
    fake = fake_transport([_firmware(major), _IDENT, _INVENTORY, OpenDisplayTimeoutError])
    async with OpenDisplayDevice(transport=fake, auto_interrogate=False) as dev:
        directory = await dev.stores.discover()
        assert directory is not None and directory.ids == (7,)
        with pytest.raises(OpenDisplayTimeoutError, match="Reconnect"):
            await dev.stores.discover()
        assert not fake.is_connected
    assert fake.written == [_VERSION, _IDENT_REQUEST, _LIST, _IDENT_REQUEST]


@pytest.mark.parametrize("version_reply", [[], [_firmware(3)]], ids=["version", "ident"])
async def test_missing_expected_reply_requires_reconnection(fake_transport, version_reply) -> None:
    fake = fake_transport([*version_reply, OpenDisplayTimeoutError, _IDENT, _INVENTORY])
    async with OpenDisplayDevice(transport=fake, auto_interrogate=False) as dev:
        with pytest.raises(OpenDisplayTimeoutError, match="Reconnect"):
            await dev.stores.discover()
        assert not fake.is_connected
        with pytest.raises(OpenDisplayConnectionError):
            await dev.stores.discover()
    assert fake.written == ([_VERSION, _IDENT_REQUEST] if version_reply else [_VERSION])


async def test_cancelled_ident_retires_link(fake_transport) -> None:
    fake = fake_transport([asyncio.CancelledError])
    async with _device(fake) as dev:
        with pytest.raises(asyncio.CancelledError):
            await dev.stores.discover()
        assert not fake.is_connected
    assert fake.written == [_IDENT_REQUEST]


@pytest.mark.parametrize("prior_ident", [False, True])
async def test_discovery_waits_out_a_redraw_when_ident_is_expected(prior_ident) -> None:
    replies = {_VERSION: _firmware(3), _IDENT_REQUEST: _IDENT, _LIST: _INVENTORY}
    delay = 0.0
    link = QueueLink(lambda frame: (delay if frame == _IDENT_REQUEST else 0.0, replies[frame]))
    async with OpenDisplayDevice(transport=link, auto_interrogate=False) as dev:
        dev.TIMEOUT_IDENT = 0.05
        if prior_ident:
            await dev.read_ident()
        delay = 0.2
        redraw.mark_redrawing(*dev._redraw_keys(), allowance=2)
        directory = await dev.stores.discover()
    assert directory is not None and directory.ids == (7,)
