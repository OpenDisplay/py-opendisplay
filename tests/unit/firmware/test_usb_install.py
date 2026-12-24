"""Tests for the USB install of an nRF52840 (Adafruit bootloader serial DFU), against a fake board."""

from __future__ import annotations

import asyncio
import sys
import types
from collections.abc import Callable

import pytest
from test_esp_rom import FakeRom

from opendisplay.firmware.usb_install import (
    SerialxPorts,
    UsbInstallError,
    UsbPort,
    _flash_with_nrf_ota,
    install_esp_over_usb,
    install_over_usb,
)

SERIAL = "EE2162053AAD4FCE"
APP_2X = (0x2886, 0x8045)
BOOTLOADER = (0x2886, 0x0064)
APP_3X = (0x2FE3, 0x0004)  # the SoftDevice-erase app enumerates with these ids too
PORT = "/dev/cu.usbmodem1201"
Ids = tuple[int, int] | None


class FakeTransport:
    """The modem lines of a port. On an ESPHome USB serial proxy, closing the port leaves DTR
    as it is, so only an explicit drop ends the 1200-baud touch."""

    def __init__(self) -> None:
        self.dtr = True
        self.pins: list[tuple[bool | None, bool | None]] = []

    async def set_modem_pins(self, *, dtr: bool | None = None, rts: bool | None = None) -> None:
        self.pins.append((dtr, rts))
        if dtr is not None:
            self.dtr = dtr


class FakeWriter:
    def __init__(self, on_close: Callable[[], None]) -> None:
        self._on_close = on_close
        self.closed = False
        self.gone = False  # the board reset under the open port, as the bootloader does after a package
        self.transport = FakeTransport()

    def write(self, data: bytes) -> None:
        pass

    async def drain(self) -> None:
        pass

    def close(self) -> None:
        self.closed = True
        self._on_close()

    async def wait_closed(self) -> None:
        if self.gone:
            raise OSError(6, "Device not configured")


class FakeBoard:
    """A board seen through its USB ids, as OD216205 behaved (2026-12-09).

    Each ``list_ports`` call takes the next state of ``timeline`` (``None``: not enumerated); the
    last one stays. A touch, and every package flashed, replaces the timeline with what the board
    does next.
    """

    def __init__(self, start: Ids = APP_2X, packages: int = 2, *, answers_touch: bool = True) -> None:
        self.timeline: list[Ids] = [start]
        self.packages = packages
        self.answers_touch = answers_touch
        self.opened: list[tuple[str, int, Ids]] = []
        self.flashed: list[bytes] = []
        self.writers: list[FakeWriter] = []

    @property
    def now(self) -> Ids:
        return self.timeline[0]

    async def list_ports(self) -> list[UsbPort]:
        ids = self.timeline.pop(0) if len(self.timeline) > 1 else self.timeline[0]
        ports = [UsbPort(device="/dev/cu.Bluetooth-Incoming-Port", vid=None, pid=None, serial_number=None)]
        if ids is not None:
            ports.append(UsbPort(device=PORT, vid=ids[0], pid=ids[1], serial_number=SERIAL))
        return ports

    async def open(self, device: str, baudrate: int) -> tuple[asyncio.StreamReader, FakeWriter]:
        assert device == PORT, f"opened {device}"
        assert self.now is not None, "opened a port that is not there"
        ids = self.now
        self.opened.append((device, baudrate, ids))

        def on_close() -> None:
            # The 2.x core resets into its bootloader when DTR drops at 1200 baud.
            if baudrate == 1200 and self.answers_touch and ids == APP_2X and not writer.transport.dtr:
                self.timeline = [APP_2X, None, None, BOOTLOADER]

        writer = FakeWriter(on_close)
        self.writers.append(writer)
        return asyncio.StreamReader(), writer

    async def flash(self, package: bytes, reader: object, writer: FakeWriter, on_progress: object) -> None:
        assert self.now == BOOTLOADER, f"flashed while the board shows {self.now}"
        writer.gone = True  # the bootloader resets right after the last packet's ack
        self.flashed.append(package)
        if len(self.flashed) < self.packages:
            # The SoftDevice-erase app runs (~16 s), then the bootloader comes back by itself.
            self.timeline = [BOOTLOADER, None, APP_3X, APP_3X, APP_3X, None, BOOTLOADER]
        else:
            self.timeline = [BOOTLOADER, None, APP_3X]


