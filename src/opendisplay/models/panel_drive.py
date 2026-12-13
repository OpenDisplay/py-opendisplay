"""Panel drive data: the length-prefixed config packets 0xAE-0xB1.

Firmware that drives its panel from config (rather than a compiled-in panel
table) stores the recipe in four packet types from the length-prefixed range
(``0x80``-``0xFF``, see :class:`LengthPrefixedPacket`):

- ``0xAE`` display_mode — one drive mode of a display: its name, what it
  renders, how many passes it takes, its temperature window, and the drive
  sequence the firmware executes.
- ``0xAF`` display_lut — one waveform slot.
- ``0xB0`` display_calibration — the measured palette of a mode. Host-only: the
  device skips it; it exists so a host can quantise against measured colour.
- ``0xB1`` display_panel — BUSY-line behaviour, the 4-colour code map, and the
  sleep sequence.

Each packet body is a fixed head followed by one variable tail. The heads are
modelled here; drive sequences and waveform data are kept as opaque bytes,
because the firmware executes them and the host has no use for their contents.

These are read-only views. The bytes that are written back to a device are the
packets themselves (``GlobalConfig.length_prefixed_packets``), untouched.

Layout source: ``shared/protocol/opendisplay_structs.h`` in OpenDisplay/Firmware_Unified.
The same range also carries ``0xB2`` action_table and ``0xB3`` display_controller, which this
library keeps raw (see ``GlobalConfig.action_table`` and ``GlobalConfig.display_controllers``).
"""

from __future__ import annotations

import struct
import zlib
from collections.abc import Sequence
from dataclasses import dataclass
from enum import IntFlag
from typing import ClassVar, Final, Self

from .enums import ColorScheme

PACKET_TYPE_DISPLAY_MODE = 0xAE
PACKET_TYPE_DISPLAY_LUT = 0xAF
PACKET_TYPE_DISPLAY_CALIBRATION = 0xB0
PACKET_TYPE_DISPLAY_PANEL = 0xB1
PACKET_TYPE_ACTION_TABLE = 0xB2
PACKET_TYPE_DISPLAY_CONTROLLER = 0xB3
PACKET_TYPE_DISPLAY_CANDIDATE = 0xB4
PACKET_TYPE_DISPLAY_ALT = 0xB5
PANEL_CANDIDATE_TYPES = frozenset({PACKET_TYPE_DISPLAY_CANDIDATE, PACKET_TYPE_DISPLAY_ALT})

#: First packet type of the length-prefixed range.
LENGTH_PREFIXED_MIN_TYPE = 0x80

#: ``display_mode.color_scheme`` value meaning "use the display's own scheme".
COLOR_SCHEME_INHERIT = 0xFF

#: ``display_mode.lut_slot`` value meaning "no custom waveform for this pass".
LUT_SLOT_NONE = 0xFF
#: ``display_lut.lut_slot`` bits 3..0: the slot id ``display_mode.lut_slots`` names (structs 2.8).
LUT_SLOT_ID_MASK = 0x0F

#: ``lut_slot[0]`` of a built-in controller's mode (no sequence) that draws nothing: the frame it
#: carries becomes the controller's record of the glass (od_drive_app.h, the ask).
NATIVE_LOAD_STATE = 0xFE

MAX_PASSES = 8

#: ``display_mode.seq_len`` bit 15: the sequence is stored as a raw DEFLATE stream (structs 2.8).
MODE_SEQ_COMPRESSED = 0x8000

#: ``display_mode.seq_len`` bits 14..0: the stored length of the sequence, compressed or not.
MODE_SEQ_LEN_MASK = 0x7FFF

#: The display_mode tail version (its first byte) this library reads; another version is ignored.
DRIVE_MODE_EXT_VERSION = 1

#: ``DriveModeExt.rect_align`` when the tail stores 0 or ends before it.
DRIVE_MODE_RECT_ALIGN_DEFAULT = 8

#: The most a compressed sequence may inflate to: the firmware inflates it whole into a buffer of
#: at most this size (``OD_LUT_MAX_BYTES``) and treats a mode that does not fit as absent.
MODE_SEQ_INFLATE_MAX = 1024


