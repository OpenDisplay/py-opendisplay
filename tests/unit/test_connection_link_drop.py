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


async def test_redraw_wait_reads_only_from_original_link(monkeypatch):
    client = _dropped_client()
    client.is_connected = True
    conn = _with_client(client)

    def delayed(*keys):
        conn._notification_queue.put_nowait(b"redrawn")
        return 1

    monkeypatch.setattr(connection_module.redraw, "remaining", delayed)
    assert await conn.read_response(0.001) == b"redrawn"


def _subscribing_client(subscribing: asyncio.Event | None = None) -> MagicMock:
    """A connected client; with ``subscribing``, start_notify sets it and never returns."""
    client = _dropped_client()
    client.is_connected = True
    client.clear_cache = AsyncMock()
    client.services.get_service.return_value.get_characteristic.return_value.properties = []

    async def start(char, callback):
        if subscribing is not None:
            subscribing.set()
            await asyncio.Event().wait()

    async def close():
        client.is_connected = False

    client.start_notify = AsyncMock(side_effect=start)
    client.disconnect.side_effect = close
    return client


def _establishes(monkeypatch: pytest.MonkeyPatch, *clients: object) -> AsyncMock:
    establish = AsyncMock(side_effect=clients)
    monkeypatch.setattr(connection_module, "establish_connection", establish)
    return establish


@pytest.mark.parametrize("entry", ["transport", "legacy", "device"])
async def test_connect_timed_out_in_start_notify_closes_the_client(monkeypatch, entry):
    """No __aexit__ runs for a cancelled __aenter__, so connect() itself must close the link."""
    import opendisplay

    client = _subscribing_client(asyncio.Event())
    _establishes(monkeypatch, client)
    ble_device = MagicMock()
    link = {
        "transport": lambda: BLEConnection("AA:BB:CC:DD:EE:FF", ble_device=ble_device),
        "legacy": lambda: opendisplay.OpenDisplayDevice("AA:BB:CC:DD:EE:FF", ble_device=ble_device),
        "device": lambda: opendisplay.connect("AA:BB:CC:DD:EE:FF", ble_device=ble_device),
    }[entry]()

    with pytest.raises(TimeoutError):
        async with asyncio.timeout(0.05):
            async with link:
                pytest.fail("connected")
    await connection_module.drain_disconnects(1)

    client.start_notify.assert_awaited_once()
    client.disconnect.assert_awaited_once()


async def test_cancelled_connect_does_not_wait_for_the_close_or_touch_the_next_link(monkeypatch):
    """The close outlives the caller, and reports once; a reconnect meanwhile keeps its own link."""
    subscribing, release = asyncio.Event(), asyncio.Event()
    client, replacement = _subscribing_client(subscribing), _subscribing_client()

    async def stop(char):
        await release.wait()

    client.stop_notify.side_effect = stop
    _establishes(monkeypatch, client, replacement)
    notify = MagicMock()
    conn = BLEConnection("AA:BB:CC:DD:EE:FF", ble_device=MagicMock(), disconnected_callback=notify)
    task = asyncio.create_task(conn.connect())
    await asyncio.wait_for(subscribing.wait(), 1)

    task.cancel()
    done, _ = await asyncio.wait([task], timeout=0.5)
    assert task in done and task.cancelled()
    assert not conn.is_connected
    notify.assert_called_once_with()

    await conn.connect()
    release.set()
    await connection_module.drain_disconnects(1)
    conn._on_disconnect(client)  # the platform's late report of the old link

    client.disconnect.assert_awaited_once()
    replacement.disconnect.assert_not_awaited()
    assert conn._client is replacement and conn.is_connected
    notify.assert_called_once_with()


async def test_second_cancellation_still_closes_the_client(monkeypatch):
    subscribing = asyncio.Event()
    client = _subscribing_client(subscribing)
    _establishes(monkeypatch, client)
    conn = BLEConnection("AA:BB:CC:DD:EE:FF", ble_device=MagicMock())
    task = asyncio.create_task(conn.connect())
    await asyncio.wait_for(subscribing.wait(), 1)

    task.cancel()
    while conn.is_connected and not task.done():  # until connect() has handed the client to the background close
        await asyncio.sleep(0)
        task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    await connection_module.drain_disconnects(1)

    client.disconnect.assert_awaited_once()


def test_loop_shutdown_after_cancelled_connect_still_closes_the_client(monkeypatch):
    """asyncio.run() cancels the background close; the disconnect still goes out."""
    client = _subscribing_client(asyncio.Event())

    async def stalled(char):
        await asyncio.Event().wait()

    client.stop_notify.side_effect = stalled
    _establishes(monkeypatch, client)

    async def run():
        async with asyncio.timeout(0.05):
            await BLEConnection("AA:BB:CC:DD:EE:FF", ble_device=MagicMock()).connect()

    with pytest.raises(TimeoutError):
        asyncio.run(run())

    client.disconnect.assert_awaited_once()


async def test_cancelled_retry_closes_each_client_once(monkeypatch):
    """Cancelled on the second try: the stale-cache client was already dropped, the new one is not."""
    subscribing = asyncio.Event()
    stale, client = _subscribing_client(), _subscribing_client(subscribing)
    stale.start_notify.side_effect = RuntimeError("Invalid handle")
    _establishes(monkeypatch, stale, client)
    task = asyncio.create_task(BLEConnection("AA:BB:CC:DD:EE:FF", ble_device=MagicMock()).connect())
    await asyncio.wait_for(subscribing.wait(), 1)

    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    await connection_module.drain_disconnects(1)

    stale.disconnect.assert_awaited_once()
    client.disconnect.assert_awaited_once()


async def test_cancelled_before_a_client_exists_has_nothing_to_close(monkeypatch):
    """Until establish_connection returns, bleak owns the client and cleans it up."""

    async def connecting(**kwargs):
        await asyncio.Event().wait()

    monkeypatch.setattr(connection_module, "establish_connection", connecting)
    notify = MagicMock()
    conn = BLEConnection("AA:BB:CC:DD:EE:FF", ble_device=MagicMock(), disconnected_callback=notify)

    with pytest.raises(TimeoutError):
        async with asyncio.timeout(0.05):
            await conn.connect()

    assert conn._client is None
    notify.assert_not_called()


@pytest.mark.parametrize("error", ["Invalid handle", "disconnected"])
async def test_failed_connect_leaves_no_client(monkeypatch, error):
    """An ordinary failure, retried (stale cache) or not, closes every client it opened."""
    from opendisplay.exceptions import BLEConnectionError

    clients = [_subscribing_client() for _ in range(3)]
    for client in clients:
        client.start_notify.side_effect = RuntimeError(error)
    establish = _establishes(monkeypatch, *clients)
    conn = BLEConnection("AA:BB:CC:DD:EE:FF", ble_device=MagicMock())

    with pytest.raises(BLEConnectionError):
        await conn.connect()

    assert establish.await_count == (3 if error == "Invalid handle" else 1)
    for client in clients[: establish.await_count]:
        client.disconnect.assert_awaited_once()
    assert conn._client is None
