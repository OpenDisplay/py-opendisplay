"""Scripted BLE link for tests that need real notification timing."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from types import SimpleNamespace

from opendisplay.transport import BLEConnection


class QueueLink(BLEConnection):
    """The real notification queue and timeouts, with ``peer(frame)`` giving (delay, reply)."""

    def __init__(self, peer: Callable[[bytes], tuple[float, bytes]]) -> None:
        super().__init__("AA:BB:CC:DD:EE:FF")
        self._peer = peer

    async def connect(self) -> None:
        self._client = SimpleNamespace(mtu_size=247, is_connected=True)

    async def disconnect(self) -> None:
        self._client = None

    async def write_command(self, data: bytes, response: bool = True, drain_stale: bool = True) -> None:
        delay, reply = self._peer(data)
        asyncio.get_running_loop().call_later(delay, self._notification_queue.put_nowait, reply)
