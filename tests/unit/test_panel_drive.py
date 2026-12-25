"""Length-prefixed config packets (types 0x80+) and the panel drive data they carry (0xAE-0xB1)."""

from __future__ import annotations

import dataclasses
import json
import logging
import struct
import zlib

import pytest
from test_config_json_roundtrip import _base_config, _display

from opendisplay import ColorScheme, GlobalConfig
from opendisplay.models import config_from_json, config_to_json
from opendisplay.models.panel_drive import (
    COLOR_SCHEME_INHERIT,
    LUT_SLOT_NONE,
    MODE_SEQ_COMPRESSED,
    PACKET_TYPE_DISPLAY_CALIBRATION,
    PACKET_TYPE_DISPLAY_LUT,
    PACKET_TYPE_DISPLAY_MODE,
    PACKET_TYPE_DISPLAY_PANEL,
    DisplayCalibration,
    DisplayLut,
    DisplayMode,
    DisplayPanel,
    DriveModeExt,
    DriveModeFlags,
    LengthPrefixedPacket,
    _crc16_ccitt_false,
)
from opendisplay.protocol.config_parser import parse_config_response
from opendisplay.protocol.config_serializer import calculate_config_crc, serialize_config

# ─── Packet bodies, built field by field from the firmware struct layouts ────


def _mode_body(
    *,
    index: int = 1,
    name: bytes = b"colour16",
    scheme: int = 10,
    passes: int = 3,
    sequence: bytes = b"\x02\x12\x00\x00\x00",
    compressed: bool = False,
    tail: bytes = b"",
) -> bytes:
    """``compressed`` stores ``sequence`` as-is under seq_len bit 15: pass it already deflated."""
    lut_slots = bytes([0, 1, 1]) + bytes([LUT_SLOT_NONE]) * 5
    vsn1 = bytes([0, 20, 65, 0, 0, 0, 0, 0])
    seq_len = len(sequence) | (MODE_SEQ_COMPRESSED if compressed else 0)
    head = struct.pack("<BB12sBBbbB8s8sH", 0, index, name, scheme, passes, -5, 32, 1, lut_slots, vsn1, seq_len)
    assert len(head) == 37
    return head + sequence + tail


def _deflate(data: bytes) -> bytes:
    """Raw DEFLATE with a 1024 B window, as Firmware_Unified's pdlib.py stores a sequence."""
    compressor = zlib.compressobj(9, zlib.DEFLATED, -10)
    return compressor.compress(data) + compressor.flush()


def _lut_body(data: bytes = bytes(range(64)), *, slot: int = 1, crc: int | None = None) -> bytes:
    return struct.pack("<BBH", 0, slot, _crc16_ccitt_false(data) if crc is None else crc) + data


def _calibration_body() -> bytes:
    entries = [(0x0002, 3047, 870, 458), (0x0013, 879, -1546, 774)]
    return struct.pack("<BBBB", 0, 1, 0x01, len(entries)) + b"".join(struct.pack("<Hhhh", *e) for e in entries)


def _panel_body(sleep_sequence: bytes = b"\x01\x02\x00\x00") -> bytes:
    head = struct.pack("<BBBHH4sBB", 0, 0x03, 1, 30000, 250, bytes([0, 1, 3, 2]), 2, len(sleep_sequence))
    assert len(head) == 13
    return head + sleep_sequence


_PACKETS = [
    LengthPrefixedPacket(0, PACKET_TYPE_DISPLAY_PANEL, _panel_body()),
    LengthPrefixedPacket(0, PACKET_TYPE_DISPLAY_MODE, _mode_body()),
    LengthPrefixedPacket(1, PACKET_TYPE_DISPLAY_LUT, _lut_body()),
    LengthPrefixedPacket(0, PACKET_TYPE_DISPLAY_CALIBRATION, _calibration_body()),
    LengthPrefixedPacket(7, 0xC4, b"a type nobody has defined yet"),
]


def _config(packets: list[LengthPrefixedPacket] | None = None) -> GlobalConfig:
    config = _base_config(displays=[_display()])
    return dataclasses.replace(config, length_prefixed_packets=list(_PACKETS if packets is None else packets))


def _reparse(config: GlobalConfig) -> GlobalConfig:
    return parse_config_response(serialize_config(config))


# ─── The length-prefixed range ───────────────────────────────────────────────


def test_packet_wire_format() -> None:
    assert LengthPrefixedPacket(3, 0xB1, b"\xaa\xbb\xcc").to_bytes() == b"\x03\xb1\x03\x00\xaa\xbb\xcc"


