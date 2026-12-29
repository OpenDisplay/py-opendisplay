"""Planning and applying the migration of a config to firmware 3.0 drive data (od-v3.js planMigration)."""

from __future__ import annotations

import dataclasses
import json
import struct
from importlib.resources import files
from pathlib import Path
from typing import Any

import pytest
from test_profile import FW2, FW3, IDENT_NEEDS_MIGRATION, _config, _display

from opendisplay.models.config import GlobalConfig, ManufacturerData
from opendisplay.models.enums import ColorScheme, ICType
from opendisplay.models.firmware import FirmwareVersion
from opendisplay.models.ident import FirmwareTarget
from opendisplay.models.panel_drive import DisplayMode, LengthPrefixedPacket
from opendisplay.models.profile import build_profile
from opendisplay.panels import PanelDatabase, PanelEntry, TargetClass
from opendisplay.panels.migration import (
    MigrationPlan,
    apply_migration,
    check_fits,
    plan_migration,
    plan_move,
    without_experimental_modes,
)
from opendisplay.protocol.config_parser import parse_config_response
from opendisplay.protocol.config_serializer import serialize_config
from opendisplay.protocol.responses import parse_read_ident

DB = PanelDatabase.load()
ALPHA_CONFIG = parse_config_response(
    (Path(__file__).parent.parent / "fixtures" / "configs" / "bg22_alpha_drive_packets.bin").read_bytes()
)
# ESP32 identities: flags 0x29, max_config 600 / max_seq_steps 896; and max_seq_steps 3.
IDENT_MAX_CONFIG_600 = parse_read_ident(bytes.fromhex("0046040100295802800303"))
IDENT_MAX_STEPS_3 = parse_read_ident(bytes.fromhex("004604010029a00f030003"))
# BG22 identity: max_config 3120, max_seq_steps 128, no WINDOW/FILL escape (firmware before 3.3.0).
IDENT_BG22_NO_WINDOW = parse_read_ident(bytes.fromhex("004604030029300c800000"))
GLASS_PANEL = 0x001E  # glass on the default class
EQUIVALENT_PANEL = 0x0045  # EP397_800x480, "equivalent", not seen on glass


def _esp32(panel_ic_type: int = EQUIVALENT_PANEL, **overrides: object) -> GlobalConfig:
    """A 2.x ESP32 config for one panel, without drive data."""
    return _config(displays=[_display(panel_ic_type=panel_ic_type)], **overrides)


def _legacy_part(config: GlobalConfig) -> bytes:
    """The serialized legacy packets (0x00-0x7F): everything before the length-prefixed range."""
    blob = serialize_config(dataclasses.replace(config, length_prefixed_packets=[]))
    return blob[3:-2]


def test_2x_config_on_3_0_gets_the_panels_drive_packets() -> None:
    config = _esp32()
    plan = plan_migration(config, build_profile(FW3, config, IDENT_NEEDS_MIGRATION), DB)

    assert isinstance(plan, MigrationPlan)
    assert (plan.needed, plan.blocked) == (True, False)
    assert plan.reason == "config has no drive packets (carried over from 2.x)"
    assert plan.target_class is TargetClass.DEFAULT
    assert plan.add == DB.entry_for(EQUIVALENT_PANEL, TargetClass.DEFAULT).packets  # type: ignore[union-attr]
    assert (plan.remove, plan.remap_panel_ic_type) == ((), None)

    migrated = apply_migration(config, plan)

    assert migrated.display_modes[0].mode_index == 0
    assert migrated.length_prefixed_packets == list(plan.add)
    # Legacy packets are written back byte for byte.
    assert serialize_config(migrated)[3 : 3 + len(_legacy_part(config))] == _legacy_part(config)


def test_running_migrate_twice_is_harmless() -> None:
    config = _esp32()
    migrated = apply_migration(config, plan_migration(config, build_profile(FW3, config, None), DB))

    again = plan_migration(migrated, build_profile(FW3, migrated, None), DB)

    assert (again.needed, again.blocked, again.reason) == (False, False, "already has drive data")


def test_not_a_3_0_device_needs_nothing() -> None:
    config = _esp32()
    plan = plan_migration(config, build_profile(FW2, config, None), DB)

    assert (plan.needed, plan.blocked, plan.reason) == (False, False, "not a 3.x device")


def test_already_migrated_config_needs_nothing() -> None:  # Review Focus 3
    plan = plan_migration(ALPHA_CONFIG, build_profile(FW3, ALPHA_CONFIG, None), DB)

    assert (plan.needed, plan.blocked, plan.reason) == (False, False, "already has drive data")
    assert plan.target_class is TargetClass.BG22
    assert (plan.add, plan.remove) == ((), ())


def test_unknown_panel_blocks() -> None:  # Review Focus 1
    config = _esp32(panel_ic_type=768)
    plan = plan_migration(config, build_profile(FW3, config, None), DB)

    assert (plan.needed, plan.blocked) == (True, True)
    assert plan.reason == (
        "No 3.x drive data exists for panel_ic_type 768 yet. The display stays blank on 3.x firmware until it does."
    )
    assert plan.add == ()


def test_entry_too_large_for_the_device_blocks() -> None:  # Review Focus 2
    config = _esp32()
    plan = plan_migration(config, build_profile(FW3, config, IDENT_MAX_CONFIG_600), DB)

    assert (plan.needed, plan.blocked) == (True, True)
    assert "600" in plan.reason and "bytes" in plan.reason


