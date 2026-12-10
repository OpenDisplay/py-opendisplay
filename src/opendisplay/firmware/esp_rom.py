"""A client for the ESP32 ROM bootloader's serial protocol: reset into it, identify, flash.

An ESP32 display moves from 2.x to 3.x over USB by writing the release's ``merged.bin`` at offset
0 through the chip's ROM loader (Firmware_Unified ``usb-install``). This is the subset of that
protocol the move needs, written from Espressif's published protocol description (the "Serial
Protocol" chapter of the esptool documentation), with no stub loader:

- a request is ``<BBHI`` (direction 0, opcode, data length, checksum) plus data, SLIP-framed; the
  answer is ``<BBHI`` (direction 1, the same opcode, data length, value) plus data that ends with
  two status bytes (the first non-zero on failure) and two reserved ones;
- the checksum of a data block is the XOR of its bytes, seeded with ``0xEF``;
- the loader is entered by holding IO0 low while EN is released. A USB-UART bridge wires them to
  DTR and RTS (the "auto-reset" circuit); the S3/C3/C6 USB-Serial-JTAG peripheral takes its own
  sequence on the same two lines.

The modem lines are set through ``writer.transport.set_modem_pins`` (serialx), which works for a
local port and for one on an ESPHome USB serial proxy. Levels follow pyserial: ``True`` asserts.
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import struct
import zlib
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any, Final

from ..exceptions import OTAError

_LOGGER = logging.getLogger(__name__)

_SYNC: Final = 0x08
_READ_REG: Final = 0x0A
_SPI_ATTACH: Final = 0x0D
_FLASH_DEFL_BEGIN: Final = 0x10
_FLASH_DEFL_DATA: Final = 0x11
_FLASH_DEFL_END: Final = 0x12
_SPI_FLASH_MD5: Final = 0x13
_GET_SECURITY_INFO: Final = 0x14

_SYNC_DATA: Final = b"\x07\x07\x12\x20" + b"\x55" * 32
_CHECKSUM_SEED: Final = 0xEF
_BLOCK: Final = 0x400  # the ROM loader's flash write block
_ERASE_S_PER_MB: Final = 40.0  # the ROM erases the whole region up front, in FLASH_DEFL_BEGIN
_MD5_S_PER_MB: Final = 8.0
_ROM_ADDRESS_LIMIT: Final = 16 * 1024 * 1024  # the ROM loader's flash commands take 24-bit addresses

# GET_SECURITY_INFO's chip id (ESP32-S3 ROM and later) and where each chip keeps its MAC.
_CHIP_NAMES: Final = {9: "ESP32-S3", 5: "ESP32-C3", 13: "ESP32-C6"}
_MAC_EFUSE: Final = {"ESP32-S3": 0x60007044, "ESP32-C3": 0x60008844, "ESP32-C6": 0x600B0844}
_CHIP_MAGIC_REG: Final = 0x40001000
_ESP32_MAGIC: Final = 0x00F01D83
_ESP32_EFUSE_RD: Final = 0x3FF5A000

Sleep = Callable[[float], Awaitable[None]]


class EspRomError(OTAError):
    """The ROM loader could not be reached or refused a command."""


def chip_id_from_mac(mac: bytes) -> str:
    """Return the chip id 2.x names an ESP32 display by (``OD`` + it): MAC bytes 5, 4, 3.

    2.x takes ``(ESP.getEfuseMac() >> 24) & 0xFFFFFF``, and getEfuseMac() holds MAC byte 0 in its
    lowest byte (Firmware ``getChipIdHex``).
    """
    return f"{mac[5]:02X}{mac[4]:02X}{mac[3]:02X}"


@dataclass(frozen=True)
class EspChip:
    """What the ROM loader says about the chip."""

    name: str  # "ESP32-S3", "ESP32"
    mac: bytes  # the base MAC, 6 bytes

    @property
    def chip_id(self) -> str:
        """The chip id a 2.x display of this chip is named by."""
        return chip_id_from_mac(self.mac)


def _slip(data: bytes) -> bytes:
    return b"\xc0" + data.replace(b"\xdb", b"\xdb\xdd").replace(b"\xc0", b"\xdb\xdc") + b"\xc0"


def _checksum(data: bytes) -> int:
    state = _CHECKSUM_SEED
    for byte in data:
        state ^= byte
    return state


def _timeout_per_mb(seconds_per_mb: float, size: int, floor: float) -> float:
    return max(floor, seconds_per_mb * size / 1_000_000)


class EspRom:  # pylint: disable=too-many-instance-attributes
    """One conversation with an ESP32 ROM loader over an open serial connection.

    Args:
        reader: The connection's reader (``asyncio.StreamReader`` fits).
        writer: Its writer; ``writer.transport.set_modem_pins`` resets the chip.
        usb_jtag: The port is the chip's own USB-Serial-JTAG (vendor 0x303A), not a bridge.
        sleep: The waits of the reset sequences (for tests).
        timeout: How long a command may take to answer, unless it needs longer.
        attempts: Resets tried before giving up on reaching the loader.
        block_size: Compressed bytes per flash data block: 1024 as esptool sends the ROM loader.
            A port on an ESPHome USB serial proxy passes about 256 bytes per write, so it needs
            blocks whose frame stays under that even fully SLIP-escaped: 96.
    """

    def __init__(  # pylint: disable=too-many-arguments
        self,
        reader: Any,
        writer: Any,
        *,
        usb_jtag: bool = False,
        sleep: Sleep = asyncio.sleep,
        timeout: float = 3.0,
        attempts: int = 5,
        block_size: int = _BLOCK,
    ) -> None:
        self._reader = reader
        self._writer = writer
        self._usb_jtag = usb_jtag
        self._sleep = sleep
        self._timeout = timeout
        self._attempts = attempts
        self._block = block_size
        self._frames: list[bytes] = []
        self._buf = bytearray()
        self._chip: EspChip | None = None

    # ── the wire ─────────────────────────────────────────────────────────────

    async def _pins(self, *, dtr: bool | None = None, rts: bool | None = None) -> None:
        await self._writer.transport.set_modem_pins(dtr=dtr, rts=rts)

    async def _frame(self, timeout: float) -> bytes:
        """The next decoded SLIP frame from the loader."""
        async with asyncio.timeout(timeout):
            while not self._frames:
                data = await self._reader.read(256)
                if not data:
                    raise EspRomError("The serial port closed")
                self._buf += data
                while (start := self._buf.find(b"\xc0")) >= 0 and (end := self._buf.find(b"\xc0", start + 1)) >= 0:
                    raw = bytes(self._buf[start + 1 : end])
                    del self._buf[:end]  # the closing 0xC0 may open the next frame
                    if raw:
                        self._frames.append(raw.replace(b"\xdb\xdc", b"\xc0").replace(b"\xdb\xdd", b"\xdb"))
            return self._frames.pop(0)

    async def _command(
        self, op: int, data: bytes = b"", chk: int = 0, *, timeout: float | None = None
    ) -> tuple[int, bytes]:
        """Send a request; return the answer's value and data (status bytes included)."""
        self._writer.write(_slip(struct.pack("<BBHI", 0, op, len(data), chk) + data))
        await self._writer.drain()
        wait = timeout if timeout is not None else self._timeout
        while True:
            frame = await self._frame(wait)
            if len(frame) < 8:
                continue
            direction, answer_op, _length, value = struct.unpack("<BBHI", frame[:8])
            if direction == 1 and answer_op == op:
                return value, frame[8:]

    async def _check(
        self, op: int, data: bytes = b"", chk: int = 0, *, resp_len: int = 0, timeout: float | None = None
    ) -> tuple[int, bytes]:
        """Send a request and raise unless its status says success; return value and data."""
        value, body = await self._command(op, data, chk, timeout=timeout)
        status = body[resp_len : resp_len + 2]
        if len(status) < 2 or status[0] != 0:
            reason = status[1] if len(status) > 1 else None
            raise EspRomError(f"The ROM loader refused command {op:#04x} (status {status.hex() or 'none'}, {reason})")
        return value, body[:resp_len]

    # ── reaching the loader ──────────────────────────────────────────────────

    async def _reset_into_bootloader(self) -> None:
        if self._usb_jtag:
            await self._pins(dtr=False, rts=False)
            await self._sleep(0.1)
            await self._pins(dtr=True, rts=False)
            await self._sleep(0.1)
            await self._pins(dtr=False, rts=True)
            await self._sleep(0.1)
            await self._pins(dtr=False, rts=False)
            return
        await self._pins(dtr=False, rts=True)  # IO0 high, EN low: in reset
        await self._sleep(0.1)
        await self._pins(dtr=True, rts=False)  # IO0 low, EN high: boots into the loader
        await self._sleep(0.05)
        await self._pins(dtr=False)  # IO0 released

    async def _sync(self) -> bool:
        try:
            await self._command(_SYNC, _SYNC_DATA, timeout=min(self._timeout, 0.5))
        except TimeoutError:
            return False
        # The loader answers a SYNC several times; drop the rest.
        await self._sleep(0.05)
        self._frames.clear()
        return True

    async def connect(self) -> None:
        """Reset the chip into its ROM loader and synchronise with it.

        Raises:
            EspRomError: It did not answer after every attempt (no auto-reset circuit, a busy
                port, or not an ESP32).
        """
        for attempt in range(self._attempts):
            await self._reset_into_bootloader()
            for _ in range(3):
                if await self._sync():
                    _LOGGER.debug("ROM loader answered on attempt %d", attempt + 1)
                    return
        raise EspRomError(
            f"The chip did not answer in its bootloader after {self._attempts} resets; "
            "it may need its BOOT button held while it is reset"
        )

    async def hard_reset(self) -> None:
        """Pulse EN, leaving IO0 released: the chip restarts into its application."""
        await self._pins(dtr=False, rts=True)
        await self._sleep(0.1)
        await self._pins(rts=False)
        if self._usb_jtag:
            await self._sleep(0.2)

    # ── identifying ──────────────────────────────────────────────────────────

    async def read_reg(self, address: int) -> int:
        """Read a 32-bit register."""
        value, _ = await self._check(_READ_REG, struct.pack("<I", address))
        return value

    async def identify(self) -> EspChip:
        """Return the chip model and its base MAC.

        Raises:
            EspRomError: A chip this client does not know.
        """
        name: str | None = None
        try:
            _, info = await self._check(_GET_SECURITY_INFO, resp_len=20)
            name = _CHIP_NAMES.get(struct.unpack("<IBBBBBBBBII", info)[9])
        except EspRomError:
            if await self.read_reg(_CHIP_MAGIC_REG) == _ESP32_MAGIC:
                name = "ESP32"
        if name is None:
            raise EspRomError("Not an ESP32, ESP32-S3, ESP32-C3 or ESP32-C6")
        if name == "ESP32":
            word1 = await self.read_reg(_ESP32_EFUSE_RD + 4)
            word2 = await self.read_reg(_ESP32_EFUSE_RD + 8)
            mac = struct.pack(">II", word2, word1)[2:]
        else:
            low = await self.read_reg(_MAC_EFUSE[name])
            high = await self.read_reg(_MAC_EFUSE[name] + 4)
            mac = struct.pack(">II", high & 0xFFFF, low)[2:]
        self._chip = EspChip(name=name, mac=mac)
        return self._chip

    # ── flashing ─────────────────────────────────────────────────────────────

    async def flash(self, offset: int, image: bytes, *, on_progress: Callable[[float], None] | None = None) -> None:
        """Write ``image`` at ``offset`` compressed, then check its MD5 against the chip's flash.

        Call :meth:`identify` first. The chip stays in its loader; :meth:`hard_reset` starts it.

        Raises:
            EspRomError: A command was refused, or the flash does not match the image.
        """
        if self._chip is None:
            raise EspRomError("identify() first: the flash commands depend on the chip")
        if offset + len(image) > _ROM_ADDRESS_LIMIT:
            raise EspRomError(
                f"Writing up to {offset + len(image):#x} needs 32-bit flash addresses, which the ROM "
                "loader does not have: above 16 MB needs the flasher stub"
            )
        await self._check(_SPI_ATTACH, struct.pack("<IBBBB", 0, 0, 0, 0, 0))
        packed = zlib.compress(image, 9)
        blocks = (len(packed) + self._block - 1) // self._block
        erase_size = (len(image) + _BLOCK - 1) // _BLOCK * _BLOCK
        params = struct.pack("<IIII", erase_size, blocks, self._block, offset)
        if self._chip.name != "ESP32":
            params += struct.pack("<I", 0)  # not an encrypted write
        await self._check(
            _FLASH_DEFL_BEGIN, params, timeout=_timeout_per_mb(_ERASE_S_PER_MB, erase_size, self._timeout)
        )
        for seq in range(blocks):
            block = packed[seq * self._block : (seq + 1) * self._block]
            await self._check(_FLASH_DEFL_DATA, struct.pack("<IIII", len(block), seq, 0, 0) + block, _checksum(block))
            if on_progress:
                on_progress((seq + 1) / blocks * 100)
        _, digest = await self._check(
            _SPI_FLASH_MD5,
            struct.pack("<IIII", offset, len(image), 0, 0),
            resp_len=32,
            timeout=_timeout_per_mb(_MD5_S_PER_MB, len(image), self._timeout),
        )
        if digest.decode("ascii", "replace").lower() != hashlib.md5(image).hexdigest():  # noqa: S324
            raise EspRomError("The written flash does not match the image (MD5)")
