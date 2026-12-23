"""``install_over_usb()``: an nRF52840's USB install, from the app to the new firmware, unattended.

The release's ``usb-install`` flow (protocol ``adafruit-serial-dfu``) is one or more Nordic DFU
packages applied in order through the Adafruit bootloader's USB serial port. From a 2.x board that
is two: one that erases the SoftDevice, then MCUboot with the 3.x app. Run on OD216205 (Seeed XIAO
nRF52840, stock bootloader 0.9.2) on 2026-12-09, with no hands:

1. A 1200-baud touch on the 2.x app's port: the app resets into the bootloader.
2. The first package. The erase app it carries runs for about 16 s, showing the same USB ids as the
   finished 3.x app, then resets; finding its application area empty, the bootloader stays in
   serial DFU by itself.
3. The second package; the board boots into the new firmware.

The board is followed by its USB serial number, which stays the same in every mode (on OD216205 it
is the device UID that 3.x reports), never by the port name, which may change when it re-enumerates.
The bootloader is recognised as the ids it shows after the touch (or at the start, when the board is
already there), not from a list. Before the next package the board must first leave the bootloader
and then come back, so the erase app's ids are never taken for the finished install.

A 3.x board has no touch: Zephyr's USB serial does not implement it. It reaches the bootloader only
by a double reset, after which ``touch=False`` starts here.

The ports come from the caller (:class:`UsbPorts`): :class:`SerialxPorts` lists and opens local ones;
Home Assistant can hand in its own, including ports on an ESPHome USB serial proxy.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from typing import Any, Final, Protocol

from ..exceptions import OTAError
from .esp_rom import EspChip, EspRom, EspRomError

_LOGGER = logging.getLogger(__name__)

TOUCH_BAUDRATE: Final = 1200
ESP_BAUDRATE: Final = 115200  # the ROM loader's own rate; it never changes it unasked
ESPRESSIF_VID: Final = 0x303A  # the chip's own USB-Serial-JTAG (S3, C3, C6), not a bridge
DFU_BAUDRATE: Final = 115200
DEFAULT_TIMEOUT_S: Final = 90.0
_POLL_S: Final = 0.25

ProgressCallback = Callable[[float], None]
Flash = Callable[[bytes, Any, Any, ProgressCallback], Awaitable[None]]


class UsbInstallError(OTAError):
    """The USB install could not start or did not finish."""


@dataclass(frozen=True)
class UsbPort:
    """A serial port and the USB device behind it, where there is one."""

    device: str  # a path (``/dev/ttyACM0``) or a URL (``esphome-hass://...``): what ``open`` takes
    vid: int | None
    pid: int | None
    serial_number: str | None

    @property
    def ids(self) -> tuple[int | None, int | None]:
        """The USB vendor and product id."""
        return (self.vid, self.pid)


class SerialWriter(Protocol):
    """The writing half of an open port (``asyncio.StreamWriter`` fits)."""

    def write(self, data: bytes) -> None:
        """Queue ``data`` for sending."""

    async def drain(self) -> None:
        """Wait until the queued data has gone out."""

    def close(self) -> None:
        """Close the port."""

    async def wait_closed(self) -> None:
        """Wait until the port is closed."""


class UsbPorts(Protocol):
    """Where the install finds and opens ports."""

    async def list_ports(self) -> Sequence[UsbPort]:
        """Every serial port there is now."""
        ...

    async def open(self, device: str, baudrate: int) -> tuple[Any, SerialWriter]:
        """Open ``device`` at ``baudrate``; return its reader and writer."""
        ...


class SerialxPorts:
    """Local serial ports, through serialx (the ``usb`` extra)."""

    async def list_ports(self) -> Sequence[UsbPort]:
        """Every local serial port."""
        serialx = _import_serialx()
        found = await asyncio.to_thread(serialx.list_serial_ports)
        return [UsbPort(device=p.device, vid=p.vid, pid=p.pid, serial_number=p.serial_number) for p in found]

    async def open(self, device: str, baudrate: int) -> tuple[Any, SerialWriter]:
        """Open a local port."""
        serialx = _import_serialx()
        reader, writer = await serialx.open_serial_connection(device, baudrate=baudrate)
        return reader, writer


def _import_serialx() -> Any:
    try:
        import serialx  # pylint: disable=import-outside-toplevel
    except ImportError as exc:
        raise UsbInstallError("serialx is required for a USB install; install opendisplay[usb]") from exc
    return serialx


_PROXY_SCHEMES: Final = ("esphome://", "esphome-hass://")
# An ESPHome USB serial proxy passes about 256 bytes per write and drops the rest ("Output pool
# full"); a 64-byte DFU data packet stays under that even fully SLIP-escaped. 64 also divides the
# 4 KiB flash page like the default 512: with 112 the Adafruit bootloader (0.9.2 on a XIAO) took
# every packet but did not activate the image.
_PROXY_DFU_CHUNK: Final = 64
_DFU_CHUNK: Final = 512
# The ESP32 ROM loader's flash data frame is SLIP(8-byte header, 16-byte block header, block): 96
# keeps it under the proxy's 256 bytes even fully escaped (2 + 2 * (24 + 96) = 242).
_PROXY_ESP_BLOCK: Final = 96


def _import_nrf_ota() -> tuple[Any, Any, type[Exception]]:
    """nrf-ota, its zip parser and its error."""
    try:
        # pylint: disable=import-outside-toplevel
        import nrf_ota
        from nrf_ota import _zip
        from nrf_ota._const import DFUError
    except ImportError as exc:
        raise UsbInstallError("nrf-ota 0.6.0 or later is required for a USB install; install opendisplay[usb]") from exc
    return nrf_ota, _zip, DFUError


async def _flash_with_nrf_ota(
    package: bytes, reader: Any, writer: Any, on_progress: ProgressCallback, *, device: str = ""
) -> None:
    """Send one package with nrf-ota's serial DFU, in packets the port can carry."""
    nrf_ota, _zip, DFUError = _import_nrf_ota()
    chunk = _PROXY_DFU_CHUNK if device.startswith(_PROXY_SCHEMES) else _DFU_CHUNK
    try:
        await nrf_ota.perform_serial_dfu(
            _zip._parse_zip_bytes(package),  # pylint: disable=protected-access
            reader,
            writer,
            on_progress=on_progress,
            chunk_size=chunk,
        )
    except (DFUError, OSError) as err:
        raise UsbInstallError(f"The package did not go through: {err}") from err