def test_entry_with_more_steps_than_the_device_allows_blocks() -> None:  # Review Focus 2: identity limits win
    config = _esp32()
    plan = plan_migration(config, build_profile(FW3, config, IDENT_MAX_STEPS_3), DB)

    assert plan.blocked
    assert "limit 3" in plan.reason


def test_equivalent_panel_asks_for_confirmation() -> None:
    for panel, expected in ((EQUIVALENT_PANEL, True), (GLASS_PANEL, False)):
        config = _esp32(panel_ic_type=panel)
        plan = plan_migration(config, build_profile(FW3, config, None), DB)

        assert plan.needed and not plan.blocked
        assert plan.needs_confirmation is expected


def test_it8951_board_gets_its_controller_packet_and_modes() -> None:  # Review Focus 4
    config = _esp32(panel_ic_type=3000)
    plan = plan_migration(config, build_profile(FW3, config, None), DB)

    assert (plan.needed, plan.blocked) == (True, False)
    assert plan.reason == "add the IT8951 display controller packet (0xB3)"
    assert [p.packet_type for p in plan.add] == [0xB3] + [0xAE] * 13 + [0xB0] * 8  # its modes, palettes
    assert plan.needs_confirmation is False
    migrated = apply_migration(config, plan)
    assert [p.packet_type for p in migrated.length_prefixed_packets] == [p.packet_type for p in plan.add]


def test_it8951_board_that_has_its_controller_packet_needs_nothing() -> None:
    config = _esp32(panel_ic_type=3000)
    migrated = apply_migration(config, plan_migration(config, build_profile(FW3, config, None), DB))

    plan = plan_migration(migrated, build_profile(FW3, migrated, None), DB)

    assert (plan.needed, plan.reason) == (False, "already has its display controller packet")


def test_it8951_board_drops_drive_packets_it_does_not_use() -> None:
    native = DB.native_controller_for(3000)
    assert native is not None
    stale = DB.entry_for(EQUIVALENT_PANEL, TargetClass.DEFAULT).packets  # type: ignore[union-attr]
    config = _esp32(panel_ic_type=3000, length_prefixed_packets=[*native.packets, *stale])

    plan = plan_migration(config, build_profile(FW3, config, None), DB)

    assert (plan.needed, plan.reason) == (True, "remove packets a native-controller panel does not use")
    assert plan.remove == stale and plan.add == ()


def test_it8951_board_on_another_target_blocks() -> None:
    config = _esp32(panel_ic_type=3000, system=dataclasses.replace(_config().system, ic_type=ICType.NRF52840))
    plan = plan_migration(config, build_profile(FW3, config, None), DB)

    assert (plan.needed, plan.blocked) == (True, True)
    assert plan.reason == "IT8951 panels are driven only by ESP32 firmware; this device is NRF52840."


def test_panel_override_replaces_existing_drive_packets() -> None:
    config = _esp32()
    migrated = apply_migration(config, plan_migration(config, build_profile(FW3, config, None), DB))
    old = tuple(migrated.length_prefixed_packets)

    plan = plan_migration(migrated, build_profile(FW3, migrated, None), DB, panel_ic_type=GLASS_PANEL)

    assert plan.needed and not plan.blocked
    assert plan.reason == "the display's panel becomes 0x001e, with its drive data"
    assert plan.remove == old
    assert plan.add == DB.entry_for(GLASS_PANEL, TargetClass.DEFAULT).packets  # type: ignore[union-attr]
    assert plan.remap_panel_ic_type == GLASS_PANEL
    assert apply_migration(migrated, plan).displays[0].panel_ic_type == GLASS_PANEL


def test_bg22_keeps_window_packets_from_fw_3_3() -> None:
    # Firmware 3.3.0 builds BG22 with WINDOW/FILL, so the default-class packets run there.
    default = DB.entry_for(EQUIVALENT_PANEL, TargetClass.DEFAULT).packets  # type: ignore[union-attr]
    system = dataclasses.replace(_config().system, ic_type=ICType.EFR32BG22)
    config = _esp32(system=system, length_prefixed_packets=list(default))

    plan = plan_migration(config, build_profile(FW3, config, None), DB)

    assert (plan.needed, plan.blocked, plan.target_class) == (False, False, TargetClass.BG22)


def test_bg22_without_window_cannot_take_window_packets() -> None:
    # An older BG22 reports no WINDOW/FILL escape (READ_IDENT escapes 0): the stored packets do not
    # run there and the database has none that do, so the plan blocks and says why.
    default = DB.entry_for(EQUIVALENT_PANEL, TargetClass.DEFAULT).packets  # type: ignore[union-attr]
    system = dataclasses.replace(_config().system, ic_type=ICType.EFR32BG22)
    config = _esp32(system=system, length_prefixed_packets=list(default))

    plan = plan_migration(config, build_profile(FW3, config, IDENT_BG22_NO_WINDOW), DB)

    assert (plan.needed, plan.blocked) == (True, True)
    assert "WINDOW/FILL" in plan.reason