async def _no_sleep(_: float) -> None:
    await asyncio.sleep(0)


async def _install(board: FakeBoard, **kwargs: object) -> str:
    defaults: dict[str, object] = {"port": PORT, "packages": [b"step-1", b"step-2"], "sleep": _no_sleep, "timeout": 2.0}
    defaults.update(kwargs)
    return await install_over_usb(board, flash=board.flash, **defaults)  # type: ignore[arg-type]


async def test_moves_a_2x_board_to_3x_without_help() -> None:
    board = FakeBoard()
    final = await _install(board)

    assert board.opened[0] == (PORT, 1200, APP_2X)  # the touch, on the app
    assert board.flashed == [b"step-1", b"step-2"]
    assert final == PORT
    assert board.now == APP_3X


async def test_the_touch_drops_dtr_itself() -> None:
    """Closing a local port drops DTR; closing one on an ESPHome USB serial proxy does not, so
    the touch drops it before it closes (seen on OD216205 behind an ESP32-S3 proxy)."""
    board = FakeBoard()
    await _install(board)

    touch = board.writers[0]
    assert (False, False) in touch.transport.pins
    assert board.flashed == [b"step-1", b"step-2"]


async def test_flashes_the_second_package_only_in_the_bootloader() -> None:
    # The erase app shows the 3.x app's ids; flashing then would hit FakeBoard's assertion.
    board = FakeBoard()
    await _install(board)

    flash_opens = [ids for _, baud, ids in board.opened if baud != 1200]
    assert flash_opens == [BOOTLOADER, BOOTLOADER]


async def test_a_board_already_in_its_bootloader_is_not_touched() -> None:
    board = FakeBoard(start=BOOTLOADER)
    await _install(board, touch=False)

    assert all(baud != 1200 for _, baud, _ in board.opened)
    assert board.flashed == [b"step-1", b"step-2"]


async def test_one_package_ends_in_the_new_app() -> None:
    board = FakeBoard(start=BOOTLOADER, packages=1)
    final = await _install(board, packages=[b"step-2"], touch=False)

    assert board.flashed == [b"step-2"]
    assert final == PORT


async def test_a_failed_package_is_reported_not_the_port_closing_under_it() -> None:
    board = FakeBoard()

    async def flash(package: bytes, reader: object, writer: FakeWriter, on_progress: object) -> None:
        writer.gone = True
        raise RuntimeError("no acknowledgement from the bootloader")

    with pytest.raises(RuntimeError, match="no acknowledgement"):
        await install_over_usb(board, port=PORT, packages=[b"step-1"], flash=flash, sleep=_no_sleep)


async def test_gives_up_when_the_bootloader_never_appears() -> None:
    board = FakeBoard(answers_touch=False)
    with pytest.raises(UsbInstallError, match="bootloader"):
        await _install(board, timeout=0.05)
    assert board.flashed == []


async def test_refuses_a_port_it_cannot_follow() -> None:
    board = FakeBoard()
    with pytest.raises(UsbInstallError, match="serial number"):
        await _install(board, port="/dev/cu.Bluetooth-Incoming-Port")


async def test_refuses_a_port_that_is_not_there() -> None:
    board = FakeBoard()
    with pytest.raises(UsbInstallError, match="not found"):
        await _install(board, port="/dev/cu.nothing")


