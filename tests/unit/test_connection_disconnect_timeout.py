"""How long disconnect() waits for the platform, on a virtual clock."""

from __future__ import annotations

import asyncio
import functools
import logging
from collections.abc import Coroutine
from typing import Any
from unittest.mock import AsyncMock, MagicMock, PropertyMock

import pytest

from opendisplay import cli_common
from opendisplay.transport.connection import BLEConnection, disconnect_link


class _VirtualClockLoop(asyncio.SelectorEventLoop):
    """Skips every wait: the clock jumps to the next timer instead of sleeping."""

    def __init__(self) -> None:
        super().__init__()
        self._now = 0.0
        select = self._selector.select

        def skip(timeout: float | None = None) -> Any:
            if timeout is None:
                raise RuntimeError("Nothing left to wait for")
            self._now += timeout
            return select(0)

        self._selector.select = skip

    def time(self) -> float:
        return self._now


_virtual_run = functools.partial(asyncio.run, loop_factory=_VirtualClockLoop)


def _elapsed(coro: Coroutine[Any, Any, None]) -> float:
    async def run() -> float:
        await coro
        return asyncio.get_running_loop().time()

    return _virtual_run(run())


def _link(*, connected: bool, close: float, stop: float = 0.0) -> tuple[BLEConnection, MagicMock, list[float]]:
    """A link whose client needs ``stop`` and ``close`` seconds; the list gets when a close completed."""
    client, closed = MagicMock(), []
    client.is_connected = connected

    async def stop_notify(_char: object) -> None:
        await asyncio.sleep(stop)

    async def disconnect() -> None:
        await asyncio.sleep(close)
        client.is_connected = False
        closed.append(asyncio.get_running_loop().time())

    client.stop_notify = AsyncMock(side_effect=stop_notify)
    client.disconnect = AsyncMock(side_effect=disconnect)
    conn = BLEConnection("AA:BB:CC:DD:EE:FF")
    conn._client = client
    conn._notification_characteristic = MagicMock()
    return conn, client, closed


def test_unavailable_connection_status_still_closes_client() -> None:
    conn, client, _ = _link(connected=True, close=0)
    type(client).is_connected = PropertyMock(side_effect=OSError("status unavailable"))
    client.disconnect = AsyncMock()

    _virtual_run(conn.disconnect())

    client.stop_notify.assert_not_awaited()
    client.disconnect.assert_awaited_once_with()
    assert not conn.is_connected


@pytest.mark.parametrize("stop", [0.0, 60.0])
def test_slow_close_of_a_live_link_completes(caplog: pytest.LogCaptureFixture, stop: float) -> None:
    """BlueZ and proxies need over 2 s; a cut-off close leaves the display connected."""
    conn, client, closed = _link(connected=True, close=2.3, stop=stop)

    elapsed = _elapsed(conn.disconnect())

    assert closed == [pytest.approx(elapsed)]
    assert elapsed == pytest.approx(min(stop, 2.0) + 2.3)
    assert not client.is_connected
    assert not [r for r in caplog.records if r.levelno >= logging.WARNING]


@pytest.mark.parametrize(
    ("connected", "limit", "state"),
    [(True, 10, "the display may still be connected"), (False, 2, "the link had already dropped")],
)
def test_hanging_close_is_bounded_and_says_so(
    caplog: pytest.LogCaptureFixture, connected: bool, limit: int, state: str
) -> None:
    conn, _, closed = _link(connected=connected, close=60)

    assert _elapsed(conn.disconnect()) == pytest.approx(limit)

    assert not closed
    assert [r.getMessage() for r in caplog.records if r.levelno >= logging.WARNING] == [
        f"Disconnecting from AA:BB:CC:DD:EE:FF timed out (limit {limit} s); {state}"
    ]


@pytest.mark.parametrize("budget", [0, 1.5])
def test_foreground_budget_holds_while_the_close_continues(budget: float) -> None:
    conn, _, closed = _link(connected=True, close=2.3)

    async def run() -> None:
        loop = asyncio.get_running_loop()
        await disconnect_link(conn, budget)
        assert loop.time() == pytest.approx(budget)
        assert not closed
        await asyncio.sleep(5)

    _virtual_run(run())
    assert closed == [pytest.approx(2.3)]


def test_cancelled_stop_notify_keeps_the_short_bound() -> None:
    """asyncio.run() cancels what is left at exit and then waits for it."""
    conn, client, _ = _link(connected=True, close=60, stop=60)

    async def run() -> None:
        task = asyncio.create_task(conn.disconnect())
        await asyncio.sleep(1)
        task.cancel()
        await asyncio.wait([task])
        assert task.cancelled()

    assert _elapsed(run()) == pytest.approx(3)
    client.disconnect.assert_awaited_once()


@pytest.mark.parametrize(("close", "exit_at"), [(2.3, 2.3), (60, 4)])
def test_cli_exit_waits_for_a_slow_close_but_not_for_the_full_limit(
    monkeypatch: pytest.MonkeyPatch, close: float, exit_at: float
) -> None:
    loops: list[_VirtualClockLoop] = []

    def factory() -> _VirtualClockLoop:
        loops.append(_VirtualClockLoop())
        return loops[-1]

    conn, _, closed = _link(connected=True, close=close)
    monkeypatch.setattr(asyncio, "run", functools.partial(asyncio.run, loop_factory=factory))

    cli_common._run(disconnect_link(conn, 0))

    assert loops[0].time() == pytest.approx(exit_at)
    assert bool(closed) is (close < exit_at + 1)