def test_device_flag_forces_a_migration_of_present_drive_data() -> None:
    config = apply_migration(_esp32(), plan_migration(_esp32(), build_profile(FW3, _esp32(), None), DB))

    plan = plan_migration(config, build_profile(FW3, config, IDENT_NEEDS_MIGRATION), DB)

    assert (plan.needed, plan.reason) == (True, "device asked for migration")


def test_config_with_an_unparsed_tail_blocks() -> None:
    config = _esp32(unparsed_tail=b"\x00\x7d\x01\x02")
    plan = plan_migration(config, build_profile(FW3, config, None), DB)

    assert plan.blocked
    assert plan.reason == "the config has packets this library cannot read; migrate it with the website toolbox"


def test_no_config_and_no_panel_id_blocks() -> None:
    plan = plan_migration(None, build_profile(FW3, None, IDENT_NEEDS_MIGRATION), DB)

    assert (plan.needed, plan.blocked) == (True, True)
    assert plan.reason.startswith("no display configured")


def test_config_without_a_display_blocks_even_with_a_panel_id() -> None:
    config = _config(displays=[])
    plan = plan_migration(config, build_profile(FW3, config, None), DB, panel_ic_type=EQUIVALENT_PANEL)

    assert plan.blocked
    assert plan.reason.startswith("no display configured")
    assert "board-specific" in plan.reason and "backup" in plan.reason and "toolbox" in plan.reason


def test_panel_not_driven_by_drive_packets_needs_nothing() -> None:
    config = _esp32(panel_ic_type=1500)
    plan = plan_migration(config, build_profile(FW3, config, None), DB)

    assert (plan.needed, plan.blocked, plan.reason) == (False, False, "this panel is not driven by drive packets")


def test_nrf52811_config_from_2x_is_remapped_to_the_3_0_panel_id() -> None:
    system = dataclasses.replace(_config().system, ic_type=ICType.NRF52811)
    config = _config(system=system, displays=[_display(panel_ic_type=1001)])
    plan = plan_migration(config, build_profile(FW3, config, None), DB)

    assert plan.target_class is TargetClass.NRF52811
    assert (plan.needed, plan.blocked, plan.panel_ic_type, plan.remap_panel_ic_type) == (True, False, 0xE002, 0xE002)
    assert plan.add == DB.entry_for(0xE002, TargetClass.NRF52811).packets  # type: ignore[union-attr]

    migrated = apply_migration(config, plan)

    assert migrated.displays[0].panel_ic_type == 0xE002
    # The one rewritten field; every other legacy byte is unchanged.
    expected = dataclasses.replace(config, displays=[dataclasses.replace(config.displays[0], panel_ic_type=0xE002)])
    assert _legacy_part(migrated) == _legacy_part(expected)


def test_check_fits_uses_the_identity_limits() -> None:
    config = apply_migration(_esp32(), plan_migration(_esp32(), build_profile(FW3, _esp32(), None), DB))

    assert check_fits(config, build_profile(FW3, config, None)) == []
    assert any("limit 3" in p for p in check_fits(config, build_profile(FW3, config, IDENT_MAX_STEPS_3)))
    assert any("600" in p for p in check_fits(config, build_profile(FW3, config, IDENT_MAX_CONFIG_600)))


def test_apply_refuses_packets_that_do_not_run_on_the_target() -> None:
    config = _esp32()
    plan = plan_migration(config, build_profile(FW3, config, None), DB)
    bad = dataclasses.replace(plan, target_class=TargetClass.NRF52811)  # 0x0002 default packets use WINDOW

    with pytest.raises(ValueError, match="does not run on this target"):
        apply_migration(config, bad)


def test_apply_refuses_a_blocked_plan() -> None:
    config = _esp32(panel_ic_type=768)
    plan = plan_migration(config, build_profile(FW3, config, None), DB)

    with pytest.raises(ValueError, match="blocked"):
        apply_migration(config, plan)


def test_apply_keeps_packets_that_are_not_drive_data() -> None:
    other = LengthPrefixedPacket(number=0, packet_type=0xB2, body=b"\x01\x02")  # action table
    config = _esp32(length_prefixed_packets=[other])
    plan = plan_migration(config, build_profile(FW3, config, None), DB)

    assert other in apply_migration(config, plan).length_prefixed_packets


def _alternate(instance: int) -> list[LengthPrefixedPacket]:
    return [LengthPrefixedPacket(7, kind, bytes([instance, 0])) for kind in (0xB4, 0xB5)]


@pytest.mark.parametrize("two_displays", [False, True])
def test_replacing_drive_data_drops_only_its_own_alternate(two_displays: bool) -> None:
    entry = DB.entry_for(EQUIVALENT_PANEL, TargetClass.DEFAULT)
    assert entry is not None
    own = _alternate(0)
    config = _esp32(length_prefixed_packets=[*entry.packets, *own])
    other = []
    if two_displays:
        config.displays.append(_display(instance_number=1, panel_ic_type=EQUIVALENT_PANEL))
        other = [dataclasses.replace(p, body=b"\x01" + p.body[1:]) for p in entry.packets] + _alternate(1)
        config.length_prefixed_packets.extend(other)
    plan = plan_migration(config, build_profile(FW3, config, None), DB, panel_ic_type=EQUIVALENT_PANEL)

    assert not plan.blocked
    assert plan.remove == (*entry.packets, *own)
    written = apply_migration(config, plan).length_prefixed_packets
    assert all(p in written for p in other)
    assert all(p not in written for p in own)


