"""Named-store admission, recovery guidance and configuration evidence."""

from dataclasses import replace
from functools import partial

import pytest
from PIL import Image
from test_drive_write import ALPHA
from test_panel_drive import _mode_body

from opendisplay import (
    ColorScheme,
    FlashInfo,
    FlashSlotAvailability,
    FlashSlotRole,
    FlashSlotState,
    FlashStoreDiagnostic,
    FlashStoreStatus,
    FlashTemperatureSource,
    ImageEncodingError,
    ProtocolError,
)
from opendisplay.device import named_store
from opendisplay.device.named_store import (
    NamedStorePayload,
    NamedStorePlan,
    check_replacement,
    diagnostic_message,
    replay_config_evidence,
    store_identity_changes,
)
from opendisplay.encoding.compression import FIRMWARE_ZLIB_WINDOW_BITS, compress_image_data
from opendisplay.exceptions import FrameLayoutError
from opendisplay.models.ident import IDENT_FLAG_BUILTIN_DRIVER, DeviceIdent, FirmwareTarget
from opendisplay.models.panel_drive import (
    LUT_SLOT_ID_MASK,
    PACKET_TYPE_DISPLAY_ALT,
    PACKET_TYPE_DISPLAY_LUT,
    PACKET_TYPE_DISPLAY_MODE,
    PACKET_TYPE_DISPLAY_PANEL,
    DriveModeFlags,
    LengthPrefixedPacket,
)
from opendisplay.protocol.slots import parse_flash_slot_detail

_RAW = FlashInfo(True, 5, 4096, 24576, None)
_SD = replace(_RAW, backend=1)
_IDENT = DeviceIdent(13, FirmwareTarget.ESP32, ())
_CONFIG = replace(ALPHA, displays=[replace(ALPHA.displays[0], pixel_width=8, pixel_height=2, transmission_modes=1)])
_FREE = parse_flash_slot_detail(bytes.fromhex("00 4E 02 FF 00 02 00 00 00 01 00 00 00 00 00 00 00 00 7F 7F"), 2)
_HEAD = parse_flash_slot_detail(bytes.fromhex("00 4E 02 FC 01 02 01 03 0A 00 0C DA 8D 35 FC D9 02 9A 14 1D"), 2)


def _with_mode(body):
    packets = [packet for packet in _CONFIG.length_prefixed_packets if packet.packet_type != PACKET_TYPE_DISPLAY_MODE]
    return replace(_CONFIG, length_prefixed_packets=[*packets, LengthPrefixedPacket(0, PACKET_TYPE_DISPLAY_MODE, body)])


def _plan(config=_CONFIG, ident=_IDENT, info=_RAW, *, allow_experimental=False):
    return NamedStorePlan.from_config(
        config, ident, info, "colour16", compress=True, allow_experimental=allow_experimental
    )


@pytest.mark.parametrize(
    ("body", "message"),
    [
        (_mode_body(index=0), "nonzero drive mode"),
        (_mode_body(passes=1), "2 to 8 passes"),
        (_mode_body(sequence=b""), "sequence-driven mode"),
        (_mode_body(tail=bytes([1, DriveModeFlags.FAST])), "replay independently"),
        (_mode_body(tail=bytes.fromhex("01 00 02")), "replay independently"),
        (_mode_body(tail=bytes.fromhex("01 00 00 04")), "replay independently"),
    ],
)
def test_named_plan_rejects_invalid_or_prior_dependent_modes(body, message):
    with pytest.raises(ValueError, match=message):
        _plan(_with_mode(body))


def test_native_panel_and_invalid_temperature_policy_are_refused():
    with pytest.raises(ValueError, match="sequence-driven mode"):
        _plan(ident=replace(_IDENT, flags=IDENT_FLAG_BUILTIN_DRIVER))
    body = _mode_body()
    with pytest.raises(ValueError, match="Invalid temperature policy"):
        _plan(_with_mode(body[:18] + bytes([3]) + body[19:]))


def test_experimental_mode_requires_opt_in_and_reports_it(caplog):
    config = _with_mode(_mode_body(tail=bytes([1, DriveModeFlags.EXPERIMENTAL])))
    with pytest.raises(ValueError, match="allow_experimental=True"):
        _plan(config)
    assert _plan(config, allow_experimental=True).mode.name == "colour16"
    assert "Storing an experimental drive mode 'colour16'" in caplog.text