@dataclass(frozen=True)
class LengthPrefixedPacket:
    """One config packet from the length-prefixed range, kept verbatim.

    Packet types ``0x80``-``0xFF`` carry an explicit body length, so a reader
    can step over a type it does not know. On the wire a packet is
    ``[number:1][packet_type:1][length:2 LE][body]``.
    """

    number: int  # packet index within the config, as the device stored it
    packet_type: int
    body: bytes

    HEADER_SIZE: ClassVar[int] = 4

    def to_bytes(self) -> bytes:
        """Serialize the packet, header included."""
        return bytes([self.number, self.packet_type]) + len(self.body).to_bytes(2, "little") + self.body


def _order_panel_candidates(packets: Sequence[LengthPrefixedPacket]) -> list[LengthPrefixedPacket]:
    """Move candidates past the last 0xAE–0xB3, preserving order within both groups."""
    boundary = next(
        (
            i + 1
            for i in reversed(range(len(packets)))
            if PACKET_TYPE_DISPLAY_MODE <= packets[i].packet_type <= PACKET_TYPE_DISPLAY_CONTROLLER
        ),
        0,
    )
    prefix = packets[:boundary]
    return (
        [p for p in prefix if p.packet_type not in PANEL_CANDIDATE_TYPES]
        + [p for p in prefix if p.packet_type in PANEL_CANDIDATE_TYPES]
        + list(packets[boundary:])
    )


def _crc16_ccitt_false(data: bytes) -> int:
    """CRC-16/CCITT-FALSE (init 0xFFFF, poly 0x1021), the config CRC."""
    crc = 0xFFFF
    for byte in data:
        crc ^= byte << 8
        for _ in range(8):
            crc = ((crc << 1) ^ 0x1021) & 0xFFFF if crc & 0x8000 else (crc << 1) & 0xFFFF
    return crc


def _require(body: bytes, size: int, name: str) -> None:
    if len(body) < size:
        raise ValueError(f"{name} body too short: {len(body)} bytes (need at least {size})")


def inflate_mode_sequence(stored: bytes) -> bytes:
    """Inflate a compressed display_mode sequence the way the firmware does.

    ``stored`` is a raw DEFLATE stream (RFC 1951, no zlib header). The firmware inflates it
    whole into a buffer of :data:`MODE_SEQ_INFLATE_MAX` bytes and treats the mode as absent when
    the stream does not inflate, is cut short, inflates to nothing or does not fit.

    Raises:
        ValueError: In each of those cases
    """
    inflater = zlib.decompressobj(wbits=-10)
    try:
        sequence = inflater.decompress(stored, MODE_SEQ_INFLATE_MAX)
    except zlib.error as err:
        raise ValueError(f"compressed drive sequence does not inflate: {err}") from err
    if inflater.unconsumed_tail:
        raise ValueError(f"compressed drive sequence inflates past {MODE_SEQ_INFLATE_MAX} bytes")
    if not inflater.eof:
        raise ValueError("compressed drive sequence is truncated")
    if not sequence:
        raise ValueError("compressed drive sequence inflates to nothing")
    return sequence


class DriveModeFlags(IntFlag):
    """``mode_flags`` of a display_mode tail (structs 2.9). Bits 3-7 are reserved."""

    EXPERIMENTAL = 0x01  # host only: not a stock mode; offer it as experimental
    AREA = 0x02  # takes a RECT; the mode's own waveform, drawn only inside it, no prior on the wire
    FAST = 0x04  # takes a RECT with a differential waveform that draws against the prior