def test_apply_drops_the_alternate_when_a_plan_only_lists_a_new_mode() -> None:
    config = _esp32(length_prefixed_packets=_alternate(0))
    plan = plan_migration(config, build_profile(FW3, config, None), DB)
    assert not plan.blocked
    mode = next(p for p in plan.add if p.packet_type == 0xAE)
    config.length_prefixed_packets.insert(0, mode)
    renamed = dataclasses.replace(mode, body=mode.body[:2] + b"F" + mode.body[3:])
    assert apply_migration(
        config, dataclasses.replace(plan, remove=(mode,), add=(renamed,))
    ).length_prefixed_packets == [renamed]


def test_alternates_follow_drive_actions_and_controllers() -> None:
    alternate = _alternate(1)
    actions = LengthPrefixedPacket(0, 0xB2, b"\x01\x02")
    controller = LengthPrefixedPacket(1, 0xB3, bytes([1]) + bytes(11))
    config = _esp32(length_prefixed_packets=[alternate[0], actions, alternate[1], controller])
    config.displays.append(_display(instance_number=1))
    assert parse_config_response(serialize_config(config)).length_prefixed_packets == [actions, controller, *alternate]
    plan = plan_migration(config, build_profile(FW3, config, None), DB)
    written = parse_config_response(serialize_config(apply_migration(config, plan)))
    assert written.length_prefixed_packets == [actions, controller, *plan.add, *alternate]


def _sticky(board_type: int = 9, board_index: int = 0, display_index: int = 0) -> GlobalConfig:
    return _config(
        manufacturer=ManufacturerData(
            1, board_type, 1, simple_config_driver_index=board_index, simple_config_display_index=display_index
        ),
        displays=[_display(panel_ic_type=0x0045, color_scheme=ColorScheme.MONO)],
    )


def _sticky_alternate() -> list[LengthPrefixedPacket]:
    presets = json.loads(files("opendisplay.panels").joinpath("panel_candidates.json").read_bytes())
    preset = next(p for p in presets if (p["board"], p["display"]) == ("reterminal-sticky", "ep397-800x480"))
    return [LengthPrefixedPacket(p["number"], p["id"], bytes.fromhex(p["body_hex"])) for p in preset["packets"]]


@pytest.mark.parametrize(("board_index", "display_index", "instance"), [(0, 0, 0), (20, 40, 0), (0, 0, 1)])
def test_sticky_move_and_migration_write_the_generated_preset(
    board_index: int, display_index: int, instance: int
) -> None:
    config = _sticky(board_index=board_index, display_index=display_index)
    config.displays[0].instance_number = instance
    if instance:
        # Earlier writers could stamp the preset for instance 0 even when only instance 1 exists.
        entry = DB.entry_for(EQUIVALENT_PANEL, TargetClass.DEFAULT)
        assert entry is not None
        config.length_prefixed_packets.extend((*entry.packets, *_alternate(0)))
    plan = plan_migration(config, build_profile(FW3, config, None), DB)
    assert plan_move(config, DB, firmware=FW3) == plan
    assert plan.needed and not plan.blocked
    assert plan.remove == tuple(config.length_prefixed_packets)

    written = parse_config_response(serialize_config(apply_migration(config, plan)))
    assert [m.mode_index for m in written.display_modes] == [0, 1, 2]
    alternate = [p for p in written.length_prefixed_packets if p.packet_type in (0xB4, 0xB5)]
    owner = bytes([instance])
    assert all(p.body[:1] == owner for p in written.length_prefixed_packets)
    assert all(p.body[2:3] == owner for p in alternate if p.packet_type == 0xB5)
    original = (
        [
            dataclasses.replace(
                p, body=b"\0" + (p.body[1:2] + b"\0" + p.body[3:] if p.packet_type == 0xB5 else p.body[1:])
            )
            for p in alternate
        ]
        if instance
        else alternate
    )
    assert original == _sticky_alternate()


@pytest.mark.parametrize("broken_sequence", [b"", b"\x00\x7f\x00\x00"], ids=["short", "unknown-escape"])
def test_migration_removes_orphaned_modes(broken_sequence: bytes) -> None:
    head = _mode(0).body[1:35] + struct.pack("<H", len(broken_sequence)) if broken_sequence else b""
    orphan = LengthPrefixedPacket(0, 0xAE, b"\x01" + head + broken_sequence)
    config = _esp32(length_prefixed_packets=[orphan, *_alternate(1)])
    plan = plan_move(config, DB)
    assert plan.needed and not plan.blocked
    assert plan.remove == tuple(config.length_prefixed_packets)
    assert apply_migration(config, plan).length_prefixed_packets == list(plan.add)


@pytest.mark.parametrize("with_alternate", [False, True])
def test_sticky_with_drive_data_needs_no_migration(with_alternate: bool) -> None:
    config = _sticky()
    config = apply_migration(config, plan_move(config, DB, firmware=FW3))
    if not with_alternate:
        config.length_prefixed_packets = [
            p for p in config.length_prefixed_packets if p.packet_type not in (0xB4, 0xB5)
        ]
    config.length_prefixed_packets.extend(_alternate(1))
    plan = plan_migration(config, build_profile(FW3, config, None), DB)
    assert not plan.needed and not plan.remove and not plan.add
    assert apply_migration(config, plan) is config


