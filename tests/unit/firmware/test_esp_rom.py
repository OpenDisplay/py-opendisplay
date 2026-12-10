"""Tests for the ESP32 ROM bootloader client, against a fake ROM loader."""

from __future__ import annotations

import asyncio
import hashlib
import random
import struct
import zlib

import pytest

from opendisplay.firmware.esp_rom import EspRom, EspRomError, chip_id_from_mac

MAC_S3 = bytes.fromhex("441bf6c96440")  # OD4064C9, an ESP32-S3 (reTerminal E1002)


def _slip(data: bytes) -> bytes:
    return b"\xc0" + data.replace(b"\xdb", b"\xdb\xdd").replace(b"\xc0", b"\xdb\xdc") + b"\xc0"


def _unslip(frame: bytes) -> bytes:
    return frame.replace(b"\xdb\xdc", b"\xc0").replace(b"\xdb\xdd", b"\xdb")


class FakeTransport:
    def __init__(self, rom: FakeRom) -> None:
        self.rom = rom

    async def set_modem_pins(self, *, dtr: bool | None = None, rts: bool | None = None) -> None:
        self.rom.pins.append((dtr, rts))
        if dtr is not None:
            self.rom.dtr = dtr
        if rts is not None:
            self.rom.rts = rts
        # Classic reset: EN (RTS) released while IO0 (DTR) is held low -> download mode.
        if rts is False and self.rom.dtr and self.rom.was_in_reset:
            self.rom.in_bootloader = True
        if rts is True:
            self.rom.was_in_reset = True
            self.rom.in_bootloader = False if not self.rom.dtr else self.rom.in_bootloader


class FakeRom:
    """An ESP32-S3 ROM loader as the serial port sees it (the writer; replies go to ``reader``)."""

    def __init__(self, *, chip_id: int | None = 9, mac: bytes = MAC_S3, security_info: bool = True) -> None:
        self.reader = asyncio.StreamReader()
        self.transport = FakeTransport(self)
        self.pins: list[tuple[bool | None, bool | None]] = []
        self.dtr = False
        self.rts = False
        self.was_in_reset = False
        self.in_bootloader = False
        self.chip_id = chip_id
        self.security_info = security_info
        mac_int = int.from_bytes(mac, "big")
        self.regs = {
            0x60007000 + 0x44: mac_int & 0xFFFFFFFF,
            0x60007000 + 0x48: (mac_int >> 32) & 0xFFFF,
            0x40001000: 0x00F01D83 if chip_id is None else 0x12345678,
            0x3FF5A000 + 4: mac_int & 0xFFFFFFFF,  # classic ESP32: efuse word 1
            0x3FF5A000 + 8: (mac_int >> 32) & 0xFFFF,  # word 2 (top 16 bits: CRC)
        }
        self.flash = bytearray(b"\xff" * 0x100000)
        self.commands: list[int] = []
        self._buf = bytearray()
        self._defl: zlib._Decompress | None = None
        self._defl_offset = 0
        self._defl_written = 0
        self.begin_params: bytes = b""
        self.block_size = 0x400
        self.frame_sizes: list[int] = []
        self._last_frame_size = 0

    def write(self, data: bytes) -> None:
        self._buf += data
        while True:
            start = self._buf.find(b"\xc0")
            end = self._buf.find(b"\xc0", start + 1)
            if start < 0 or end < 0:
                return
            self._last_frame_size = end - start + 1  # as on the wire, both 0xC0 included
            frame = _unslip(bytes(self._buf[start + 1 : end]))
            del self._buf[: end + 1]
            if frame:
                self._handle(frame)

    async def drain(self) -> None:
        await asyncio.sleep(0)

    def close(self) -> None:
        pass

    async def wait_closed(self) -> None:
        pass

    def _reply(self, op: int, val: int = 0, data: bytes = b"", status: int = 0) -> None:
        body = data + bytes([status, 0, 0, 0])
        self.reader.feed_data(_slip(struct.pack("<BBHI", 1, op, len(body), val) + body))

    def _handle(self, frame: bytes) -> None:
        direction, op, size, chk = struct.unpack("<BBHI", frame[:8])
        data = frame[8:]
        assert direction == 0 and size == len(data), "malformed request"
        if not self.in_bootloader:
            return  # the app ignores the loader's frames
        self.commands.append(op)
        if op == 0x08:  # SYNC: eight answers
            assert data == b"\x07\x07\x12\x20" + b"\x55" * 32
            for _ in range(8):
                self._reply(op, val=0x12345678)
        elif op == 0x0A:  # READ_REG
            (addr,) = struct.unpack("<I", data)
            self._reply(op, val=self.regs.get(addr, 0))
        elif op == 0x14:  # GET_SECURITY_INFO
            if not self.security_info:
                self._reply(op, status=1)  # ROM: unsupported
                return
            self._reply(op, data=struct.pack("<IBBBBBBBBII", 0, 0, 0, 0, 0, 0, 0, 0, 0, self.chip_id, 0))
        elif op == 0x0D:  # SPI_ATTACH
            assert len(data) == 8
            self._reply(op)
        elif op == 0x10:  # FLASH_DEFL_BEGIN
            self.begin_params = data
            _write_size, _blocks, block_size, offset = struct.unpack("<IIII", data[:16])
            self.block_size = block_size
            self._defl = zlib.decompressobj()
            self._defl_offset, self._defl_written = offset, 0
            self._reply(op)
        elif op == 0x11:  # FLASH_DEFL_DATA
            length, _seq, _, _ = struct.unpack("<IIII", data[:16])
            block = data[16 : 16 + length]
            assert length <= self.block_size, "a block larger than announced"
            self.frame_sizes.append(self._last_frame_size)
            check = 0xEF
            for byte in block:
                check ^= byte
            if check != chk:
                self._reply(op, status=1)
                return
            assert self._defl is not None
            out = self._defl.decompress(block)
            start = self._defl_offset + self._defl_written
            self.flash[start : start + len(out)] = out
            self._defl_written += len(out)
            self._reply(op)
        elif op == 0x13:  # SPI_FLASH_MD5: 32 hex characters from the ROM
            addr, size, _, _ = struct.unpack("<IIII", data)
            self._reply(op, data=hashlib.md5(self.flash[addr : addr + size]).hexdigest().encode())
        elif op == 0x12:  # FLASH_DEFL_END
            self._reply(op)
        else:
            self._reply(op, status=1)


