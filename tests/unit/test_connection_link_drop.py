"""disconnect() after the peripheral dropped the link (Home_Assistant_Integration#187)."""

from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock, MagicMock

import pytest

from opendisplay.transport import connection as connection_module
from opendisplay.transport.connection import BLEConnection


def _dropped_client() -> MagicMock:
    client = MagicMock()
    client.is_connected = False
    client.disconnect = AsyncMock()
    client.stop_notify = AsyncMock()
    return client


def _with_client(client: object) -> BLEConnection:
    conn = BLEConnection("AA:BB:CC:DD:EE:FF")
    conn._client = client  # type: ignore[assignment]
    conn._notification_characteristic = MagicMock()
    return conn


async def test_disconnect_closes_a_client_whose_link_already_dropped() -> None:
    client = _dropped_client()
    conn = _with_client(client)
    conn._on_disconnect(client)

    await conn.disconnect()

    client.disconnect.assert_awaited_once()
    client.stop_notify.assert_not_awaited()  # nothing to stop on a dead link
    assert conn._client is None


async def test_second_disconnect_does_not_close_twice() -> None:
    client = _dropped_client()
    conn = _with_client(client)

    await conn.disconnect()
    await conn.disconnect()

    client.disconnect.assert_awaited_once()


async def test_closing_a_dropped_client_is_bounded_and_never_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(connection_module, "DROPPED_CLIENT_CLOSE_TIMEOUT", 0.05)
    client = _dropped_client()

    async def hang() -> None:
        await asyncio.sleep(10)

    client.disconnect.side_effect = hang
    conn = _with_client(client)

    await asyncio.wait_for(conn.disconnect(), 1.0)

    assert conn._client is None


@pytest.mark.parametrize("local", [True, False])
async def test_disconnect_wakes_original_reader(local):
    from opendisplay.exceptions import BLEConnectionError

    client = _dropped_client()
    client.is_connected = True
    conn = _with_client(client)
    read = asyncio.create_task(conn.read_response(timeout=180))
    await asyncio.sleep(0)
    if local:
        await conn.disconnect()
    else:
        client.is_connected = False
        conn._on_disconnect(client)
    conn._client = MagicMock()
    conn._notification_queue.put_nowait(b"current")
    with pytest.raises(BLEConnectionError):
        await asyncio.wait_for(read, 1)
    assert await conn.read_response(0) == b"current"


async def test_stale_client_cannot_flush_or_retire_new_reader():
    conn = _with_client(MagicMock())
    dropped = MagicMock()
    conn._disconnected_callback = dropped
    read = asyncio.create_task(conn.read_response(timeout=180))
    await asyncio.sleep(0)
    conn._notification_queue.put_nowait(b"current")
    conn._on_disconnect(_dropped_client())
    assert await asyncio.wait_for(read, 1) == b"current"
    dropped.assert_not_called()