@dataclass(frozen=True)
class DriveModeExt:
    """The version-1 tail of a display_mode packet (structs 2.9): bytes after the stored sequence.

    A tail may end after any field from ``mode_flags`` on; a field it leaves out reads as its
    "none", and so do the values the spec gives that meaning. Only ``mode_flags`` and
    ``rect_align`` are read by the device; the rest is for the host.
    """

    flags: DriveModeFlags
    budget_cost: int | None  # units of the panel's update budget one update uses; 0 = stock/scrub (resets it)
    scrub_before: int | None  # mode_index to run right before pass 1
    hold_mask: int  # bit n = frame code n leaves a pixel as it is; 0 = none
    held_k_code: int | None  # code for an unchanged pixel whose prior code is 0 (black)
    rect_align: int  # x and w of a RECT write are multiples of this

    _NONE: ClassVar[int] = 0xFF

    @property
    def experimental(self) -> bool:
        """Not a stock mode: offer it only as experimental."""
        return DriveModeFlags.EXPERIMENTAL in self.flags

    @property
    def takes_rect(self) -> bool:
        """Whether the mode draws on a rectangle (AREA or FAST)."""
        return bool(self.flags & (DriveModeFlags.AREA | DriveModeFlags.FAST))

    @classmethod
    def from_tail(cls, tail: bytes) -> Self | None:
        """Parse the bytes after a display_mode's stored sequence.

        Returns ``None`` for no tail, or one of another ``ext_version`` (which the device ignores
        too). Bytes past the last field this version knows are left for later versions.
        """
        if not tail or tail[0] != DRIVE_MODE_EXT_VERSION:
            return None

        def field(offset: int) -> int | None:
            return tail[offset] if offset < len(tail) else None

        flags, budget, scrub, hold, held_k, align = (field(i) for i in range(1, 7))
        return cls(
            flags=DriveModeFlags(flags or 0),
            budget_cost=budget,
            scrub_before=None if scrub in (None, cls._NONE) else scrub,
            hold_mask=0 if hold in (None, cls._NONE) else hold,
            held_k_code=None if held_k in (None, cls._NONE) else held_k,
            rect_align=align or DRIVE_MODE_RECT_ALIGN_DEFAULT,
        )


TEMP_POLICY_SUBSTITUTE: Final = 1  # DisplayMode.temp_policy: outside the window the device runs mode 0


@dataclass(frozen=True)
class DisplayMode:
    """One drive mode of a display (packet 0xAE)."""

    instance_number: int  # display this mode belongs to
    mode_index: int  # id a host names when starting a transfer in this mode
    name: str  # e.g. "full", "fast", "16colour"
    color_scheme: int  # what the mode renders; COLOR_SCHEME_INHERIT = the display's scheme
    passes: int  # frames one transfer streams (1..8)
    temp_min_c: int
    temp_max_c: int
    temp_policy: int  # what the device does outside the window: 0 advisory, 1 substitute, 2 reject
    lut_slots: tuple[int, ...]  # waveform slot per pass; LUT_SLOT_NONE = none
    vsn1: tuple[int, ...]  # per-pass waveform byte-3 patch value; 0 = none
    sequence: bytes  # encoded drive sequence, executed by the firmware (inflated when stored compressed)
    sequence_compressed: bool = False  # whether the packet stores ``sequence`` deflated (seq_len bit 15)
    ext: DriveModeExt | None = None  # the version-1 tail; None = none, so the mode takes no rectangle

    _HEAD: ClassVar[struct.Struct] = struct.Struct("<BB12sBBbbB8s8sH")

    @property
    def color_scheme_enum(self) -> ColorScheme | int | None:
        """The scheme this mode renders: an enum, a raw int the library does not know, or None to inherit."""
        if self.color_scheme == COLOR_SCHEME_INHERIT:
            return None
        try:
            return ColorScheme.from_value(self.color_scheme)
        except ValueError:
            return self.color_scheme

    @classmethod
    def from_body(cls, body: bytes) -> Self:
        """Parse a display_mode packet body.

        A sequence stored compressed (``seq_len`` bit 15) is inflated, so ``sequence`` is always
        the steps the firmware executes. The bytes after the stored sequence are the mode tail
        (``ext``).

        Raises:
            ValueError: If the body is shorter than its head or its declared sequence, or a
                compressed sequence does not inflate (see :func:`inflate_mode_sequence`)
        """
        _require(body, cls._HEAD.size, "display_mode")
        instance, index, name, scheme, passes, t_min, t_max, policy, slots, vsn1, seq_len = cls._HEAD.unpack_from(body)
        stored_len = seq_len & MODE_SEQ_LEN_MASK
        _require(body, cls._HEAD.size + stored_len, "display_mode")
        compressed = bool(seq_len & MODE_SEQ_COMPRESSED)
        stored = body[cls._HEAD.size : cls._HEAD.size + stored_len]
        used = min(passes, MAX_PASSES)
        return cls(
            instance_number=instance,
            mode_index=index,
            name=name.split(b"\x00", 1)[0].decode("ascii", errors="replace"),
            color_scheme=scheme,
            passes=passes,
            temp_min_c=t_min,
            temp_max_c=t_max,
            temp_policy=policy,
            lut_slots=tuple(slots[:used]),
            vsn1=tuple(vsn1[:used]),
            sequence=inflate_mode_sequence(stored) if compressed else stored,
            sequence_compressed=compressed,
            ext=DriveModeExt.from_tail(body[cls._HEAD.size + stored_len :]),
        )


