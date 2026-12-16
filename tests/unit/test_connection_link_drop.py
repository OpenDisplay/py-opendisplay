"""disconnect() after the peripheral dropped the link (Home_Assistant_Integration#187)."""

from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock, MagicMock

import pytest

from opendisplay.transport import connection as connection_module
from opendisplay.transport.connection import BLEConnection, disconnect_link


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


def test_shutdown_during_stop_notify_still_disconnects_original_link():
    client = _dropped_client()
    client.is_connected = True
    conn = _with_client(client)
    replacement = _dropped_client()

    async def stalled(char):
        await asyncio.Event().wait()

    async def run():
        client.stop_notify.side_effect = stalled
        await disconnect_link(conn, 0)
        client.stop_notify.assert_awaited_once()
        assert conn._client is None
        conn._client = replacement

    asyncio.run(run())
    client.disconnect.assert_awaited_once()
    replacement.disconnect.assert_not_awaited()
    assert conn._client is replacement


def test_cli_drains_both_teardown_steps(monkeypatch):
    from opendisplay import cli_common

    monkeypatch.setattr(connection_module, "DROPPED_CLIENT_CLOSE_TIMEOUT", 0.1)
    monkeypatch.setattr(cli_common, "DROPPED_CLIENT_CLOSE_TIMEOUT", 0.1)
    client = _dropped_client()
    client.is_connected = True

    async def stall(char):
        await asyncio.Event().wait()

    async def disconnect():
        await asyncio.sleep(0.02)
        client.is_connected = False

    client.stop_notify.side_effect = stall
    client.disconnect.side_effect = disconnect
    cli_common._run(disconnect_link(_with_client(client), 0))
    client.stop_notify.assert_awaited_once()
    client.disconnect.assert_awaited_once()
    assert not client.is_connected


@pytest.mark.parametrize("phase", ["cache", "stop", "disconnect"])
async def test_cancel_cache_retry_keeps_original_cleanup(monkeypatch, phase):
    import opendisplay
    from opendisplay.sec2.claim import claim_time

    started = asyncio.Event()
    release = asyncio.Event()
    closed = asyncio.Event()
    client = _dropped_client()
    client.is_connected = True
    client.start_notify = AsyncMock(side_effect=RuntimeError("Invalid handle"))
    client.services.get_service.return_value.get_characteristic.return_value.properties = []
    conn = BLEConnection("AA:BB:CC:DD:EE:FF", ble_device=MagicMock())
    establish = AsyncMock(return_value=client)
    monkeypatch.setattr(connection_module, "establish_connection", establish)

    async def clear():
        if phase == "cache":
            started.set()
            await asyncio.Event().wait()
        raise RuntimeError("proxy unavailable")

    async def stop(char):
        if phase == "stop":
            started.set()
        if phase != "disconnect":
            await release.wait()

    async def close():
        if phase == "disconnect":
            started.set()
        await release.wait()
        closed.set()

    client.clear_cache = AsyncMock(side_effect=clear)
    client.stop_notify.side_effect = stop
    client.disconnect.side_effect = close
    selection = opendisplay.connect(transport=conn, claim_selected_at=claim_time())
    task = asyncio.create_task(selection.__aenter__())
    try:
        await asyncio.wait_for(started.wait(), 1)
        task.cancel()
        done, _ = await asyncio.wait([task], timeout=0.5)
        assert task in done and task.cancelled()
        assert not closed.is_set() and conn._client is None
    finally:
        release.set()
        await asyncio.gather(task, return_exceptions=True)
    await asyncio.wait_for(closed.wait(), 1)
    client.stop_notify.assert_awaited_once()
    client.disconnect.assert_awaited_once()
    establish.assert_awaited_once()


@pytest.mark.parametrize("remote", [False, True])
async def test_owner_notified_once_per_link(monkeypatch, remote):
    notify = MagicMock()
    conn = BLEConnection("AA:BB:CC:DD:EE:FF", ble_device=MagicMock(), disconnected_callback=notify)
    clients = [_dropped_client(), _dropped_client()]
    for client in clients:
        client.is_connected = True
        client.start_notify = AsyncMock()
        client.services.get_service.return_value.get_characteristic.return_value.properties = []
    monkeypatch.setattr(connection_module, "establish_connection", AsyncMock(side_effect=clients))
    for i, client in enumerate(clients, 1):
        await conn.connect()
        receive = client.start_notify.await_args.args[1]
        receive(None, bytearray(b"current"))
        assert await conn.read_response(0) == b"current"
        if remote:
            client.is_connected = False
            conn._on_disconnect(client)
        await conn.disconnect()
        assert notify.call_count == i
        conn._on_disconnect(client)
        receive(None, bytearray(b"late"))
        assert notify.call_count == i and conn._notification_queue.empty()


@pytest.mark.parametrize("claim", [False, True])
async def test_backend_mtu_alone_does_not_qualify(claim):
    from opendisplay.sec2.errors import Sec2Error
    from opendisplay.sec2.session import require_capacity

    client = _dropped_client()
    client.is_connected = True
    client.mtu_size = 247
    with pytest.raises(Sec2Error, match="capacity"):
        await require_capacity(_with_client(client), claim=claim)


async def test_redraw_wait_reads_only_from_original_link(monkeypatch):
    client = _dropped_client()
    client.is_connected = True
    conn = _with_client(client)

    def delayed(*keys):
        conn._notification_queue.put_nowait(b"redrawn")
        return 1

    monkeypatch.setattr(connection_module.redraw, "remaining", delayed)
    assert await conn.read_response(0.001) == b"redrawn"