def _debug(message: str) -> None:
    _LOGGER.debug("%s", message)


@dataclass
class _Session:
    """Follows one board by its USB serial number."""

    ports: UsbPorts
    serial: str
    sleep: Callable[[float], Awaitable[None]]
    timeout: float

    async def find(self) -> UsbPort | None:
        """The board's port now, or ``None`` while it is not enumerated."""
        return next((p for p in await self.ports.list_ports() if p.serial_number == self.serial), None)

    async def wait_for(self, done: Callable[[UsbPort | None], bool], what: str) -> UsbPort | None:
        """Poll until ``done`` holds for the board's port (``None``: absent); then return it."""
        loop = asyncio.get_running_loop()
        deadline = loop.time() + self.timeout
        while True:
            port = await self.find()
            if done(port):
                return port
            if loop.time() >= deadline:
                raise UsbInstallError(f"Timed out after {self.timeout:.0f} s waiting for {what}")
            await self.sleep(_POLL_S)

    async def wait_present(self, done: Callable[[UsbPort], bool], what: str) -> UsbPort:
        """Poll until the board is enumerated and ``done`` holds for its port."""
        port = await self.wait_for(lambda p: p is not None and done(p), what)
        assert port is not None
        return port

    @staticmethod
    async def close(writer: SerialWriter) -> None:
        """Close a port opened for the install, whose board may have reset under it.

        The bootloader resets right after a package's last packet and the touched app right
        after the touch, so the device can be gone by now (macOS: ``Errno 6``). That is expected,
        and an error here must never hide one from the package itself.
        """
        try:
            writer.close()
            await writer.wait_closed()
        except OSError as err:
            _LOGGER.debug("Port closed under the install (the board reset): %s", err)