@pytest.mark.parametrize("mismatch", ["gray4_map", "code_map", "mode_tail", "mode_passes"])
def test_mismatching_default_omits_alternate_and_reports_removal(
    monkeypatch: pytest.MonkeyPatch, mismatch: str
) -> None:
    entry = DB.entry_for(EQUIVALENT_PANEL, TargetClass.DEFAULT)
    assert entry is not None
    panel, mode, *rest = entry.packets
    if mismatch == "gray4_map":
        panel = dataclasses.replace(panel, body=panel.body[:1] + bytes([panel.body[1] ^ 4]) + panel.body[2:])
    elif mismatch == "code_map":
        panel = dataclasses.replace(panel, body=panel.body[:7] + b"\x03" + panel.body[8:])
    elif mismatch == "mode_tail":
        mode = dataclasses.replace(mode, body=mode.body + b"\x02\x00")
    else:
        mode = dataclasses.replace(mode, body=mode.body[:15] + b"\x02" + mode.body[16:])
    monkeypatch.setattr(DB, "entry_for", lambda *_: dataclasses.replace(entry, packets=(panel, mode, *rest)))
    config = _sticky()
    config.length_prefixed_packets.extend(_alternate(0))
    plan = plan_migration(config, build_profile(FW3, config, None), DB)

    assert not plan.blocked and "Alternate panel data left out" in plan.reason
    assert plan.remove == tuple(_alternate(0))
    assert apply_migration(config, plan).length_prefixed_packets == [panel, mode, *rest]


@pytest.mark.parametrize("packet_type", [0xAE, 0xB1])
def test_alternate_checks_the_first_default_packet(monkeypatch: pytest.MonkeyPatch, packet_type: int) -> None:
    entry = DB.entry_for(EQUIVALENT_PANEL, TargetClass.DEFAULT)
    assert entry is not None
    good = next(p for p in entry.packets if p.packet_type == packet_type)
    offset, mask = (15, 3) if packet_type == 0xAE else (1, 4)
    bad = dataclasses.replace(
        good, body=good.body[:offset] + bytes([good.body[offset] ^ mask]) + good.body[offset + 1 :]
    )
    config = _sticky()
    for packets, expected in [((*entry.packets, bad), True), ((bad, *entry.packets), False)]:
        monkeypatch.setattr(DB, "entry_for", lambda *_, packets=packets: dataclasses.replace(entry, packets=packets))
        plan = plan_move(config, DB)
        assert not plan.blocked
        assert any(p.packet_type == 0xB4 for p in plan.add) is expected


@pytest.mark.parametrize("instance", [0, 1])
def test_only_a_same_display_controller_packet_prevents_an_alternate(instance: int) -> None:
    config = _sticky()
    config.displays.append(_display(instance_number=1))
    config.length_prefixed_packets.append(LengthPrefixedPacket(0, 0xB3, bytes([instance]) + bytes(11)))

    plan = plan_move(config, DB)
    assert not plan.blocked and not plan.remove
    assert any(p.packet_type == 0xB4 for p in plan.add) is bool(instance)
    assert ("controller packet (0xB3)" in plan.reason) is (instance == 0)


@pytest.mark.parametrize(
    ("section", "field", "value", "explains"),
    [
        ("manufacturer", "manufacturer_id", 3, False),
        ("manufacturer", "board_type", 8, False),
        ("manufacturer", "board_revision", 0, True),
        ("manufacturer", "simple_config_driver_index", 19, True),
        ("manufacturer", "simple_config_display_index", 39, True),
        ("system", "ic_type", ICType.ESP32_C6, True),
        ("profile", "target", FirmwareTarget.EFR32BG22, True),
        ("selection", "panel_ic_type", GLASS_PANEL, False),
        ("display", "panel_ic_type", GLASS_PANEL, True),
        ("display", "pixel_width", 799, True),
        ("display", "pixel_height", 479, True),
        ("display", "color_scheme", 5, True),
    ],
)
def test_alternate_requires_matching_board_and_panel_fields(
    section: str, field: str, value: int, explains: bool
) -> None:
    config = _sticky()
    panel = EQUIVALENT_PANEL
    if section == "display":
        setattr(config.displays[0], field, value)
    elif section == "selection":
        panel = value
    elif section != "profile":
        setattr(getattr(config, section), field, value)
    profile = build_profile(FW3, config, None)
    if section == "profile":
        profile = dataclasses.replace(profile, target=value)
        field = "drive class"

    plan = plan_migration(config, profile, DB, panel_ic_type=panel)
    assert plan.needed and not plan.blocked
    assert all(p.packet_type not in (0xB4, 0xB5) for p in plan.add)
    assert ("Alternate panel data left out" in plan.reason) is explains
    if explains:
        assert field in plan.reason


def test_sticky_alternate_counts_towards_the_device_size_limit() -> None:
    config = _sticky()
    other_board = _sticky(8)
    default = apply_migration(other_board, plan_move(other_board, DB))
    cap = len(serialize_config(default))
    assert IDENT_MAX_CONFIG_600 is not None
    ident = dataclasses.replace(IDENT_MAX_CONFIG_600, max_config=cap)
    plan = plan_migration(config, build_profile(FW3, config, ident), DB)

    assert plan.blocked and f"at most {cap} bytes" in plan.reason
    with pytest.raises(ValueError, match="blocked"):
        apply_migration(config, plan)