async def test_reports_progress_over_both_packages() -> None:
    board = FakeBoard()
    seen: list[float] = []

    async def flash(package: bytes, reader: object, writer: object, on_progress: Callable[[float], None]) -> None:
        await board.flash(package, reader, writer, on_progress)
        on_progress(50.0)
        on_progress(100.0)

    await install_over_usb(
        board, port=PORT, packages=[b"a" * 100, b"b" * 300], flash=flash, sleep=_no_sleep, on_progress=seen.append
    )

    assert seen == sorted(seen)
    assert seen[-1] == 100.0
    assert 12.0 < seen[0] < 13.0  # half of the first package, weighted by size (100 of 400 bytes)


# ── SerialxPorts ─────────────────────────────────────────────────────────────────────────────


async def test_serialx_ports_lists_and_opens_through_serialx(monkeypatch: pytest.MonkeyPatch) -> None:
    opened: list[tuple[str, int]] = []

    async def open_serial_connection(device: str, *, baudrate: int) -> tuple[str, str]:
        opened.append((device, baudrate))
        return "reader", "writer"

    fake = types.SimpleNamespace(
        list_serial_ports=lambda: [
            types.SimpleNamespace(device=PORT, vid=0x2886, pid=0x0064, serial_number=SERIAL, product="XIAO"),
        ],
        open_serial_connection=open_serial_connection,
    )
    monkeypatch.setitem(sys.modules, "serialx", fake)

    ports = SerialxPorts()
    assert await ports.list_ports() == [UsbPort(device=PORT, vid=0x2886, pid=0x0064, serial_number=SERIAL)]
    assert await ports.open(PORT, 115200) == ("reader", "writer")
    assert opened == [(PORT, 115200)]