async def install_over_usb(  # pylint: disable=too-many-arguments,too-many-locals
    ports: UsbPorts,
    *,
    port: str,
    packages: Sequence[bytes],
    touch: bool = True,
    flash: Flash | None = None,
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    timeout: float = DEFAULT_TIMEOUT_S,
    on_progress: ProgressCallback | None = None,
    on_log: Callable[[str], None] | None = None,
) -> str:
    """Apply ``packages`` (Nordic DFU zips, in order) to the board on ``port`` through its bootloader.

    Args:
        ports: Where ports are listed and opened.
        port: The board's port now (``UsbPort.device``).
        packages: The release's ``usb-install`` files, in their order.
        touch: Reset the app into the bootloader with a 1200-baud touch (a 2.x app). ``False``: the
            board is in its bootloader already.
        flash: Sends one package (for tests); by default nrf-ota's serial DFU.
        sleep: The wait between polls (for tests).
        timeout: How long each wait for the board to change may take.
        on_progress: Called with the percentage (0-100) of all packages sent, weighted by size.
        on_log: Called with human-readable status messages.

    Returns:
        The port of the new firmware's app, which may differ from ``port``.

    Raises:
        UsbInstallError: nrf-ota is not installed, the port is not there or has no USB serial number
            to follow the board by, the board did not reach or come back to its bootloader in time,
            or a package failed.
    """
    log = on_log or _debug
    if flash is None:
        _import_nrf_ota()  # if it is missing, fail before the touch puts the board in its bootloader
    listed = await ports.list_ports()
    start = next((p for p in listed if p.device == port), None)
    if start is None:
        raise UsbInstallError(f"Port {port} not found")
    if not start.serial_number:
        raise UsbInstallError(f"Port {port} has no USB serial number to follow the board by")
    session = _Session(ports, start.serial_number, sleep, timeout)

    if touch:
        app_ids = start.ids
        log(f"1200-baud touch on {start.device}")
        _, writer = await ports.open(start.device, TOUCH_BAUDRATE)
        await _drop_modem_lines(writer)
        await session.close(writer)
        current = await session.wait_present(lambda p: p.ids != app_ids, "the bootloader after the 1200-baud touch")
    else:
        current = start
    boot_ids = current.ids
    log(f"Bootloader at {current.device} ({_ids(boot_ids)})")

    total = sum(len(p) for p in packages) or 1
    done_bytes = 0
    for index, package in enumerate(packages):
        if index:
            await session.wait_for(lambda p: p is None or p.ids != boot_ids, "the board to leave its bootloader")
            current = await session.wait_present(lambda p: p.ids == boot_ids, "the bootloader to come back")
        log(f"Package {index + 1} of {len(packages)} ({len(package)} bytes) on {current.device}")
        base = done_bytes

        def progress(percent: float, base: int = base, size: int = len(package)) -> None:
            if on_progress:
                on_progress((base + size * percent / 100) / total * 100)

        reader, writer = await ports.open(current.device, DFU_BAUDRATE)
        try:
            if flash is not None:
                await flash(package, reader, writer, progress)
            else:
                await _flash_with_nrf_ota(package, reader, writer, progress, device=current.device)
        finally:
            await session.close(writer)
        done_bytes += len(package)

    await session.wait_for(lambda p: p is None or p.ids != boot_ids, "the board to leave its bootloader")
    final = await session.wait_present(lambda p: p.ids != boot_ids, "the new firmware to start")
    log(f"New firmware at {final.device} ({_ids(final.ids)})")
    return final.device