@pytest.mark.parametrize("size", [4001, 4097])
def test_sticky_move_refuses_an_oversized_write_without_read_ident(size: int) -> None:
    config = _sticky()
    base_size = len(serialize_config(apply_migration(config, plan_move(config, DB))))
    config.length_prefixed_packets.append(LengthPrefixedPacket(0, 0xFE, bytes(size - base_size - 4)))
    plan = plan_move(config, DB)
    assert plan.blocked and f"{size} bytes" in plan.reason


def test_sticky_alternate_counts_towards_the_firmware_index_but_the_probe_does_not() -> None:
    config = _sticky()
    indexed = sum(p.packet_type != 0xB4 for p in plan_move(config, DB).add)
    config.displays.append(_display(instance_number=1))
    config.length_prefixed_packets = [LengthPrefixedPacket(i, 0xB0, b"\x01") for i in range(32 - indexed)]
    assert not plan_move(config, DB).blocked
    config.length_prefixed_packets.append(LengthPrefixedPacket(0, 0xB2, b"\x00"))
    plan = plan_move(config, DB)
    assert plan.blocked and "33 packet index entries" in plan.reason


@pytest.mark.parametrize("target", [FirmwareTarget.ESP32, FirmwareTarget.NRF52840])
def test_controller_packet_uses_an_index_entry_only_on_esp32(target: FirmwareTarget) -> None:
    controller = LengthPrefixedPacket(0, 0xB3, bytes(12))
    config = _esp32(length_prefixed_packets=[*(_palette(i) for i in range(32)), controller])
    profile = dataclasses.replace(build_profile(FW3, config, None), target=target)
    problems = check_fits(config, profile)
    assert bool(problems) is (target == FirmwareTarget.ESP32)
    if problems:
        assert "33 packet index entries" in problems[0]


def test_it8951_controller_packet_is_replaced_when_the_firmware_does_not_use_it() -> None:
    # Identity flags 0x29: BUILTIN_DRIVER (0x04) clear, so the stored 0xB3 is not in force.
    native = DB.native_controller_for(3000)
    assert native is not None
    old = LengthPrefixedPacket(number=7, packet_type=0xB3, body=bytes(12))
    other = dataclasses.replace(old, body=b"\x01" + old.body[1:])
    config = _esp32(panel_ic_type=3000, length_prefixed_packets=[other, old])
    config.displays.append(_display(instance_number=1))

    plan = plan_migration(config, build_profile(FW3, config, IDENT_MAX_STEPS_3), DB)

    assert (plan.needed, plan.blocked) == (True, False)
    assert plan.remove == (old,)
    assert plan.add == native.packets
    assert other in apply_migration(config, plan).display_controllers


def test_naming_the_configured_panel_rewrites_its_drive_data() -> None:
    config = apply_migration(_esp32(), plan_migration(_esp32(), build_profile(FW3, _esp32(), None), DB))

    plan = plan_migration(config, build_profile(FW3, config, None), DB, panel_ic_type=EQUIVALENT_PANEL)

    assert (plan.needed, plan.blocked, plan.remap_panel_ic_type) == (True, False, None)
    assert plan.remove == tuple(config.length_prefixed_packets)
    assert plan.reason == "panel 0x0045 was named: its drive data is written again"


def test_a_block_without_an_identity_says_the_restrictive_class_was_assumed() -> None:  # review M5
    config = _esp32(panel_ic_type=768)
    unknown = dataclasses.replace(build_profile(FW3, config, None), target=None)

    plan = plan_migration(config, unknown, DB)

    assert plan.blocked and plan.target_class is TargetClass.BG22
    assert "identity could not be read" in plan.reason
    assert "identity" not in plan_migration(config, build_profile(FW3, config, None), DB).reason


# ── native controllers with their own modes (drive_presets schema_minor 6) ───
# Firmware_Unified main: the E1003's 0xB3, two of its native 0xAE modes (seq_len 0: gc16 AREA and
# du FAST) and the measured 0xB0 of mode 4.
_NATIVE_B3 = "00000105dc057f00080b1500"
_NATIVE_GC16 = "0001676331360000000000000000ff0100000002ffffffffffffff00000000000000000000010200ff00ff00"
_NATIVE_DU = "0004647500000000000000000000000100000001ffffffffffffff00000000000000000000010400ff00ff00"
_NATIVE_B0 = "0004000200009a0f4d00c0fe0100102700000000"


def _native_db() -> PanelDatabase:
    raw = {
        "panel_ic_type": 3000,
        "name": "ED103TC2_1872x1404",
        "board": "Seeed reTerminal E1003",
        "controller_class": "IT8951",
        "packets": [
            {"id": 0xB3, "body_hex": _NATIVE_B3},
            {"id": 0xAE, "body_hex": _NATIVE_GC16},
            {"id": 0xAE, "body_hex": _NATIVE_DU},
            {"id": 0xB0, "body_hex": _NATIVE_B0},
        ],
    }
    doc = {"schema": "opendisplay.drive_presets", "schema_version": 1, "schema_minor": 6, "caps": {}, "panels": {}}
    return PanelDatabase({**doc, "native_controllers": {"0x0BB8": raw}})