def test_named_plan_rejects_unsupported_layout_and_legacy_split_scheme():
    display = replace(_CONFIG.displays[0], frame_scan=1)
    with pytest.raises(FrameLayoutError, match="does not advertise support for this frame layout"):
        _plan(replace(_CONFIG, displays=[display]), ident=replace(_IDENT, proto_minor=8))
    with pytest.raises(FrameLayoutError, match="cannot use scheme"):
        _plan(_with_mode(_mode_body(scheme=ColorScheme.BWGBRY_SPLIT)))


def test_named_plan_rejects_total_beyond_wire_width():
    config = _with_mode(_mode_body(passes=8))
    display = replace(config.displays[0], pixel_width=65535, pixel_height=65535)
    with pytest.raises(ImageEncodingError, match="wire size limit"):
        _plan(replace(config, displays=[display]))


@pytest.mark.parametrize(
    ("info", "ident", "message"),
    [
        (replace(_SD, capacity=51), _IDENT, "exceeds the SD store capacity"),
        (replace(_RAW, slot_stride=35), _IDENT, "exceeds the raw store slot payload"),
        (replace(_RAW, slot_stride=259), replace(_IDENT, fw_target=FirmwareTarget.NRF52840), "exceeds the raw store"),
    ],
)
def test_named_plan_applies_backend_header_allowance(info, ident, message):
    with pytest.raises(ImageEncodingError, match=message):
        _plan(ident=ident, info=info)
    if info.backend == 1:
        assert _plan(ident=ident, info=replace(info, capacity=52)).total == 12
    else:
        assert _plan(ident=ident, info=replace(info, slot_stride=info.slot_stride + 1)).total == 12


def test_restrictive_replay_warns_on_stale_temperature_without_blocking(caplog):
    plan = _plan(_with_mode(_mode_body()))
    plan.warn_temperature(_FREE)
    assert not caplog.records
    plan.warn_temperature(replace(_FREE, temperature_source=FlashTemperatureSource.UNKNOWN_OR_STALE))
    assert "Playback waits for a usable reading inside its qualified range" in caplog.text


def _render_bytes(frames, image, _config, _mode):
    return frames, image


def test_named_payload_verifies_rendered_length_before_compression():
    plan = _plan()
    render = partial(_render_bytes, bytes(plan.total - 1))
    with pytest.raises(ImageEncodingError, match="Multi-pass renderer returned 11 bytes, expected 12"):
        NamedStorePayload.render(render, Image.new("RGB", (8, 2)), _CONFIG, plan)


def _bad_adler(stream):
    return stream[:-1] + bytes([stream[-1] ^ 1])


@pytest.mark.parametrize(
    ("damage", "message"),
    [
        (_bad_adler, "invalid zlib stream"),
        (lambda stream: stream + b"\x00", "did not encode exactly the rendered bytes"),
        (lambda stream: stream[:-1], "did not encode exactly the rendered bytes"),
    ],
)
def test_named_payload_rejects_stream_errors_after_a_valid_header(monkeypatch, damage, message):
    plan = _plan()
    frames = bytes(range(plan.total))
    stream = compress_image_data(frames, window_bits=FIRMWARE_ZLIB_WINDOW_BITS)
    monkeypatch.setattr(named_store, "compress_image_data", lambda frame, **kwargs: damage(stream))
    with pytest.raises(ImageEncodingError, match=message):
        NamedStorePayload.render(partial(_render_bytes, frames), Image.new("RGB", (8, 2)), _CONFIG, plan)


def test_sd_restart_needs_a_matching_reservation_and_normal_arm_needs_free_space():
    plan = _plan(info=_SD)
    reservation = replace(
        _FREE,
        state=FlashSlotState.BAD,
        availability=FlashSlotAvailability.SD_RESERVATION,
        mode=plan.mode.mode_index,
        passes=plan.mode.passes,
        scheme=plan.scheme,
    )
    with pytest.raises(ProtocolError, match="no matching unfinished SD reservation"):
        check_replacement([replace(reservation, scheme=ColorScheme.MONO)], _SD, plan, restart=True)
    with pytest.raises(ProtocolError, match="an explicit erase is required"):
        check_replacement([reservation], _SD, plan, restart=False)