async def _drop_modem_lines(writer: Any) -> None:
    """End the 1200-baud touch: drop DTR (and RTS) while the port is open at 1200 baud.

    The 2.x Arduino core resets into its bootloader when DTR drops at 1200 baud. Closing a local
    port drops it by itself; closing a port on an ESPHome USB serial proxy does not (the proxy
    keeps the lines it set when the device attached), so the touch drops them itself. Seen on
    OD216205 behind an ESP32-S3 proxy, 2026-12-09.
    """
    transport = getattr(writer, "transport", None)
    set_modem_pins = getattr(transport, "set_modem_pins", None)
    if set_modem_pins is None:
        return
    try:
        await set_modem_pins(dtr=False, rts=False)
    except OSError as err:  # the board may already be resetting
        _LOGGER.debug("Could not drop DTR for the touch: %s", err)


def _ids(ids: tuple[int | None, int | None]) -> str:
    vid, pid = ids
    return f"{vid or 0:04x}:{pid or 0:04x}"


async def install_esp_over_usb(  # pylint: disable=too-many-arguments,too-many-locals
    ports: UsbPorts,
    *,
    port: str,
    writes: Sequence[tuple[int, bytes]],
    chip_id: str | None,
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    timeout: float = 3.0,
    on_progress: ProgressCallback | None = None,
    on_log: Callable[[str], None] | None = None,
) -> EspChip:
    """Write ``writes`` (``(offset, image)`` pairs) to the ESP32 on ``port`` through its ROM loader.

    The chip is reset into the loader with DTR/RTS: the USB-Serial-JTAG sequence on its own USB
    port (vendor 0x303A), the auto-reset circuit's otherwise. Before anything is written, its MAC
    must give ``chip_id`` (the id a 2.x display is named by, ``OD`` + it): a USB-UART bridge has no
    serial number to tell displays apart by, so the chip itself is asked. Each image is written
    compressed and checked by MD5; the chip is then reset into its new firmware.

    Args:
        ports: Where the port is opened.
        port: The board's port (``UsbPort.device``).
        writes: The release's files and their flash offsets, in order: ``usb-install``'s merged
            image at 0, or ``usb-update``'s parts, then any install-time config record.
        chip_id: The chip id the display must have; ``None`` writes to whatever answers.
        sleep: The waits of the reset sequences (for tests).
        timeout: How long a loader command may take to answer, unless it needs longer.
        on_progress: Called with the percentage (0-100) of all images written, weighted by size.
        on_log: Called with human-readable status messages.

    Returns:
        The chip that was written.

    Raises:
        UsbInstallError: The port is not there, the loader did not answer, the chip is another
            display's, or a write failed or does not match its image.
    """
    log = on_log or _debug
    start = next((p for p in await ports.list_ports() if p.device == port), None)
    if start is None:
        raise UsbInstallError(f"Port {port} not found")
    reader, writer = await ports.open(start.device, ESP_BAUDRATE)
    on_proxy = start.device.startswith(_PROXY_SCHEMES)
    esp = EspRom(
        reader,
        writer,
        usb_jtag=start.vid == ESPRESSIF_VID,
        sleep=sleep,
        timeout=timeout,
        block_size=_PROXY_ESP_BLOCK if on_proxy else 0x400,
    )
    total = sum(len(image) for _, image in writes) or 1
    try:
        try:
            await esp.connect()
            chip = await esp.identify()
            log(f"{chip.name} with MAC {chip.mac.hex(':')} (OD{chip.chip_id}) on {start.device}")
            if chip_id is not None and chip.chip_id != chip_id.upper():
                await esp.hard_reset()
                raise UsbInstallError(f"The board on {start.device} is OD{chip.chip_id}, not OD{chip_id.upper()}")
            done = 0
            for offset, image in writes:
                base = done

                def progress(percent: float, base: int = base, size: int = len(image)) -> None:
                    if on_progress:
                        on_progress((base + size * percent / 100) / total * 100)

                log(f"Writing {len(image)} bytes at {offset:#x}")
                await esp.flash(offset, image, on_progress=progress)
                done += len(image)
            await esp.hard_reset()
        except EspRomError as err:
            raise UsbInstallError(str(err)) from err
    finally:
        await _Session.close(writer)
    log(f"OD{chip.chip_id} restarted into its new firmware")
    return chip