async def test_serialx_ports_says_which_extra_is_missing(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setitem(sys.modules, "serialx", None)
    with pytest.raises(UsbInstallError, match=r"opendisplay\[usb\]"):
        await SerialxPorts().list_ports()


# ── ESP32: install_esp_over_usb ──────────────────────────────────────────────


BRIDGE_PORT = "/dev/cu.wchusbserial120"


class FakeEspPorts:
    """One ESP32 board behind a port: a CH340 bridge (no serial number) unless ``native``."""

    def __init__(self, rom: FakeRom, *, native: bool = False) -> None:
        self.rom = rom
        self.native = native
        self.opened: list[tuple[str, int]] = []

    device = BRIDGE_PORT

    async def list_ports(self) -> list[UsbPort]:
        ids = (0x303A, 0x1001) if self.native else (0x1A86, 0x7523)
        return [UsbPort(device=self.device, vid=ids[0], pid=ids[1], serial_number=None)]

    async def open(self, device: str, baudrate: int) -> tuple[asyncio.StreamReader, FakeRom]:
        self.opened.append((device, baudrate))
        return self.rom.reader, self.rom


async def test_esp_install_checks_the_chip_then_writes_and_restarts() -> None:
    rom = FakeRom()
    ports = FakeEspPorts(rom)
    image = bytes(range(256)) * 16

    chip = await install_esp_over_usb(ports, port=BRIDGE_PORT, writes=[(0x0, image)], chip_id="4064C9", sleep=_no_sleep)

    assert chip.chip_id == "4064C9"
    assert bytes(rom.flash[: len(image)]) == image
    assert not rom.in_bootloader  # reset into the new firmware


async def test_esp_install_refuses_another_display_and_writes_nothing() -> None:
    rom = FakeRom()

    with pytest.raises(UsbInstallError, match="OD4064C9.*not OD216205"):
        await install_esp_over_usb(
            FakeEspPorts(rom), port=BRIDGE_PORT, writes=[(0x0, b"x" * 100)], chip_id="216205", sleep=_no_sleep
        )

    assert 0x10 not in rom.commands  # no FLASH_DEFL_BEGIN
    assert not rom.in_bootloader  # back in its application


async def test_esp_install_writes_every_part_at_its_offset() -> None:
    rom = FakeRom()
    parts = [(0x0, b"\x01" * 3000), (0x8000, b"\x02" * 1000), (0x10000, b"\x03" * 5000)]
    seen: list[float] = []

    await install_esp_over_usb(
        FakeEspPorts(rom), port=BRIDGE_PORT, writes=parts, chip_id=None, sleep=_no_sleep, on_progress=seen.append
    )

    for offset, data in parts:
        assert bytes(rom.flash[offset : offset + len(data)]) == data
    assert seen == sorted(seen) and seen[-1] == 100.0


async def test_a_native_usb_port_gets_the_usb_jtag_reset() -> None:
    rom = FakeRom()
    rom.transport = UsbJtagTransport(rom)

    await install_esp_over_usb(
        FakeEspPorts(rom, native=True), port=BRIDGE_PORT, writes=[(0x0, b"x" * 10)], chip_id=None, sleep=_no_sleep
    )

    assert rom.pins[0] == (False, False)  # USB-Serial-JTAG sequence starts idle


async def test_an_esp_that_never_reaches_its_loader_is_a_usb_install_error() -> None:
    rom = FakeRom()
    rom.transport = DeafTransport(rom)

    with pytest.raises(UsbInstallError, match="bootloader"):
        await install_esp_over_usb(
            FakeEspPorts(rom), port=BRIDGE_PORT, writes=[(0x0, b"x")], chip_id=None, sleep=_no_sleep, timeout=0.05
        )


class UsbJtagTransport:
    """The USB-Serial-JTAG peripheral: reaches the loader on its own sequence's (IO0, EN) steps."""

    def __init__(self, rom: FakeRom) -> None:
        self.rom = rom

    async def set_modem_pins(self, *, dtr: bool | None = None, rts: bool | None = None) -> None:
        self.rom.pins.append((dtr, rts))
        if (dtr, rts) == (False, True):
            self.rom.in_bootloader = self.rom.pins[-2] == (True, False) or self.rom.in_bootloader
            if self.rom.pins[-2] != (True, False):
                self.rom.in_bootloader = False


class DeafTransport:
    def __init__(self, rom: FakeRom) -> None:
        self.rom = rom

    async def set_modem_pins(self, *, dtr: bool | None = None, rts: bool | None = None) -> None:
        self.rom.pins.append((dtr, rts))


# ── the default flash: nrf-ota's serial DFU ──────────────────────────────────


PACKAGE_ZIP = b"PK fake zip"


@pytest.fixture
def nrf_ota_calls(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, object]]:
    """nrf-ota's perform_serial_dfu, recording how it is called."""
    import nrf_ota  # pylint: disable=import-outside-toplevel
    from nrf_ota import _zip  # pylint: disable=import-outside-toplevel

    calls: list[dict[str, object]] = []

    async def perform_serial_dfu(info: object, reader: object, writer: object, **kw: object) -> None:
        calls.append(kw)
        if kw.get("fail"):
            raise RuntimeError("not reached")

    monkeypatch.setattr(nrf_ota, "perform_serial_dfu", perform_serial_dfu)
    monkeypatch.setattr(_zip, "_parse_zip_bytes", lambda data: "info")
    return calls


@pytest.mark.parametrize(
    ("device", "chunk"),
    [
        ("/dev/cu.usbmodem1201", 512),
        ("esphome-hass://esphome/01M9EE6FWR4FBBSZKQWV1YZ63W?port_udev_id=usb-x", 64),
        ("esphome://11.0.8.50:6053/?port_name=nRF52840+bootloader", 64),
    ],
)
async def test_a_port_on_an_esphome_proxy_gets_small_dfu_packets(
    nrf_ota_calls: list[dict[str, object]], device: str, chunk: int
) -> None:
    """An ESPHome USB serial proxy passes about 256 bytes per write and drops the rest."""
    await _flash_with_nrf_ota(PACKAGE_ZIP, None, None, lambda p: None, device=device)

    assert nrf_ota_calls[0]["chunk_size"] == chunk