@dataclass(frozen=True)
class DisplayLut:
    """One waveform slot (packet 0xAF)."""

    instance_number: int
    lut_slot: int  # id referenced by DisplayMode.lut_slots
    crc16: int  # CRC-16/CCITT-FALSE over ``data``
    data: bytes  # the waveform, at the size the panel's register holds

    _HEAD: ClassVar[struct.Struct] = struct.Struct("<BBH")

    @property
    def crc_valid(self) -> bool:
        """Whether ``data`` matches its CRC. Firmware treats a failing slot as absent."""
        return _crc16_ccitt_false(self.data) == self.crc16

    @classmethod
    def from_body(cls, body: bytes) -> Self:
        """Parse a display_lut packet body.

        Raises:
            ValueError: If the body is shorter than its head
        """
        _require(body, cls._HEAD.size, "display_lut")
        instance, slot, crc16 = cls._HEAD.unpack_from(body)
        return cls(instance_number=instance, lut_slot=slot, crc16=crc16, data=body[cls._HEAD.size :])


@dataclass(frozen=True)
class CalibrationEntry:
    """One renderable colour of a mode: the panel codes that produce it and its measured CIELAB."""

    codes: int  # packed panel codes, pass p in bits [b*p+b-1:b*p], b = DisplayCalibration.code_bits
    lab_l: float
    lab_a: float
    lab_b: float

    def code_for_pass(self, pass_index: int, code_bits: int = 2) -> int:
        """The panel code this colour uses in pass ``pass_index`` (0-based), ``code_bits`` wide.

        ``code_bits`` is the calibration's (``DisplayCalibration.code_bits``). These are panel
        codes already; never apply ``DisplayPanel.code_map`` to them.
        """
        return (self.codes >> (code_bits * pass_index)) & ((1 << code_bits) - 1)


@dataclass(frozen=True)
class DisplayCalibration:
    """The measured palette of one drive mode (packet 0xB0, host-only)."""

    instance_number: int
    mode_index: int  # the DisplayMode this palette belongs to
    flags: int
    entries: tuple[CalibrationEntry, ...]

    _HEAD: ClassVar[struct.Struct] = struct.Struct("<BBBB")
    # codes is unsigned; L*, a* and b* are signed int16 (x100), as the firmware header documents them.
    _ENTRY: ClassVar[struct.Struct] = struct.Struct("<Hhhh")
    _FLAG_MEASURED: ClassVar[int] = 0x01
    _FLAG_CODES_3BIT: ClassVar[int] = 0x02  # structs 2.4: 3-bit codes (BWGBRY), at most 5 passes
    _FLAG_CODES_4BIT: ClassVar[int] = 0x04  # structs 2.10: 4-bit codes (GRAY16), at most 4 passes
    _FLAG_ABS_WHITE: ClassVar[int] = 0x08  # structs 2.13: the paper white's absolute Lab follows
    _KNOWN_FLAGS: ClassVar[int] = _FLAG_MEASURED | _FLAG_CODES_3BIT | _FLAG_CODES_4BIT | _FLAG_ABS_WHITE

    @property
    def measured(self) -> bool:
        """True if the colours were measured on this unit; False if they are nominal placeholders."""
        return bool(self.flags & self._FLAG_MEASURED)

    @property
    def code_bits(self) -> int | None:
        """How wide one pass's panel code is in each entry's ``codes``: 2, 3 or 4 bits.

        ``None`` when the flags set a bit this library does not know, or both code widths: the
        structs say a host that does not know a flag must not use the palette.
        """
        flags = self.flags
        if flags & ~self._KNOWN_FLAGS or (flags & self._FLAG_CODES_3BIT and flags & self._FLAG_CODES_4BIT):
            return None
        if flags & self._FLAG_CODES_4BIT:
            return 4
        return 3 if flags & self._FLAG_CODES_3BIT else 2

    @property
    def max_passes(self) -> int:
        """How many passes the 16-bit ``codes`` hold at this code width (0 when it is unknown)."""
        bits = self.code_bits
        return 0 if bits is None else 16 // bits

    def codes_for_pass(self, pass_index: int) -> tuple[int, ...]:
        """Each entry's panel code in pass ``pass_index``, in entry order.

        Raises:
            ValueError: The flags leave the code width unknown (see ``code_bits``).
        """
        bits = self.code_bits
        if bits is None:
            raise ValueError(f"cal_flags 0x{self.flags:02x} of mode {self.mode_index} leave the code width unknown")
        return tuple(entry.code_for_pass(pass_index, bits) for entry in self.entries)

    @classmethod
    def from_body(cls, body: bytes) -> Self:
        """Parse a display_calibration packet body.

        Raises:
            ValueError: If the body is shorter than its head or its declared entries
        """
        _require(body, cls._HEAD.size, "display_calibration")
        instance, mode_index, flags, count = cls._HEAD.unpack_from(body)
        _require(body, cls._HEAD.size + count * cls._ENTRY.size, "display_calibration")
        entries = tuple(
            CalibrationEntry(codes, lab_l / 100, lab_a / 100, lab_b / 100)
            for codes, lab_l, lab_a, lab_b in (
                cls._ENTRY.unpack_from(body, cls._HEAD.size + i * cls._ENTRY.size) for i in range(count)
            )
        )
        return cls(instance_number=instance, mode_index=mode_index, flags=flags, entries=entries)