def test_packets_survive_a_binary_round_trip_in_order(caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level(logging.WARNING):
        back = _reparse(_config())

    assert back.length_prefixed_packets == _PACKETS
    assert back.unparsed_tail == b""
    assert caplog.records == []  # an unknown 0x80+ type is skippable by design, not a warning


def test_serialized_packets_follow_every_legacy_packet() -> None:
    blob = serialize_config(_config())
    tail = b"".join(packet.to_bytes() for packet in _PACKETS)

    assert blob[-2 - len(tail) : -2] == tail  # last thing before the CRC


def test_a_legacy_packet_after_a_length_prefixed_one_is_still_parsed() -> None:
    """The length lets the parser step over a 0x80+ packet instead of stopping at it."""
    plain = serialize_config(_config(packets=[]))
    header, body, crc = plain[:3], plain[3:-2], plain[-2:]
    first_packet_size = 2 + 22  # system_config
    spliced = body[:first_packet_size] + _PACKETS[-1].to_bytes() + body[first_packet_size:]

    back = parse_config_response(header + spliced + crc)

    assert back.length_prefixed_packets == [_PACKETS[-1]]
    assert back.displays and back.power is not None


def test_truncated_packet_is_kept_as_unparsed_tail(caplog: pytest.LogCaptureFixture) -> None:
    plain = serialize_config(_config(packets=[]))
    truncated = bytes([0, 0xB1, 200, 0]) + b"only a few bytes"

    with caplog.at_level(logging.WARNING):
        back = parse_config_response(plain[:-2] + truncated + plain[-2:])

    assert back.length_prefixed_packets == []
    assert back.unparsed_tail == truncated
    assert "Truncated length-prefixed packet 0xb1" in caplog.text


def test_packets_survive_a_json_round_trip() -> None:
    exported = json.loads(json.dumps(config_to_json(_config())))

    back = config_from_json(exported)

    assert back.length_prefixed_packets == _PACKETS
    assert serialize_config(back) == serialize_config(_config())


def test_json_without_packets_has_no_extra_key() -> None:
    assert "length_prefixed_packets" not in config_to_json(_config(packets=[]))


@pytest.mark.parametrize(
    "entries",
    [
        "0xb1",  # not a list
        [{"number": 0, "id": "177"}],  # no body
        [{"number": 0, "id": "177", "body": "0xzz"}],  # body is not hex
        [{"number": 0, "id": "32", "body": "0x00"}],  # a legacy type is not length-prefixed
        [{"number": 256, "id": "177", "body": "0x00"}],  # number does not fit a byte
    ],
)
def test_malformed_json_packets_are_rejected(entries: object) -> None:
    exported = config_to_json(_config(packets=[]))
    exported["length_prefixed_packets"] = entries

    with pytest.raises(ValueError, match="length_prefixed_packets"):
        config_from_json(exported)


# ─── Panel drive data ────────────────────────────────────────────────────────


def test_display_mode() -> None:
    (mode,) = _config().display_modes

    assert (mode.instance_number, mode.mode_index, mode.name) == (0, 1, "colour16")
    assert (mode.passes, mode.temp_min_c, mode.temp_max_c, mode.temp_policy) == (3, -5, 32, 1)
    assert mode.lut_slots == (0, 1, 1)  # one per pass; the unused slots are dropped
    assert mode.vsn1 == (0, 20, 65)
    assert mode.sequence == b"\x02\x12\x00\x00\x00"
    assert mode.color_scheme_enum == 10  # BWRY16: a scheme the library has no enum member for


def test_display_mode_inflates_a_compressed_sequence_and_keeps_its_tail_apart() -> None:
    """Structs 2.8: seq_len bit 15 = raw DEFLATE; the mode tail follows the stored bytes."""
    sequence = b"\x02\x12\x00\x00\x00" * 40
    tail = bytes([1, 0x01, 2, 0xFF])
    body = _mode_body(sequence=_deflate(sequence), compressed=True, tail=tail)

    mode = DisplayMode.from_body(body)

    assert mode.sequence == sequence
    assert mode.sequence_compressed
    assert not DisplayMode.from_body(_mode_body(tail=tail)).sequence_compressed


@pytest.mark.parametrize(
    ("stored", "match"),
    [
        (b"\xff\xff\xff\xff", "does not inflate"),
        (_deflate(b"\x02\x12\x00\x00\x00" * 40)[:-2], "truncated"),
        (_deflate(bytes(1025)), "past 1024"),  # the firmware's whole-sequence buffer
        (_deflate(b""), "nothing"),
        (b"", "truncated"),
    ],
)
def test_a_compressed_sequence_the_firmware_would_not_inflate_is_refused(stored: bytes, match: str) -> None:
    with pytest.raises(ValueError, match=match):
        DisplayMode.from_body(_mode_body(sequence=stored, compressed=True))


def test_a_compressed_sequence_may_fill_the_firmware_buffer_exactly() -> None:
    assert len(DisplayMode.from_body(_mode_body(sequence=_deflate(bytes(1024)), compressed=True)).sequence) == 1024


def test_a_full_mode_tail_is_read() -> None:
    """Structs 2.9: [ext_version][mode_flags][budget_cost][scrub_before][hold_mask][held_k_code][rect_align]."""
    tail = bytes([1, 0x07, 2, 3, 0x08, 2, 16]) + b"\xaa"  # a later version's byte, left alone
    ext = DisplayMode.from_body(_mode_body(tail=tail)).ext

    assert ext == DriveModeExt(
        flags=DriveModeFlags.EXPERIMENTAL | DriveModeFlags.AREA | DriveModeFlags.FAST,
        budget_cost=2,
        scrub_before=3,
        hold_mask=0x08,
        held_k_code=2,
        rect_align=16,
    )
    assert ext.experimental and ext.takes_rect


def test_a_short_tail_reads_its_missing_fields_as_none() -> None:
    """Shipped presets carry the 4-byte form; a tail may end after mode_flags."""
    assert DisplayMode.from_body(_mode_body(tail=bytes([1, 0x01, 2, 0xFF]))).ext == DriveModeExt(
        flags=DriveModeFlags.EXPERIMENTAL, budget_cost=2, scrub_before=None, hold_mask=0, held_k_code=None, rect_align=8
    )
    only_flags = DriveModeExt.from_tail(bytes([1, 0x02]))
    assert only_flags is not None and only_flags.takes_rect and only_flags.rect_align == 8
    version_only = DriveModeExt.from_tail(bytes([1]))
    assert version_only is not None and version_only.flags == 0 and not version_only.takes_rect


def test_none_values_in_a_tail_read_as_none() -> None:
    ext = DriveModeExt.from_tail(bytes([1, 0, 0, 0xFF, 0xFF, 0xFF, 0]))

    assert ext is not None
    assert (ext.scrub_before, ext.hold_mask, ext.held_k_code, ext.rect_align) == (None, 0, None, 8)
    assert ext.budget_cost == 0  # a stock or scrub mode, which resets the count: not "none"


def test_no_tail_or_another_version_is_no_ext() -> None:
    assert DisplayMode.from_body(_mode_body()).ext is None
    assert DisplayMode.from_body(_mode_body(tail=bytes([2, 0x06, 0, 0xFF]))).ext is None  # the device ignores it too


def test_reserved_flag_bits_are_kept() -> None:
    ext = DriveModeExt.from_tail(bytes([1, 0x0A]))

    assert ext is not None and int(ext.flags) == 0x0A and DriveModeFlags.AREA in ext.flags


def test_the_tail_follows_a_compressed_sequence() -> None:
    sequence = b"\x02\x12\x00\x00\x00" * 40
    mode = DisplayMode.from_body(
        _mode_body(sequence=_deflate(sequence), compressed=True, tail=bytes([1, 0x04, 0, 0xFF]))
    )

    assert mode.sequence == sequence
    assert mode.ext is not None and mode.ext.flags == DriveModeFlags.FAST


def test_display_mode_scheme_inherits_or_names_a_known_scheme() -> None:
    assert DisplayMode.from_body(_mode_body(scheme=COLOR_SCHEME_INHERIT)).color_scheme_enum is None
    assert DisplayMode.from_body(_mode_body(scheme=3)).color_scheme_enum is ColorScheme.BWRY


def test_display_lut_checks_its_crc() -> None:
    (lut,) = _config().display_luts

    assert (lut.instance_number, lut.lut_slot, lut.data) == (0, 1, bytes(range(64)))
    assert lut.crc_valid
    assert not DisplayLut.from_body(_lut_body(crc=0x1234)).crc_valid


def test_crc_matches_the_ccitt_false_check_value() -> None:
    assert _crc16_ccitt_false(b"123456789") == 0x29B1


def test_display_calibration() -> None:
    (calibration,) = _config().display_calibrations

    assert (calibration.instance_number, calibration.mode_index, calibration.measured) == (0, 1, True)
    first, last = calibration.entries
    assert (first.lab_l, first.lab_a, first.lab_b) == (30.47, 8.7, 4.58)
    assert last.lab_a == -15.46  # signed
    # codes 0x0013 = 0b01_00_11: pass 0 -> 3, pass 1 -> 0, pass 2 -> 1
    assert [last.code_for_pass(p) for p in range(3)] == [3, 0, 1]


def test_display_panel() -> None:
    (panel,) = _config().display_panels

    assert panel.busy_usable and panel.lut_supported
    assert (panel.busy_idle_level, panel.busy_timeout_ms, panel.busy_fixed_delay_ms) == (1, 30000, 250)
    assert panel.code_map == (0, 1, 3, 2)
    assert panel.mode_count == 2
    assert panel.sleep_sequence == b"\x01\x02\x00\x00"


@pytest.mark.parametrize(
    ("decode", "body"),
    [
        (DisplayMode.from_body, _mode_body()[:20]),  # shorter than the head
        (DisplayMode.from_body, _mode_body()[:-1]),  # shorter than its declared sequence
        (DisplayLut.from_body, b"\x00\x01"),
        (DisplayCalibration.from_body, _calibration_body()[:-3]),  # last entry cut short
        (DisplayPanel.from_body, _panel_body()[:-1]),
    ],
)
def test_short_bodies_are_rejected(decode, body: bytes) -> None:
    with pytest.raises(ValueError, match="too short"):
        decode(body)


def test_a_malformed_packet_is_skipped_but_still_written_back(caplog: pytest.LogCaptureFixture) -> None:
    broken = LengthPrefixedPacket(0, PACKET_TYPE_DISPLAY_MODE, b"\x00\x01")
    config = _config(packets=[broken, _PACKETS[1]])

    with caplog.at_level(logging.WARNING):
        modes = config.display_modes

    assert [mode.name for mode in modes] == ["colour16"]
    assert "Ignoring malformed config packet 0xae" in caplog.text
    assert _reparse(config).length_prefixed_packets == [broken, _PACKETS[1]]


def test_a_config_without_panel_drive_data_has_empty_views() -> None:
    config = _config(packets=[])

    assert config.display_modes == config.display_luts == config.display_calibrations == config.display_panels == []


# ─── Corrections against the Firmware_Unified header ─────────────────────────


_FINDMY_BODY = bytes(range(128))


def _with_findmy(config: GlobalConfig) -> bytes:
    """Serialize ``config`` and splice a FindMy packet (0x2D, 128 bytes) in before the 0x80+ packets."""
    raw = serialize_config(config)
    first_lp = raw.index(config.length_prefixed_packets[0].to_bytes())
    spliced = raw[:first_lp] + bytes([0, 0x2D]) + _FINDMY_BODY + raw[first_lp:-2]
    return spliced + calculate_config_crc(spliced).to_bytes(2, "little")


def test_findmy_packet_does_not_hide_the_packets_after_it() -> None:
    raw = _with_findmy(_config())

    config = parse_config_response(raw)

    assert config.unparsed_tail == b""
    assert config.findmy_config_raw == bytes([0, 0x2D]) + _FINDMY_BODY
    assert [m.name for m in config.display_modes] == ["colour16"]  # the mode declared after the FindMy packet


def test_findmy_packet_is_written_back_before_the_length_prefixed_packets() -> None:
    raw = _with_findmy(_config())

    assert serialize_config(parse_config_response(raw)) == raw


def test_findmy_packet_survives_a_json_round_trip() -> None:
    config = parse_config_response(_with_findmy(_config()))

    restored = config_from_json(json.loads(json.dumps(config_to_json(config))))

    assert restored.findmy_config_raw == config.findmy_config_raw


def test_action_table_and_display_controllers_are_exposed_raw() -> None:
    action = LengthPrefixedPacket(0, 0xB2, b"\x01\x02\x03")
    empty = LengthPrefixedPacket(1, 0xB2, b"")
    controllers = [LengthPrefixedPacket(0, 0xB3, bytes(12)), LengthPrefixedPacket(1, 0xB3, bytes(range(12)))]
    config = _reparse(_config([*_PACKETS, empty, action, *controllers]))

    assert config.action_table == action
    assert config.display_controllers == controllers


def test_config_without_action_table_or_controller_has_none() -> None:
    config = _reparse(_config())

    assert config.action_table is None
    assert config.display_controllers == []


def test_two_findmy_packets_both_survive_a_round_trip() -> None:
    """A config that breaks the singleton rule still loses nothing on a read-modify-write."""
    base = _config()
    raw = serialize_config(base)
    first_lp = raw.index(base.length_prefixed_packets[0].to_bytes())
    second = bytes([1, 0x2D]) + bytes(reversed(range(128)))
    same_number = bytes([0, 0x2D]) + bytes([0xAB]) * 128
    body = raw[:first_lp] + bytes([0, 0x2D]) + _FINDMY_BODY + second + same_number + raw[first_lp:-2]
    spliced = body + calculate_config_crc(body).to_bytes(2, "little")

    config = parse_config_response(spliced)

    assert config.findmy_config_raw == bytes([0, 0x2D]) + _FINDMY_BODY + second + same_number
    assert serialize_config(config) == spliced