def test_native_controller_keeps_its_own_modes_and_palettes() -> None:
    native = _native_db().native_controller_for(3000)

    assert native is not None
    assert [(p.packet_type, p.body.hex()) for p in native.packets] == [
        (0xB3, _NATIVE_B3),
        (0xAE, _NATIVE_GC16),
        (0xAE, _NATIVE_DU),
        (0xB0, _NATIVE_B0),
    ]


def test_native_board_is_given_its_modes() -> None:
    db = _native_db()
    config = _esp32(panel_ic_type=3000)

    migrated = apply_migration(config, plan_migration(config, build_profile(FW3, config, None), db))

    assert [m.name for m in migrated.display_modes] == ["gc16", "du"]


def test_native_board_with_its_modes_needs_nothing() -> None:
    db = _native_db()
    config = _esp32(panel_ic_type=3000)
    migrated = apply_migration(config, plan_migration(config, build_profile(FW3, config, None), db))

    plan = plan_migration(migrated, build_profile(FW3, migrated, None), db)

    assert (plan.needed, plan.reason) == (False, "already has its display controller packet")


def test_native_board_drops_sequence_modes_but_keeps_its_own() -> None:
    db = _native_db()
    native = db.native_controller_for(3000)
    assert native is not None
    stale = DB.entry_for(EQUIVALENT_PANEL, TargetClass.DEFAULT).packets  # type: ignore[union-attr]
    config = _esp32(panel_ic_type=3000, length_prefixed_packets=[*native.packets, *stale])

    plan = plan_migration(config, build_profile(FW3, config, None), db)

    assert (plan.needed, plan.reason) == (True, "remove packets a native-controller panel does not use")
    assert set(plan.remove) == set(stale) and plan.add == ()


# ── experimental modes (0xAE tail bit 0): written by default, left out on request ──


def _mode(
    index: int, *, slots: tuple[int, ...] = (), experimental: bool = False, scrub: int = 0xFF
) -> LengthPrefixedPacket:
    """A display_mode body: one pass per slot (or one pass, no slot), a 1-byte sequence, a v1 tail."""
    passes = max(len(slots), 1)
    lut_slots = bytes(slots) + b"\xff" * (8 - len(slots))
    head = struct.pack(
        "<BB12sBBbbB8s8sH", 0, index, f"m{index}".encode(), 0xFF, passes, 0, 50, 0, lut_slots, bytes(8), 1
    )
    tail = bytes([1, 0x01 if experimental else 0x00, 0, scrub])
    return LengthPrefixedPacket(number=0, packet_type=0xAE, body=head + b"\x00" + tail)


def _lut(slot: int) -> LengthPrefixedPacket:
    return LengthPrefixedPacket(number=0, packet_type=0xAF, body=bytes([0, slot, 0, 0, 0xAA]))


def _palette(mode_index: int) -> LengthPrefixedPacket:
    return LengthPrefixedPacket(number=0, packet_type=0xB0, body=bytes([0, mode_index, 0x01, 0]))


_PANEL_B1 = LengthPrefixedPacket(number=0, packet_type=0xB1, body=bytes(13))


def test_without_experimental_modes_drops_the_modes_their_tables_and_palettes() -> None:
    stock, shared_table = _mode(0, slots=(0,)), _lut(0)
    packets = (
        _PANEL_B1,
        stock,
        _mode(1, slots=(1, 2), experimental=True),
        _mode(2, slots=(0,), experimental=True),  # shares the stock mode's table
        shared_table,
        _lut(1),
        _lut(0x80 | 2),  # bit 7: the table is stored deflated; the slot id is bits 0-3
        _palette(0),
        _palette(1),
    )

    kept, left_out = without_experimental_modes(packets)

    assert kept == (_PANEL_B1, stock, shared_table, _palette(0))
    assert left_out == ("m1", "m2")


def test_without_experimental_modes_keeps_a_mode_a_kept_mode_scrubs_with() -> None:
    packets = (_mode(0, scrub=1), _mode(1, slots=(3,), experimental=True), _lut(3))

    assert without_experimental_modes(packets) == (packets, ())


def test_without_experimental_modes_keeps_what_it_cannot_read() -> None:
    unreadable = LengthPrefixedPacket(number=0, packet_type=0xAE, body=b"\x00\x01")
    orphan_table = _lut(5)  # no mode names it: not ours to drop
    packets = (_mode(0), unreadable, orphan_table)

    assert without_experimental_modes(packets) == (packets, ())


def test_migration_writes_experimental_modes_unless_left_out() -> None:
    config = _esp32()
    profile = build_profile(FW3, config, IDENT_NEEDS_MIGRATION)
    entry = DB.entry_for(EQUIVALENT_PANEL, TargetClass.DEFAULT)
    assert entry is not None
    experimental = [
        m.name
        for m in (DisplayMode.from_body(p.body) for p in entry.packets if p.packet_type == 0xAE)
        if m.ext is not None and m.ext.experimental
    ]
    assert experimental  # the preset has at least one

    default = plan_migration(config, profile, DB)
    stock_only = plan_migration(config, profile, DB, experimental=False)

    assert default.add == entry.packets
    assert default.experimental_left_out == ()
    assert stock_only.experimental_left_out == tuple(experimental)
    assert stock_only.add == without_experimental_modes(entry.packets)[0]
    assert (stock_only.needed, stock_only.blocked) == (True, False)


