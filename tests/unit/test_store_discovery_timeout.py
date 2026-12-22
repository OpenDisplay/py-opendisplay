"""Store discovery on a display that does not answer READ_IDENT in time."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest
from test_qualified_stores import _H, _IDENT, _IDENT_REQUEST, _INVENTORY, _device

from opendisplay import OpenDisplayTimeoutError, redraw
from opendisplay.transport import BLEConnection


class _QueueLink(BLEConnection):
    """The real notification queue and timeouts, with ``peer(frame)`` giving (delay, reply)."""

    def __init__(self, peer) -> None:
        super().__init__("AA:BB:CC:DD:EE:FF")
        self._peer = peer

    async def connect(self) -> None:
        self._client = SimpleNamespace(mtu_size=247, is_connected=True)

    async def disconnect(self) -> None:
        self._client = None

    async def write_command(self, data: bytes, response: bool = True, drain_stale: bool = True) -> None:
        delay, reply = self._peer(data)
        asyncio.get_running_loop().call_later(delay, self._notification_queue.put_nowait, reply)


async def test_silence_is_not_reported_as_no_qualified_stores(fake_transport) -> None:
    fake = fake_transport([OpenDisplayTimeoutError])
    async with _device(fake) as dev:
        with pytest.raises(OpenDisplayTimeoutError, match="Try discovery again"):
            await dev.stores.discover()
        assert fake.is_connected
    assert fake.written == [_IDENT_REQUEST]


@pytest.mark.parametrize("major", [2, 3])
async def test_silence_means_no_stores_only_on_firmware_that_can_lack_ident(fake_transport, major) -> None:
    fake = fake_transport([_H("00 43") + bytes([major, 0, 40]) + b"0" * 40, OpenDisplayTimeoutError])
    async with _device(fake) as dev:
        await dev.read_firmware_version()
        if major == 2:
            assert await dev.stores.discover() is None
        else:
            with pytest.raises(OpenDisplayTimeoutError):
                await dev.stores.discover()


async def test_discovery_waits_out_the_redraw_after_a_config_write() -> None:
    delay = 0.0
    link = _QueueLink(lambda frame: (delay, _IDENT if frame == _IDENT_REQUEST else _INVENTORY))
    async with _device(link) as dev:
        dev.TIMEOUT_IDENT = 0.05
        await dev.read_ident()
        delay = 0.2
        redraw.mark_redrawing(*dev._redraw_keys())
        directory = await dev.stores.discover()
    assert directory is not None and directory.ids == (7,)