def test_raw_group_with_conflicting_member_identity_is_occupied():
    plan = _plan()
    member = replace(_HEAD, index=3, state=FlashSlotState.MEMBER, role=FlashSlotRole.MEMBER)
    other_group = replace(member, index=4, fingerprint=member.fingerprint ^ 1)
    with pytest.raises(ProtocolError, match="run at slot 2 overlaps occupied slots"):
        check_replacement([_HEAD, member, other_group], _RAW, plan, restart=False)


@pytest.mark.parametrize(
    ("status", "arg", "message"),
    [
        (FlashStoreStatus.RECOVERY_BLOCKED, 1, "Correct the key or media access fault"),
        (FlashStoreStatus.RECOVERY_BLOCKED, 2, "Restore a valid matching config"),
        (FlashStoreStatus.RECOVERY_BLOCKED, 3, "preserve the store for inspection"),
        (FlashStoreStatus.RECOVERY_BLOCKED, 4, "Restore the original flash part"),
        (FlashStoreStatus.RECOVERY_BLOCKED, 5, "preserve it and try a valid matching config"),
        (FlashStoreStatus.UNKNOWN_VERSION, 0x7E, "version 0x7E; use compatible firmware"),
        (FlashStoreStatus.NORMAL, 0, "Indexed detail could not confirm multi-pass image storage"),
        (
            FlashStoreStatus.NAMED_UNSUPPORTED,
            0,
            "Multi-pass image storage is unavailable with this medium or firmware build",
        ),
    ],
)
def test_unmounted_backend_diagnostic_preserves_evidence(status, arg, message):
    assert message in diagnostic_message(FlashStoreDiagnostic(status, arg), None)


def test_config_identity_treats_non_map_schemes_and_missing_display_conservatively():
    mono = replace(_CONFIG, displays=[replace(_CONFIG.displays[0], color_scheme=ColorScheme.MONO)])
    gray = replace(_CONFIG, displays=[replace(_CONFIG.displays[0], color_scheme=ColorScheme.GRAYSCALE_4)])
    suggestion = FlashStoreDiagnostic(FlashStoreStatus.MAP_ONLY_CHANGE, 0xE4)
    assert "installed map unavailable" in diagnostic_message(suggestion, mono)
    assert "installed map (" in diagnostic_message(suggestion, gray)
    assert not store_identity_changes(mono, replace(mono, displays=[replace(mono.displays[0], rotation=2)]))
    assert store_identity_changes(mono, gray)
    assert store_identity_changes(mono, replace(mono, displays=[]))
    assert store_identity_changes(mono, replace(mono, unparsed_tail=b"\xaa"))


def test_replay_evidence_includes_effective_binding_and_excludes_unrelated_luts():
    evidence = replay_config_evidence(_CONFIG, 1)
    assert evidence is not None
    _, _, _, luts, alternate = evidence
    assert luts.keys() == {0, 1}
    untouched = LengthPrefixedPacket(0, PACKET_TYPE_DISPLAY_LUT, bytes([0, 2, 0, 0, 0x55]))
    config = replace(_CONFIG, length_prefixed_packets=[*_CONFIG.length_prefixed_packets, untouched])
    assert replay_config_evidence(config, 1) == evidence
    alt = LengthPrefixedPacket(0, PACKET_TYPE_DISPLAY_ALT, b"\x00\xa5")
    config = replace(config, length_prefixed_packets=[*config.length_prefixed_packets, alt])
    assert replay_config_evidence(config, 1) == (*evidence[:-1], (*alternate, (alt.packet_type, alt.body)))


def test_replay_evidence_refuses_incomplete_or_unreadable_records():
    assert replay_config_evidence(replace(_CONFIG, unparsed_tail=b"\xae"), 1) is None
    assert replay_config_evidence(_CONFIG, 255) is None
    packets = _CONFIG.length_prefixed_packets
    no_panel = [packet for packet in packets if packet.packet_type != PACKET_TYPE_DISPLAY_PANEL]
    assert replay_config_evidence(replace(_CONFIG, length_prefixed_packets=no_panel), 1) is None
    assert replay_config_evidence(_with_mode(b"\x00\x01"), 1) is None
    no_referenced_lut = [
        packet
        for packet in packets
        if not (packet.packet_type == PACKET_TYPE_DISPLAY_LUT and packet.body[1] & LUT_SLOT_ID_MASK == 1)
    ]
    assert replay_config_evidence(replace(_CONFIG, length_prefixed_packets=no_referenced_lut), 1) is None