async def test_a_dfu_failure_is_a_usb_install_error(monkeypatch: pytest.MonkeyPatch) -> None:
    import nrf_ota  # pylint: disable=import-outside-toplevel
    from nrf_ota import _zip  # pylint: disable=import-outside-toplevel
    from nrf_ota._const import DFUError  # pylint: disable=import-outside-toplevel

    async def perform_serial_dfu(*args: object, **kw: object) -> None:
        raise DFUError("no acknowledgement from the bootloader after 4 attempts")

    monkeypatch.setattr(nrf_ota, "perform_serial_dfu", perform_serial_dfu)
    monkeypatch.setattr(_zip, "_parse_zip_bytes", lambda data: "info")

    with pytest.raises(UsbInstallError, match="no acknowledgement"):
        await _flash_with_nrf_ota(PACKAGE_ZIP, None, None, lambda p: None, device="/dev/cu.usbmodem1201")


async def test_without_a_flash_the_install_sends_through_nrf_ota_on_the_boards_port(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The default: each package goes to _flash_with_nrf_ota with the port it is written on."""
    from opendisplay.firmware import usb_install  # pylint: disable=import-outside-toplevel

    board = FakeBoard()
    devices: list[str] = []

    async def flash_with_nrf_ota(
        package: bytes, reader: object, writer: FakeWriter, progress: object, *, device: str
    ) -> None:
        devices.append(device)
        await board.flash(package, reader, writer, progress)

    monkeypatch.setattr(usb_install, "_flash_with_nrf_ota", flash_with_nrf_ota)

    await install_over_usb(board, port=PORT, packages=[b"step-1", b"step-2"], sleep=_no_sleep, timeout=2.0)

    assert devices == [PORT, PORT]
    assert board.flashed == [b"step-1", b"step-2"]


async def test_without_nrf_ota_the_install_says_which_extra(monkeypatch: pytest.MonkeyPatch) -> None:
    import sys  # pylint: disable=import-outside-toplevel

    monkeypatch.setitem(sys.modules, "nrf_ota", None)
    with pytest.raises(UsbInstallError, match=r"opendisplay\[usb\]"):
        await _flash_with_nrf_ota(PACKAGE_ZIP, None, None, lambda p: None, device=PORT)


async def test_without_nrf_ota_the_board_is_not_touched(monkeypatch: pytest.MonkeyPatch) -> None:
    """The touch would leave it in its bootloader with nothing to flash it."""
    monkeypatch.setitem(sys.modules, "nrf_ota", None)
    board = FakeBoard()

    with pytest.raises(UsbInstallError, match=r"opendisplay\[usb\]"):
        await install_over_usb(board, port=PORT, packages=[b"step-1", b"step-2"], sleep=_no_sleep, timeout=2.0)

    assert not board.opened


async def test_dropping_dtr_needs_a_port_that_has_the_lines() -> None:
    """A writer without modem lines (a plain stream) is closed as it is."""
    from opendisplay.firmware.usb_install import _drop_modem_lines  # pylint: disable=import-outside-toplevel

    await _drop_modem_lines(object())  # nothing to drop, no error


async def test_a_board_resetting_while_dtr_drops_is_not_an_error() -> None:
    from opendisplay.firmware.usb_install import _drop_modem_lines  # pylint: disable=import-outside-toplevel

    class Gone:
        async def set_modem_pins(self, **kw: object) -> None:
            raise OSError(6, "Device not configured")

    class Writer:
        transport = Gone()

    await _drop_modem_lines(Writer())  # logged, not raised


@pytest.mark.parametrize(
    ("device", "block"),
    [(BRIDGE_PORT, 0x400), ("esphome-hass://esphome/01M9EE6FWR4FBBSZKQWV1YZ63W?port_udev_id=usb-x", 96)],
)
async def test_an_esp_on_a_proxy_gets_small_flash_blocks(device: str, block: int) -> None:
    rom = FakeRom()
    ports = FakeEspPorts(rom)
    ports.device = device

    await install_esp_over_usb(ports, port=device, writes=[(0x0, b"x" * 2000)], chip_id=None, sleep=_no_sleep)

    assert rom.block_size == block
