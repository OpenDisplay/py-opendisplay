"""BLE connection management."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import sys
from collections.abc import Callable
from typing import TYPE_CHECKING, Any

from bleak import BleakClient, BleakScanner
from bleak_retry_connector import BleakClientWithServiceCache, establish_connection

from .. import redraw
from ..exceptions import BLEConnectionError, BLETimeoutError
from ..protocol import CHARACTERISTIC_UUID, SERVICE_UUID
from ..protocol.responses import describe_command_code

if TYPE_CHECKING:
    from bleak.backends.characteristic import BleakGATTCharacteristic
    from bleak.backends.device import BLEDevice

    from .base import Transport

_LOGGER = logging.getLogger(__name__)

# Bounded number of clear-cache-and-rediscover retries on a stale-GATT-cache
# failure: 1 initial attempt + up to MAX_CACHE_RETRIES retries. Kept small so a
# genuinely broken link drops instead of looping.
MAX_CACHE_RETRIES = 2

# Bound each teardown step even when the backend never confirms a dropped link.
DROPPED_CLIENT_CLOSE_TIMEOUT = 2.0
# Closing a live link takes longer: BlueZ alone holds it about 2 s, a proxy adds its
# round trip, and giving up early leaves the display connected. Bleak waits 10 s itself.
LIVE_CLIENT_CLOSE_TIMEOUT = 10.0


_disconnects: set[asyncio.Task[None]] = set()


async def disconnect_link(transport: Transport, remaining: float | None) -> None:
    """Keep the original disconnect alive after the foreground budget expires."""
    identity = getattr(transport, "link_identity", transport)

    async def close() -> None:
        if identity == getattr(transport, "link_identity", transport):
            with contextlib.suppress(Exception):
                await transport.disconnect()

    task = asyncio.create_task(close())
    _disconnects.add(task)
    task.add_done_callback(_disconnects.discard)
    await asyncio.wait((task,), timeout=remaining)


async def drain_disconnects(timeout: float) -> None:
    """Give pending disconnects on this loop a chance to finish before CLI shutdown."""
    pending = [task for task in _disconnects.copy() if task.get_loop() is asyncio.get_running_loop()]
    if pending:
        await asyncio.wait(pending, timeout=timeout)


def bleak_client_kwargs() -> dict[str, Any]:
    """Platform options for every ``BleakClient`` the library creates.

    On Windows, WinRT may answer service discovery from its own GATT cache. With a
    cached table a connect can return before the link is usable: the first GATT
    operation (the notify subscription) is then cancelled and surfaces as
    ``BleakError("disconnected")``, and a connect that times out can leave a link
    Windows keeps up but the application no longer owns, so the display stops
    advertising. Reading the services from the device every time avoids both.

    Empty elsewhere: BlueZ and CoreBluetooth ignore ``winrt``, and wrapped client
    classes (Home Assistant, ESPHome proxies) are not handed an option they never use.
    """
    if sys.platform == "win32":
        return {"winrt": {"use_cached_services": False}}
    return {}


class BLEConnection:
    """Manages BLE connection to OpenDisplay device.

    Features:
    - Automatic retry logic with bleak-retry-connector
    - Service caching for faster reconnections
    - Context manager for automatic cleanup
    - Notification queue for response handling

    Satisfies the :class:`~opendisplay.transport.base.Transport` interface.
    """

    #: Application payload ceiling per frame — the HA native GATT write ceiling.
    max_frame: int = 244

    def __init__(
        self,
        mac_address: str,
        ble_device: BLEDevice | None = None,
        timeout: float = 10.0,
        max_attempts: int = 4,
        use_services_cache: bool = True,
        disconnected_callback: Callable[[], None] | None = None,
    ):
        """Initialize BLE connection manager.

        Args:
            mac_address: Device MAC address
            ble_device: Optional BLEDevice from Home Assistant bluetooth integration
            timeout: Connection timeout in seconds (default: 10)
            max_attempts: Maximum connection attempts for bleak-retry-connector (default: 4)
            use_services_cache: Enable GATT service caching for faster reconnections (default: True)
            disconnected_callback: Optional callback invoked when the link drops
                (either an unexpected disconnect or a graceful one).
        """
        self.mac_address = mac_address
        self.ble_device = ble_device
        self.timeout = timeout
        self.max_attempts = max_attempts
        self.use_services_cache = use_services_cache
        self._disconnected_callback = disconnected_callback
        self._disconnect_notified = False

        self._client: BleakClient | None = None
        self._notification_queue: asyncio.Queue[bytes] = asyncio.Queue()
        #: Identities of this display in ``opendisplay.redraw``; a read waits out a noted redraw.
        self.redraw_keys: tuple[str, ...] = (mac_address,) if mac_address else ()
        self._notification_characteristic: BleakGATTCharacteristic | None = None
        # Whether the command characteristic advertises Write Without Response.
        # Set during notification setup; used to safely enable/disable WNR writes.
        self._write_no_response_supported: bool = False
        self.device_name: str | None = None

    async def __aenter__(self) -> BLEConnection:
        """Connect to device (context manager entry)."""
        await self.connect()
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: object,
    ) -> None:
        """Disconnect from device (context manager exit)."""
        await self.disconnect()

    async def get_att_mtu(self) -> int | None:
        """Return the negotiated ATT MTU, or None if it is unknown."""
        client = self._client
        if client is None or not client.is_connected:
            raise BLEConnectionError("Device not connected")
        # BlueZ reports the default MTU until its backend explicitly reads the negotiated value.
        backend = getattr(client, "_backend", None)
        if (
            backend is not None
            and type(backend).__name__ == "BleakClientBlueZDBus"
            and getattr(backend, "_mtu_size", None) is None
        ):
            if not hasattr(backend, "_acquire_mtu"):
                return None
            await backend._acquire_mtu()  # pylint: disable=protected-access
        return client.mtu_size

    async def connect(self) -> None:
        """Establish BLE connection to device.

        Uses bleak-retry-connector for automatic retry logic and service caching.

        Raises:
            BLEConnectionError: If connection fails
            BLETimeoutError: If connection times out

        However it fails, cancellation included, the client it opened is closed.
        """
        if self._client and self._client.is_connected:
            return  # Already connected

        # A stale Bluetooth-proxy GATT cache can make a connection fail even though
        # the device is present: the proxy serves a cached GATT layout whose handles
        # no longer match the device (e.g. the expected service appears missing, or a
        # CCCD write during notify setup hits an ATT "Invalid handle"). Recover by
        # clearing the proxy cache and rediscovering with use_services_cache=False.
        # This is bounded (MAX_CACHE_RETRIES) so a genuinely broken link drops the
        # connection and raises instead of looping forever.
        last_error: Exception | None = None
        for attempt in range(MAX_CACHE_RETRIES + 1):
            use_cache = self.use_services_cache and attempt == 0
            try:
                await self._attempt_connect(use_services_cache=use_cache)
                return
            except asyncio.TimeoutError as e:
                await self._clear_cache_and_drop()
                raise BLETimeoutError(f"Connection timeout after {self.timeout}s") from e
            except Exception as e:  # noqa: BLE001 - classified below
                last_error = e
                if not self._is_stale_cache_error(e):
                    # Not a cache problem (e.g. device not found during scan) — drop
                    # the half-open link and fail fast; retrying won't help.
                    await self._clear_cache_and_drop()
                    raise BLEConnectionError(f"Failed to connect: {e}") from e
                _LOGGER.debug(
                    "Connect to %s failed (%s); clearing GATT cache and retrying (attempt %d/%d)",
                    self.mac_address,
                    e,
                    attempt + 1,
                    MAX_CACHE_RETRIES + 1,
                )
                # Clears the proxy cache AND disconnects, so the next iteration
                # rediscovers from scratch and we never keep a stale connection.
                await self._clear_cache_and_drop()
            except BaseException:
                # Cancelled (or worse) with the link up, normally in start_notify: no caller gets
                # an __aexit__ for it, and a leaked link keeps the display from advertising. Close
                # it in the background so a cancelled caller is not kept waiting.
                if self._client is not None:
                    await disconnect_link(self, 0)
                raise

        # Bounded attempts exhausted: the connection was already dropped by
        # _clear_cache_and_drop() above.
        raise BLEConnectionError(
            f"Failed to connect after {MAX_CACHE_RETRIES + 1} attempts (last error: {last_error})"
        ) from last_error

    def _is_stale_cache_error(self, err: Exception) -> bool:
        """Return True for GATT failures a proxy cache-clear + rediscovery can fix.

        Covers a missing expected service AND handle-level mismatches (e.g. an
        ESPHome proxy serving a cached GATT layout whose CCCD handle no longer
        exists on the device -> ATT "Invalid handle" during notify setup).
        Deliberately EXCLUDES a plain "not found during scan", which is a device
        presence problem, not a cache one, and must not trigger cache-clear retries.
        """
        msg = str(err).lower()
        if "not found during scan" in msg:
            return False
        return (
            SERVICE_UUID.lower() in msg
            or "invalid handle" in msg
            or "invalid attribute" in msg
            or "attribute not found" in msg
        )

    async def _attempt_connect(self, *, use_services_cache: bool) -> None:
        """Resolve the device, establish a connection, and set up notifications."""
        _LOGGER.debug(
            "Connecting to %s with bleak-retry-connector (max_attempts=%d, use_services_cache=%s)",
            self.mac_address,
            self.max_attempts,
            use_services_cache,
        )

        # Resolve MAC to BLEDevice if not provided
        if self.ble_device:
            device = self.ble_device
        else:
            # For MAC-only usage, scan for the device
            found_device: BLEDevice | None = await BleakScanner.find_device_by_address(
                self.mac_address, timeout=self.timeout
            )
            if found_device is None:
                raise BLEConnectionError(f"Device {self.mac_address} not found during scan")
            device = found_device

        self.device_name = device.name

        # Establish connection with retry logic
        self._client = await establish_connection(
            client_class=BleakClientWithServiceCache,
            device=device,
            name=device.name or self.mac_address,
            max_attempts=self.max_attempts,
            use_services_cache=use_services_cache,
            timeout=self.timeout,
            disconnected_callback=self._on_disconnect,
            **bleak_client_kwargs(),
        )

        self._disconnect_notified = False
        _LOGGER.debug("Connected to %s", self.mac_address)

        # Start notifications
        await self._setup_notifications()

    async def _clear_cache_and_drop(self) -> None:
        """Clear the proxy GATT cache on the current client, then disconnect it."""
        client = self._client
        if client is None:
            return
        wait = None
        try:
            clear = getattr(client, "clear_cache", None)
            if callable(clear):
                await clear()  # pylint: disable=not-callable
        except asyncio.CancelledError:
            wait = 0
            raise
        except Exception as err:  # noqa: BLE001 - best-effort
            _LOGGER.debug("clear_cache during connect retry failed: %s", err)
        finally:
            if self._client is client:
                # Wait before retrying, but never keep a cancelled selection waiting.
                await disconnect_link(self, wait)

    async def disconnect(self) -> None:
        """Retire this link immediately and close its client even on cancellation."""
        client, char = self._client, self._notification_characteristic
        self._client = self._notification_characteristic = None
        self._retire_notifications("disconnect")
        if client is None:
            return
        self._notify_disconnect()
        # A platform can lose its status handle before we close the client.
        live = None
        try:
            live = client.is_connected
            # Stop the BlueZ watcher first, in case the ACL disconnect fails.
            if char is not None and live:
                async with asyncio.timeout(DROPPED_CLIENT_CLOSE_TIMEOUT):
                    await client.stop_notify(char)
        except asyncio.CancelledError:
            live = None  # Still close, but use the short timeout during loop shutdown.
            raise
        except Exception as err:  # noqa: BLE001 - best-effort
            _LOGGER.debug("Preparing to disconnect failed: %r", err)
        finally:
            # Even a remotely dropped link needs this to close its D-Bus connection.
            # The link can drop while stop_notify is in flight, even when it raises.
            if live and char is not None:
                live = None
                with contextlib.suppress(Exception):
                    live = client.is_connected
            limit = LIVE_CLIENT_CLOSE_TIMEOUT if live else DROPPED_CLIENT_CLOSE_TIMEOUT
            try:
                async with asyncio.timeout(limit):
                    await client.disconnect()
            except TimeoutError:
                _LOGGER.warning(
                    "Disconnecting from %s timed out (limit %g s); %s",
                    self.mac_address,
                    limit,
                    "the link had already dropped" if live is False else "the display may still be connected",
                )
            except Exception as err:  # noqa: BLE001 - best-effort
                _LOGGER.warning("Error during disconnect: %r", err)

    async def clear_cache(self) -> bool:
        """Clear the GATT services cache for this device.

        On an ESPHome Bluetooth proxy this clears the proxy's cached per-MAC
        GATT table so the next connection re-discovers services — needed when
        the device's GATT changes without changing address (e.g. rebooting into
        the Silabs AppLoader for OTA). Requires an active connection; the
        on-device clear only works if the proxy firmware supports it (otherwise
        only the in-memory cache is cleared).

        Returns:
            True if a cache was cleared, False if the backend has no cache
            support (e.g. direct BlueZ on a bleak build without ``clear_cache``)
            or the clear failed (e.g. a Bluetooth proxy that did not answer).

        Raises:
            BLEConnectionError: If not connected.
        """
        if not self._client or not self._client.is_connected:
            raise BLEConnectionError("Not connected")
        # The concrete client (BleakClientWithServiceCache) has clear_cache, but
        # the declared BleakClient type does not — resolve it dynamically.
        clear_cache_fn = getattr(self._client, "clear_cache", None)
        if not callable(clear_cache_fn):
            return False
        # Best effort: the caller clears the cache to help a later connection, so a
        # backend that fails here (a slow ESPHome proxy times out, for one) must not
        # abort what the caller is doing. Guarded by callable() above; pylint can't
        # infer through getattr.
        try:
            return bool(await clear_cache_fn())  # pylint: disable=not-callable
        except Exception as err:  # noqa: BLE001 - best-effort
            _LOGGER.warning("Clearing the GATT cache for %s failed: %s", self.mac_address, err)
            return False

    async def _setup_notifications(self) -> None:
        """Set up BLE notifications for responses.

        Raises:
            BLEConnectionError: If service/characteristic not found
        """
        if not self._client or not self._client.is_connected:
            raise BLEConnectionError("Not connected")

        # Find the service
        services = self._client.services
        service = services.get_service(SERVICE_UUID)
        if not service:
            raise BLEConnectionError(f"Service {SERVICE_UUID} not found")

        # The command characteristic is 0x2446, found by UUID (opendisplay_protocol.h § 11.2(2)):
        # another firmware may put more characteristics in the service, in any order. The error
        # names the UUID, so a proxy's stale GATT cache missing it is cleared and retried.
        characteristic = service.get_characteristic(CHARACTERISTIC_UUID)
        if characteristic is None:
            raise BLEConnectionError(f"Characteristic {CHARACTERISTIC_UUID} not found in service {SERVICE_UUID}")

        self._notification_characteristic = characteristic

        # Record whether the characteristic advertises Write Without Response so
        # writes can opt into it (0x71 data chunks) and gracefully fall back to
        # write-with-response on devices/stacks that don't support it.
        props = getattr(self._notification_characteristic, "properties", []) or []
        self._write_no_response_supported = "write-without-response" in props
        _LOGGER.debug(
            "Command characteristic write-without-response supported: %s",
            self._write_no_response_supported,
        )

        # Start notifications
        client = self._client

        def notify(sender: BleakGATTCharacteristic, data: bytearray) -> None:
            if self._client is client and client.is_connected:
                self._notification_callback(sender, data)

        await client.start_notify(self._notification_characteristic, notify)

        _LOGGER.debug("Notifications started")

    def _on_disconnect(self, _client: BleakClient) -> None:
        """Handle an unexpected or graceful BLE disconnect.

        Notifies the owner (e.g. so it can drop stale encryption session state)
        via the registered ``disconnected_callback``.
        """
        if _client is not self._client:
            return
        _LOGGER.debug("BLE link to %s dropped", self.mac_address)
        # Flush before notifying the owner: this is the only path guaranteed to
        # run on an *unexpected* drop (device reboot, out of range, proxy reset),
        # where disconnect() is never called and leftovers would otherwise ride
        # into the next connect() on this object.
        self._retire_notifications("link drop")
        self._notify_disconnect()

    def _notify_disconnect(self) -> None:
        """Report retirement once even if a platform drop preceded local close."""
        if self._disconnect_notified:
            return
        self._disconnect_notified = True
        if self._disconnected_callback is not None:
            try:
                self._disconnected_callback()
            except Exception:  # noqa: BLE001 - best-effort notification
                _LOGGER.debug("disconnected_callback raised", exc_info=True)

    def _notification_callback(self, _sender: BleakGATTCharacteristic, data: bytearray) -> None:
        """Handle incoming BLE notifications.

        Args:
            sender: Characteristic that sent notification
            data: Notification data
        """
        self._notification_queue.put_nowait(bytes(data))

    @property
    def direct_ble(self) -> bool:
        """The display receives GATT writes over BLE even when a proxy hosts the adapter."""
        return self.is_connected and self._notification_characteristic is not None

    @staticmethod
    def _describe_dropped_frame(frame: bytes) -> str:
        """Describe a discarded frame as ``NAME (0xnnnn) (N B)`` for the drain log.

        The 2-byte command echo leads every frame in the clear — encrypted
        responses carry it ahead of the nonce — so it identifies the leaking
        command on both plaintext and encrypted paths. Never raises: a frame too
        short to carry an echo is reported verbatim rather than dropped silently.
        """
        if len(frame) < 2:
            return f"malformed {frame.hex() or '<empty>'} ({len(frame)} B)"
        return f"{describe_command_code(int.from_bytes(frame[:2], 'big'))} ({len(frame)} B)"

    def drain_notifications(self) -> int:
        """Discard any queued notifications and return how many were dropped.

        The queue has no request/response correlation, so a stale frame — e.g. a
        response that arrived just after its read timed out, or an unsolicited
        firmware frame — would otherwise be returned as the answer to the *next*
        command and desync every subsequent read by one. Draining before writing
        a command clears such leftovers; in healthy stop-and-wait operation the
        queue is already empty here, so this is a no-op.

        Each dropped frame is logged with its command echo. A bare count says a
        desync happened but not why; the echo distinguishes a duplicated response
        (same code as the command just completed) from a frame belonging to an
        entirely different exchange (a cross-connection or pre-subscription leak).
        """
        dropped = self._drain_queue()
        if dropped:
            _LOGGER.warning(
                "Discarded %d stale notification(s) before command: %s",
                len(dropped),
                ", ".join(dropped),
            )
        return len(dropped)

    def _drain_queue(self) -> list[str]:
        """Empty the notification queue, returning a descriptor per dropped frame.

        Synchronous and non-raising so it is safe to call from bleak's disconnect
        callback as well as from the pre-command drain.
        """
        dropped: list[str] = []
        while True:
            try:
                frame = self._notification_queue.get_nowait()
            except asyncio.QueueEmpty:
                return dropped
            dropped.append(self._describe_dropped_frame(frame))

    def _retire_notifications(self, reason: str) -> None:
        """Wake readers of this client without handing them the next client's frames."""
        self._flush_notification_queue(reason)
        self._notification_queue.shutdown(immediate=True)
        self._notification_queue = asyncio.Queue()

    def _flush_notification_queue(self, reason: str) -> int:
        """Discard notifications left over from a link that is gone.

        A frame queued against a dead link can never answer a future command, so
        carrying it across a reconnect would desync the first read on the new
        link — this object is reusable, and ``connect()`` after ``disconnect()``
        keeps the same queue. Called from every disconnect path, including the
        stack-signalled one, so an unexpected drop flushes as thoroughly as a
        graceful teardown.
        """
        flushed = self._drain_queue()
        if flushed:
            _LOGGER.debug(
                "Flushed %d queued notification(s) on %s: %s",
                len(flushed),
                reason,
                ", ".join(flushed),
            )
        return len(flushed)

    async def write_command(self, data: bytes, response: bool = True, drain_stale: bool = True) -> None:
        """Write command to device.

        Args:
            data: Command bytes to write
            response: If True, use a BLE Write Request and wait for the ATT write
                confirmation. If False, use a Write Without Response (Write Command)
                to skip the ATT round-trip — used for bulk 0x71 image-data chunks,
                which are still flow-controlled by the application-layer ACK. Falls
                back to a Write Request if the characteristic does not advertise
                write-without-response.
            drain_stale: If True (default), discard any queued notifications before
                writing so this command's response reads from a clean queue. MUST be
                False for every write during a live PIPE_WRITE stream (0x81 data
                frames AND the 0x82 END): the sliding window keeps ACKs queued ahead
                of the sender, and draining would eat them.

        Raises:
            BLEConnectionError: If not connected or write fails
        """
        if not self._client or not self._client.is_connected:
            raise BLEConnectionError("Not connected")

        if not self._notification_characteristic:
            raise BLEConnectionError("Notifications not set up")

        # Clear any stale/unsolicited frames so this command's response is read
        # from a clean queue (see drain_notifications). Skipped mid-pipe-stream
        # where queued ACKs are expected and must be preserved.
        if drain_stale:
            self.drain_notifications()

        # Only skip the write confirmation when the caller opts out AND the
        # characteristic actually supports it; otherwise keep write-with-response.
        effective_response = response or not self._write_no_response_supported

        try:
            await self._client.write_gatt_char(
                self._notification_characteristic,
                data,
                response=effective_response,
            )
        except Exception as e:
            raise BLEConnectionError(f"Write failed: {e}") from e

    async def read_response(self, timeout: float = 5.0) -> bytes:
        """Read response from notification queue.

        Args:
            timeout: Read timeout in seconds (default: 5)

        Returns:
            Response data from device

        Raises:
            BLETimeoutError: If no response received within timeout
        """
        queue = self._notification_queue
        try:
            response = await self._read_queue(queue, timeout)
        except asyncio.QueueShutDown as exc:
            raise BLEConnectionError("BLE link disconnected") from exc
        if queue is not self._notification_queue:
            raise BLEConnectionError("BLE link changed")
        return response

    async def _read_queue(self, queue: asyncio.Queue[bytes], timeout: float) -> bytes:
        if timeout == 0:
            try:
                return queue.get_nowait()
            except asyncio.QueueEmpty as exc:
                raise BLETimeoutError("No queued notification") from exc
        try:
            try:
                return await asyncio.wait_for(queue.get(), timeout=timeout)
            except asyncio.TimeoutError:
                pending = redraw.remaining(*self.redraw_keys)
                if not pending:
                    raise
                redraw.notify_waiting()  # the display is noted redrawing: its reply comes after the pass
                return await asyncio.wait_for(queue.get(), timeout=pending)
        except asyncio.TimeoutError as e:
            # asyncio.wait_for can cancel queue.get() *after* an item was handed
            # to it, silently dropping that item. Re-check synchronously before
            # giving up so a response delivered during cancellation is not lost.
            try:
                return queue.get_nowait()
            except asyncio.QueueEmpty:
                pass
            raise BLETimeoutError(f"No response received within {timeout}s") from e

    @property
    def link_identity(self) -> object:
        """Identify the BLE client that owns this link."""
        return self._client

    @property
    def is_connected(self) -> bool:
        """Check if currently connected to device."""
        return self._client is not None and self._client.is_connected

    @property
    def supports_write_without_response(self) -> bool:
        """Whether the command characteristic advertises Write Without Response.

        Set during notification setup; used to safely opt 0x71 data chunks into
        unacknowledged writes and fall back otherwise.
        """
        return self._write_no_response_supported