async def _no_sleep(_: float) -> None:
    await asyncio.sleep(0)


async def _connected(rom: FakeRom) -> EspRom:
    esp = EspRom(rom.reader, rom, sleep=_no_sleep, timeout=0.2)
    await esp.connect()
    return esp


def test_chip_id_is_the_mac_as_2x_names_the_display() -> None:
    """2.x: "OD" + (efuse MAC as a little-endian word >> 24) & 0xFFFFFF."""
    assert chip_id_from_mac(MAC_S3) == "4064C9"


async def test_connect_resets_into_the_bootloader_and_syncs() -> None:
    rom = FakeRom()
    await _connected(rom)

    assert rom.in_bootloader
    assert rom.commands[0] == 0x08


async def test_an_esp32_s3_is_detected_with_its_mac() -> None:
    rom = FakeRom()
    esp = await _connected(rom)

    chip = await esp.identify()

    assert chip.name == "ESP32-S3"
    assert chip.mac == MAC_S3
    assert chip.chip_id == "4064C9"


async def test_a_classic_esp32_is_detected_by_its_magic_register() -> None:
    """GET_SECURITY_INFO is unsupported on the ESP32: its magic register names it."""
    rom = FakeRom(chip_id=None, security_info=False)
    esp = await _connected(rom)

    chip = await esp.identify()

    assert chip.name == "ESP32"
    assert chip.mac == MAC_S3


async def test_flashing_writes_the_image_and_checks_its_md5() -> None:
    rom = FakeRom()
    esp = await _connected(rom)
    image = random.Random(1).randbytes(5000) + b"\xff" * 5000  # compresses to several 1 KiB blocks
    seen: list[float] = []

    await esp.identify()
    await esp.flash(0x0, image, on_progress=seen.append)

    assert bytes(rom.flash[: len(image)]) == image
    assert rom.commands.count(0x11) > 1
    assert 0x13 in rom.commands  # the MD5 check ran
    assert seen[-1] == 100.0
    assert len(rom.begin_params) == 20  # S3: the extra "encrypted" word


async def test_a_classic_esp32_flash_begin_has_no_extra_word() -> None:
    rom = FakeRom(chip_id=None, security_info=False)
    esp = await _connected(rom)

    await esp.identify()
    await esp.flash(0x0, b"\x00" * 100)

    assert len(rom.begin_params) == 16


async def test_a_board_that_never_answers_is_an_error() -> None:
    rom = FakeRom()
    rom.transport = FakeTransportIgnoringPins(rom)
    esp = EspRom(rom.reader, rom, sleep=_no_sleep, timeout=0.05, attempts=2)

    with pytest.raises(EspRomError, match="bootloader"):
        await esp.connect()


class FakeTransportIgnoringPins(FakeTransport):
    """A bridge without the auto-reset circuit: the lines change, the chip does not."""

    async def set_modem_pins(self, *, dtr: bool | None = None, rts: bool | None = None) -> None:
        self.rom.pins.append((dtr, rts))


async def test_flashing_in_small_blocks_keeps_every_frame_within_a_proxys_write() -> None:
    """An ESPHome USB serial proxy passes about 256 bytes per write: blocks of 96 stay under it."""
    rom = FakeRom()
    esp = EspRom(rom.reader, rom, sleep=_no_sleep, timeout=0.2, block_size=96)
    await esp.connect()
    image = random.Random(2).randbytes(3000)

    await esp.identify()
    await esp.flash(0x0, image)

    assert rom.block_size == 96
    assert bytes(rom.flash[: len(image)]) == image
    assert max(rom.frame_sizes) <= 256