@dataclass(frozen=True)
class DisplayPanel:
    """Per-panel drive properties (packet 0xB1)."""

    instance_number: int
    flags: int
    busy_idle_level: int  # pin level meaning not-busy
    busy_timeout_ms: int  # poll ceiling when BUSY is usable
    busy_fixed_delay_ms: int  # blind wait when it is not
    code_map: tuple[int, int, int, int]  # logical colour index -> panel 2-bit code (4-colour path)
    mode_count: int  # how many display_mode packets belong to this display
    sleep_sequence: bytes  # encoded sleep sequence, executed by the firmware

    _HEAD: ClassVar[struct.Struct] = struct.Struct("<BBBHH4sBB")
    _FLAG_BUSY_USABLE: ClassVar[int] = 0x01
    _FLAG_LUT_SUPPORTED: ClassVar[int] = 0x02
    _FLAG_GRAY4_MAP: ClassVar[int] = 0x04  # OD_PANEL_FLAG_GRAY4_MAP (structs 2.15)

    @property
    def busy_usable(self) -> bool:
        """Whether the BUSY line can be polled (otherwise the firmware waits ``busy_fixed_delay_ms``)."""
        return bool(self.flags & self._FLAG_BUSY_USABLE)

    @property
    def lut_supported(self) -> bool:
        """Whether the panel honours a custom waveform."""
        return bool(self.flags & self._FLAG_LUT_SUPPORTED)

    @property
    def gray4_map(self) -> bool:
        """Whether ``code_map`` also maps GRAY4 levels (0 black .. 3 white) to codes (structs 2.15).

        Clear on every 0xB1 written before 2.15, which holds the BWRY default 00 01 02 03 there.
        """
        return bool(self.flags & self._FLAG_GRAY4_MAP)

    @classmethod
    def from_body(cls, body: bytes) -> Self:
        """Parse a display_panel packet body.

        Raises:
            ValueError: If the body is shorter than its head or its declared sleep sequence
        """
        _require(body, cls._HEAD.size, "display_panel")
        instance, flags, idle, timeout, delay, code_map, mode_count, sleep_len = cls._HEAD.unpack_from(body)
        _require(body, cls._HEAD.size + sleep_len, "display_panel")
        return cls(
            instance_number=instance,
            flags=flags,
            busy_idle_level=idle,
            busy_timeout_ms=timeout,
            busy_fixed_delay_ms=delay,
            code_map=(code_map[0], code_map[1], code_map[2], code_map[3]),
            mode_count=mode_count,
            sleep_sequence=body[cls._HEAD.size : cls._HEAD.size + sleep_len],
        )