# ── compressed sequences (structs 2.8): only firmware that inflates them gets them ──

SPECTRA_73 = 0x0023  # its experimental modes ship deflated in the 3.3.x presets
FW33: FirmwareVersion = {"major": 3, "minor": 3, "patch": 0, "sha": "0" * 40}


def _compressed_names(packets: tuple[LengthPrefixedPacket, ...]) -> tuple[str, ...]:
    modes = (DisplayMode.from_body(p.body) for p in packets if p.packet_type == 0xAE)
    return tuple(m.name for m in modes if m.sequence_compressed)


def test_firmware_before_3_3_is_not_given_modes_it_cannot_inflate() -> None:
    config = _esp32(SPECTRA_73)
    entry = DB.entry_for(SPECTRA_73, TargetClass.DEFAULT)
    assert entry is not None
    compressed = _compressed_names(entry.packets)
    assert compressed  # the preset has some

    plan = plan_migration(config, build_profile(FW3, config, IDENT_NEEDS_MIGRATION), DB)

    assert (plan.needed, plan.blocked) == (True, False)
    assert plan.unsupported_left_out == compressed
    assert _compressed_names(plan.add) == ()
    assert any(DisplayMode.from_body(p.body).mode_index == 0 for p in plan.add if p.packet_type == 0xAE)


def test_firmware_3_3_is_given_its_compressed_modes() -> None:
    config = _esp32(SPECTRA_73)

    plan = plan_migration(config, build_profile(FW33, config, IDENT_NEEDS_MIGRATION), DB)

    assert plan.unsupported_left_out == ()
    assert plan.add == DB.entry_for(SPECTRA_73, TargetClass.DEFAULT).packets  # type: ignore[union-attr]


def test_a_mode_left_out_as_experimental_is_not_also_named_as_unsupported() -> None:
    config = _esp32(SPECTRA_73)

    plan = plan_migration(config, build_profile(FW3, config, IDENT_NEEDS_MIGRATION), DB, experimental=False)

    assert plan.unsupported_left_out == ()
    assert set(_compressed_names(DB.entry_for(SPECTRA_73, TargetClass.DEFAULT).packets)) <= set(  # type: ignore[union-attr]
        plan.experimental_left_out
    )


# ── plan_move: the plan for a 2.x display, as it will be on firmware 3 ────────

_BG22_2X = Path(__file__).parents[1] / "fixtures" / "configs" / "bg22_2x_od1f9be2.json"


def _bg22_2x_config() -> GlobalConfig:
    """OD1F9BE2 on Firmware_Silabs 2.3.0: panel GDEM0154F51H (0x0038), secrets zeroed."""
    import json  # pylint: disable=import-outside-toplevel

    from opendisplay.models.config_json import config_from_json  # pylint: disable=import-outside-toplevel

    return config_from_json(json.loads(_BG22_2X.read_text()))


def test_a_2x_config_plans_as_it_will_after_the_move() -> None:
    plan = plan_move(_bg22_2x_config(), DB)

    assert plan.needed and not plan.blocked
    assert plan.panel_ic_type == 0x0038
    assert isinstance(plan.entry, PanelEntry) and plan.entry.name == "EP154YR_200x200"


def test_the_same_config_on_2x_plans_nothing() -> None:
    """Why plan_move exists: plan_migration on the 2.x profile does not plan at all."""
    config = _bg22_2x_config()
    v2 = FirmwareVersion(major=2, minor=3, patch=0, sha="")

    assert plan_migration(config, build_profile(v2, config, None), DB).reason == "not a 3.x device"


def test_a_panel_without_drive_data_blocks_the_move() -> None:
    config = _bg22_2x_config()
    # 0x0001 is a panel with no 3.x drive data; 0 would mean "not driven by drive packets".
    config = dataclasses.replace(config, displays=[dataclasses.replace(config.displays[0], panel_ic_type=0x0001)])

    assert plan_move(config, DB).blocked is True


def test_a_display_without_a_config_blocks_the_move() -> None:
    assert plan_move(None, DB).blocked is True


def test_the_move_is_planned_for_a_firmware_that_runs_every_mode(monkeypatch: pytest.MonkeyPatch) -> None:
    """Planned for 3.0.0, compressed modes (3.3+) and the 3.2 frame layout would be left out."""
    from opendisplay.models.firmware_form import knows_frame_layout  # pylint: disable=import-outside-toplevel
    from opendisplay.panels import migration  # pylint: disable=import-outside-toplevel

    seen: list[FirmwareVersion] = []
    real = migration.plan_migration

    def spy(config: Any, profile: Any, db: Any, **kwargs: Any) -> Any:
        seen.append(profile.firmware)
        return real(config, profile, db, **kwargs)

    monkeypatch.setattr(migration, "plan_migration", spy)
    plan_move(_bg22_2x_config(), DB)
    plan_move(_bg22_2x_config(), DB, firmware=FirmwareVersion(major=3, minor=3, patch=2, sha=""))

    default, given = seen
    assert (default["major"], default["minor"]) >= migration.INFLATE_FIRMWARE
    assert knows_frame_layout(default)
    assert (given["major"], given["minor"], given["patch"]) == (3, 3, 2)
