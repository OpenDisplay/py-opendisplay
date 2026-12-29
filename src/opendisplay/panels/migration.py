"""Planning and applying the migration of a config to firmware 3.0 drive data.

A port of od-v3.js ``planMigration``, ``planNativeController`` and ``applyMigration`` (Web
``v3/website`` ``b7df514``), with the same branches in the same order and the same reason
strings. Differences from the JS:

- The "burned lab packet" branches (ids 0x2E-0x31) are not ported: outside ``unparsed_tail`` the
  library has no such packets. A config with an unparsed tail is blocked when a write is needed.
- A display packet is never invented: without one the plan is blocked, also when the caller
  names a panel, because pins, size and wiring are board-specific.
- The device's limits come from its identity when it has one (``max_config``, ``max_seq_steps``,
  escapes), else from the database's caps for the class.
"""

from __future__ import annotations

import dataclasses
from collections import Counter
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Final

from ..models.config import DisplayConfig, GlobalConfig
from ..models.firmware import FirmwareVersion
from ..models.firmware_form import config_for_firmware, knows_frame_layout
from ..models.frame_layout import FrameLayout
from ..models.ident import FirmwareTarget
from ..models.panel_drive import (
    LUT_SLOT_ID_MASK,
    LUT_SLOT_NONE,
    MODE_SEQ_LEN_MASK,
    PACKET_TYPE_ACTION_TABLE,
    PACKET_TYPE_DISPLAY_ALT,
    PACKET_TYPE_DISPLAY_CALIBRATION,
    PACKET_TYPE_DISPLAY_CONTROLLER,
    PACKET_TYPE_DISPLAY_LUT,
    PACKET_TYPE_DISPLAY_MODE,
    PACKET_TYPE_DISPLAY_PANEL,
    PANEL_CANDIDATE_TYPES,
    DisplayCalibration,
    DisplayLut,
    DisplayMode,
    LengthPrefixedPacket,
)
from ..models.profile import DeviceProfile, Generation, build_profile
from ..protocol.commands import CONFIG_CHUNK_SIZE, MAX_CONFIG_CHUNKS
from ..protocol.config_serializer import serialize_config
from ._candidates import _compose_candidates
from .database import (
    NativeController,
    PanelDatabase,
    PanelEntry,
    TargetClass,
    check_drive_packets_fit,
    needs_drive_data,
    target_class_for,
)

_DRIVE_TYPES: Final = frozenset(
    {PACKET_TYPE_DISPLAY_MODE, PACKET_TYPE_DISPLAY_LUT, PACKET_TYPE_DISPLAY_CALIBRATION, PACKET_TYPE_DISPLAY_PANEL}
)
_MODE_HEAD: Final = 37  # struct DisplayModeHead; seq_len is its last two bytes
_DEFAULT_MAX_CONFIG: Final = 4096
_MAX_INDEXED_PACKETS: Final = 32  # OD_CFG_INDEX_MAX
_DEFAULT_SET_TYPES: Final = frozenset({PACKET_TYPE_DISPLAY_MODE, PACKET_TYPE_DISPLAY_PANEL})
NO_DISPLAY_REASON: Final = (
    "no display configured: a display packet cannot be made from a panel id alone (pins, size and wiring "
    "are board-specific); restore a backup that has one, or configure the display with the website toolbox"
)
UNKNOWN_TARGET_NOTE: Final = (
    " (The device's identity could not be read, so the most restrictive class, EFR32BG22, was assumed.)"
)
UNPARSED_TAIL_REASON: Final = "the config has packets this library cannot read; migrate it with the website toolbox"


@dataclass(frozen=True)
class MigrationPlan:  # pylint: disable=too-many-instance-attributes
    """What a migration would add to and remove from a config, and why.

    Attributes:
        needed: The config must change before the device can draw.
        blocked: It must change, but cannot here; ``reason`` says why. Nothing is written.
        reason: One sentence, always set.
        panel_ic_type: The panel the plan is for (after a remap).
        target_class: The class whose limits apply.
        entry: The database entry the packets come from.
        add: Packets to append.
        remove: Existing packets to drop.
        needs_confirmation: The drive data is "equivalent": it replays byte-identically to what
            2.x sent, but nobody has watched this panel draw with it.
        remap_panel_ic_type: The id that replaces the display's ``panel_ic_type`` in 0x20, when
            it changes (a Firmware_NRF 2.x id, or a panel the caller named).
        frame_layout: The frame layout written into the display's 0x20, when the entry's
            ``frame_layout`` differs from the stored one (firmware 3.2 and later).
        experimental_left_out: The names of the experimental modes the caller left out
            (``experimental=False``); empty when every mode is written.
        unsupported_left_out: The names of the modes left out because this firmware cannot run
            them: their sequence is stored deflated (structs 2.8), which Firmware_Unified inflates
            from 3.3.0 on and nRF52811 firmware not at all.
    """

    needed: bool
    blocked: bool
    reason: str
    panel_ic_type: int | None
    target_class: TargetClass
    entry: PanelEntry | NativeController | None = None
    add: tuple[LengthPrefixedPacket, ...] = ()
    remove: tuple[LengthPrefixedPacket, ...] = ()
    needs_confirmation: bool = False
    remap_panel_ic_type: int | None = None
    frame_layout: FrameLayout | None = None
    experimental_left_out: tuple[str, ...] = ()
    unsupported_left_out: tuple[str, ...] = ()


#: The first Firmware_Unified release that inflates a deflated 0xAE sequence (structs 2.8). An
#: older one reads the stored length as past the body and treats the mode as absent.
INFLATE_FIRMWARE: Final = (3, 3)


def without_experimental_modes(
    packets: Sequence[LengthPrefixedPacket],
) -> tuple[tuple[LengthPrefixedPacket, ...], tuple[str, ...]]:
    """``packets`` without their experimental modes (0xAE tail bit 0), and those modes' names.

    A mode goes with the 0xAF tables only the modes left out name in ``lut_slots`` and the 0xB0
    palette of its index. A mode a kept mode scrubs with stays, and so does anything this cannot
    read, and a table no mode names. 0xB1 ``mode_count`` is left as it is: the firmware counts the
    0xAE packets present, and an index without one reads as absent (od_epd_cfg.c).
    """
    return _without_modes(packets, lambda mode: mode.ext is not None and mode.ext.experimental)


def without_compressed_modes(
    packets: Sequence[LengthPrefixedPacket],
) -> tuple[tuple[LengthPrefixedPacket, ...], tuple[str, ...]]:
    """``packets`` without the modes whose sequence is stored deflated, and those modes' names.

    For firmware that cannot inflate them (see :data:`INFLATE_FIRMWARE`); the rest is as in
    :func:`without_experimental_modes`.
    """
    return _without_modes(packets, lambda mode: mode.sequence_compressed)


def _without_modes(
    packets: Sequence[LengthPrefixedPacket], leave_out: Callable[[DisplayMode], bool]
) -> tuple[tuple[LengthPrefixedPacket, ...], tuple[str, ...]]:
    modes: dict[tuple[int, int], DisplayMode] = {}
    for p in packets:
        if p.packet_type == PACKET_TYPE_DISPLAY_MODE:
            try:
                mode = DisplayMode.from_body(p.body)
            except ValueError:
                continue
            modes.setdefault((mode.instance_number, mode.mode_index), mode)
    dropped = {key for key, mode in modes.items() if leave_out(mode)}
    while True:  # a kept mode's scrub keeps its target
        needed = {
            (key[0], mode.ext.scrub_before)
            for key, mode in modes.items()
            if key not in dropped and mode.ext is not None and mode.ext.scrub_before is not None
        }
        if not dropped & needed:
            break
        dropped -= needed
    if not dropped:
        return tuple(packets), ()

    def slots(keep: bool) -> set[tuple[int, int]]:
        return {
            (key[0], slot & LUT_SLOT_ID_MASK)
            for key, mode in modes.items()
            if (key not in dropped) is keep
            for slot in mode.lut_slots
            if slot != LUT_SLOT_NONE
        }

    dropped_slots = slots(keep=False) - slots(keep=True)

    def goes(p: LengthPrefixedPacket) -> bool:
        try:
            if p.packet_type == PACKET_TYPE_DISPLAY_MODE:
                mode = DisplayMode.from_body(p.body)
                return (mode.instance_number, mode.mode_index) in dropped
            if p.packet_type == PACKET_TYPE_DISPLAY_LUT:
                lut = DisplayLut.from_body(p.body)
                return (lut.instance_number, lut.lut_slot & LUT_SLOT_ID_MASK) in dropped_slots
            if p.packet_type == PACKET_TYPE_DISPLAY_CALIBRATION:
                palette = DisplayCalibration.from_body(p.body)
                return (palette.instance_number, palette.mode_index) in dropped
        except ValueError:
            return False
        return False

    names = tuple(modes[key].name for key in sorted(dropped))
    return tuple(p for p in packets if not goes(p)), names


# Any firmware that reads the frame layout: the form a preset's layout is compared in.
_LAYOUT_AWARE: Final[FirmwareVersion] = {"major": 3, "minor": 2, "patch": 0, "sha": ""}


def display_layout_fix(display: DisplayConfig, entry: PanelEntry | NativeController | None) -> FrameLayout | None:
    """The frame layout a migration writes into a display's 0x20, ``None`` = unchanged.

    ``display`` is in the form firmware 3.2 takes (``config_for_firmware``), so a scheme-8
    display already reads as BWGBRY + HALVES. An entry without a ``frame_layout`` leaves the
    stored layout alone.
    """
    if not isinstance(entry, PanelEntry) or entry.frame_layout is None or entry.frame_layout == display.frame_layout:
        return None
    return entry.frame_layout


def _with_display_fix(
    plan: MigrationPlan, config: GlobalConfig, profile: DeviceProfile, db: PanelDatabase
) -> MigrationPlan:
    """``plan`` with the 0x20 rewrites this firmware needs; a changed 0x20 is a needed migration.

    A config stored in another firmware's form (colour scheme 8 on 3.2) is rewritten as it is:
    the config write puts it in this firmware's form. On 3.2 and later the preset's frame layout
    is written too.
    """
    if plan.blocked or not config.displays:
        return plan
    current = config_for_firmware(config, profile.firmware)
    what = []
    if current is not config:
        what.append(
            "the config is stored in the form older firmware takes (colour scheme 8); it is rewritten "
            "as colour scheme 4 with frame_split HALVES"
        )
    layout = None
    if knows_frame_layout(profile.firmware) and plan.panel_ic_type is not None:
        entry = plan.entry if plan.entry is not None else db.entry_for(plan.panel_ic_type, plan.target_class)
        layout = display_layout_fix(config_for_firmware(config, _LAYOUT_AWARE).displays[0], entry)
        if layout is not None:
            what.append("the frame layout differs from the panel's preset")
    if not what:
        return plan
    note = "; ".join(what)
    reason = f"{plan.reason}; {note}" if plan.needed else note
    return dataclasses.replace(plan, needed=True, reason=reason, frame_layout=layout)


def _limits(profile: DeviceProfile) -> tuple[int | None, bool | None]:
    """The identity's ``max_seq_steps`` and WINDOW/FILL support, ``None`` where it says nothing."""
    ident = profile.ident
    if ident is None:
        return None, None
    window = None if ident.escapes is None else bool(ident.supports_window or ident.supports_fill)
    return ident.max_seq_steps or None, window


def _max_config(profile: DeviceProfile, caps: Mapping[str, int] | None) -> int:
    """od-v3.js ``limitsFromIdent``: the identity's limit wins, else the class table (``caps``)."""
    if profile.ident is not None and profile.ident.max_config:
        return profile.ident.max_config
    target_class = target_class_for(profile.target)
    key = {TargetClass.BG22: "bg22", TargetClass.NRF52811: "nordic"}.get(target_class, "esp32")
    return int((caps or {}).get(key, _DEFAULT_MAX_CONFIG))


def check_fits(config: GlobalConfig, profile: DeviceProfile, *, caps: Mapping[str, int] | None = None) -> list[str]:
    """Problems that keep ``config`` from being stored and run on this device; empty when fine.

    Ports od-v3.js ``checkDrivePacketsFit`` with the identity's limits when present, plus the
    config size against the device's ``max_config`` and the transfer and packet index limits.
    """
    max_steps, window = _limits(profile)
    problems = check_drive_packets_fit(
        config.length_prefixed_packets, target_class_for(profile.target), max_steps=max_steps, window=window
    )
    limit = min(_max_config(profile, caps), CONFIG_CHUNK_SIZE * MAX_CONFIG_CHUNKS)
    try:
        size = len(serialize_config(config))
    except ValueError as err:
        problems.append(str(err))
    else:
        if size > limit:
            problems.append(f"the config needs {size} bytes, the device accepts at most {limit} bytes")
    indexed_types = _DRIVE_TYPES | {PACKET_TYPE_ACTION_TABLE, PACKET_TYPE_DISPLAY_ALT}
    if profile.target == FirmwareTarget.ESP32:
        indexed_types |= {PACKET_TYPE_DISPLAY_CONTROLLER}
    indexed = sum(bool(p.body) and p.packet_type in indexed_types for p in config.length_prefixed_packets)
    if indexed > _MAX_INDEXED_PACKETS:
        problems.append(f"the config needs {indexed} packet index entries, the limit is {_MAX_INDEXED_PACKETS}")
    return problems


def _drive_packets(config: GlobalConfig) -> tuple[LengthPrefixedPacket, ...]:
    """The 0xAE–0xB1 packets of the display being migrated."""
    owner = bytes([config.displays[0].instance_number])
    return tuple(p for p in config.length_prefixed_packets if p.packet_type in _DRIVE_TYPES and p.body[:1] == owner)


def _native_mode_packets(config: GlobalConfig) -> tuple[LengthPrefixedPacket, ...]:
    """The modes of a built-in controller (0xAE with no sequence) and their 0xB0 palettes."""

    def native(p: LengthPrefixedPacket) -> bool:
        return (
            p.packet_type == PACKET_TYPE_DISPLAY_MODE
            and len(p.body) >= _MODE_HEAD
            and (p.body[35] | (p.body[36] << 8)) & MODE_SEQ_LEN_MASK == 0
        )

    drive = _drive_packets(config)
    modes = tuple(p for p in drive if native(p))
    owners = {(p.body[0], p.body[1]) for p in modes}
    palettes = tuple(
        p
        for p in drive
        if p.packet_type == PACKET_TYPE_DISPLAY_CALIBRATION and len(p.body) >= 2 and (p.body[0], p.body[1]) in owners
    )
    return modes + palettes


def _target_name(target: FirmwareTarget | int) -> str:
    return target.name if isinstance(target, FirmwareTarget) else f"0x{target:02x}"


def _plan_native(
    base: MigrationPlan, config: GlobalConfig, native: NativeController, profile: DeviceProfile
) -> MigrationPlan:
    """od-v3.js ``planNativeController``: the 0xB3 and the controller's own modes (ESP32 only)."""
    plan = dataclasses.replace(base, entry=native)
    if profile.target is not None and profile.target != FirmwareTarget.ESP32:
        return dataclasses.replace(
            plan,
            needed=True,
            blocked=True,
            reason=(
                f"{native.controller_class} panels are driven only by ESP32 firmware; "
                f"this device is {_target_name(profile.target)}."
            ),
        )
    ident = profile.ident
    builtin_driver = None if ident is None else ident.builtin_driver
    device_says = bool(ident is not None and ident.needs_migration)
    owner = bytes([config.displays[0].instance_number])
    controllers = tuple(p for p in config.display_controllers if p.body[:1] == owner)
    own = _native_mode_packets(config)
    stale = tuple(p for p in _drive_packets(config) if p not in own)
    if controllers and builtin_driver is not False and not device_says:
        if not stale:
            return dataclasses.replace(plan, reason="already has its display controller packet")
        if config.unparsed_tail:
            return dataclasses.replace(plan, needed=True, blocked=True, reason=UNPARSED_TAIL_REASON)
        return dataclasses.replace(
            plan, needed=True, remove=stale, reason="remove packets a native-controller panel does not use"
        )
    if config.unparsed_tail:
        return dataclasses.replace(plan, needed=True, blocked=True, reason=UNPARSED_TAIL_REASON)
    return dataclasses.replace(
        plan,
        needed=True,
        reason=f"add the {native.controller_class} display controller packet (0xB3)",
        remove=stale + controllers + own,
        add=native.packets,
    )


def plan_migration(
    config: GlobalConfig | None,
    profile: DeviceProfile,
    db: PanelDatabase,
    *,
    panel_ic_type: int | None = None,
    experimental: bool = True,
) -> MigrationPlan:
    """Decide what a config needs before a firmware 3.0 device can draw (od-v3.js ``planMigration``).

    Args:
        config: The starting config, or ``None`` when the device has none.
        profile: The device's profile; its target picks the class, its identity the limits.
        db: The panel database.
        panel_ic_type: The panel to migrate to, overriding the config's.
        experimental: Write the preset's experimental modes (0xAE tail bit 0) too. ``False``
            writes only its stock modes (``without_experimental_modes``). Drive data already
            on the device is not changed by this.
    """
    plan = _plan(config, profile, db, panel_ic_type, experimental)
    if plan.add and not _inflates_sequences(profile):
        add, names = without_compressed_modes(plan.add)
        plan = dataclasses.replace(plan, add=add, unsupported_left_out=names)
    if config is not None and profile.generation is Generation.V3:
        plan = _with_display_fix(plan, config, profile, db)
        if plan.needed and not plan.blocked:
            plan = _finish_plan(plan, config, profile, db)
    if plan.blocked and profile.target is None:
        return dataclasses.replace(plan, reason=plan.reason + UNKNOWN_TARGET_NOTE)
    return plan


def _finish_plan(plan: MigrationPlan, config: GlobalConfig, profile: DeviceProfile, db: PanelDatabase) -> MigrationPlan:
    owner = bytes([config.displays[0].instance_number])

    def stamp(p: LengthPrefixedPacket) -> LengthPrefixedPacket:
        if not p.body or owner == b"\0":
            return p
        tail = p.body[1:2] + owner + p.body[3:] if p.packet_type == PACKET_TYPE_DISPLAY_ALT else p.body[1:]
        return dataclasses.replace(p, body=owner + tail)

    plan = dataclasses.replace(plan, add=tuple(map(stamp, plan.add)))
    draft, dropped = _apply(config, plan)
    written = config_for_firmware(draft, profile.firmware, profile.ident)
    dropped.extend(
        p
        for p in draft.length_prefixed_packets
        if p.packet_type in PANEL_CANDIDATE_TYPES and p not in written.length_prefixed_packets
    )
    alternate: tuple[LengthPrefixedPacket, ...] = ()
    reason = plan.reason
    if plan.add and isinstance(plan.entry, PanelEntry):
        alternate, why = _compose_candidates(config, plan.entry.panel_ic_type, plan.target_class.value, written)
        alternate = tuple(map(stamp, alternate))
        written.length_prefixed_packets.extend(alternate)
        if why:
            reason = f"{reason}. Alternate panel data left out because {why}"
    problems = check_fits(written, profile, caps=db.caps)
    if problems:
        reason = f"{reason}. The config does not fit: " + "; ".join(problems)
    return dataclasses.replace(
        plan, add=plan.add + alternate, remove=(*plan.remove, *dropped), blocked=bool(problems), reason=reason
    )


#: The firmware a move is planned for when the caller names none: the newest form this library
#: knows, so modes that need a recent release (compressed sequences from 3.3, the 3.2 frame
#: layout) are planned as a current release runs them.
_MOVED_FIRMWARE: Final = FirmwareVersion(major=INFLATE_FIRMWARE[0], minor=INFLATE_FIRMWARE[1], patch=0, sha="")


def plan_move(
    config: GlobalConfig | None,
    db: PanelDatabase,
    *,
    panel_ic_type: int | None = None,
    experimental: bool = True,
    firmware: FirmwareVersion | None = None,
) -> MigrationPlan:
    """What a display's config will need once it runs firmware 3, planned while it runs 2.x.

    The plan :func:`plan_migration` gives after the move: the profile is built for ``firmware``
    from the same config, with no identity (the target comes from the config's ``ic_type``). No I/O.

    Args:
        config: The display's config on 2.x, or ``None`` when it has none (then blocked).
        db: The panel database.
        panel_ic_type: The panel to plan for, overriding the config's.
        experimental: Plan the preset's experimental modes too (see :func:`plan_migration`).
        firmware: The release the display moves to (``ReleaseManifest.version``, parsed); by
            default the newest firmware form this library knows.
    """
    profile = build_profile(firmware or _MOVED_FIRMWARE, config, None)
    return plan_migration(config, profile, db, panel_ic_type=panel_ic_type, experimental=experimental)


def _inflates_sequences(profile: DeviceProfile) -> bool:
    """Whether the device runs a deflated 0xAE sequence; ``True`` where that is not known.

    nRF52811 firmware has no inflater; Firmware_Unified has one from :data:`INFLATE_FIRMWARE` on.
    Third-party firmware and an unknown target are left alone.
    """
    if profile.third_party or profile.target is None:
        return True
    if target_class_for(profile.target) is TargetClass.NRF52811:
        return False
    firmware = profile.firmware
    return (firmware["major"], firmware["minor"]) >= INFLATE_FIRMWARE


def _plan(  # pylint: disable=too-many-return-statements
    config: GlobalConfig | None,
    profile: DeviceProfile,
    db: PanelDatabase,
    panel_ic_type: int | None,
    experimental: bool,
) -> MigrationPlan:
    target_class = target_class_for(profile.target)
    plan = MigrationPlan(needed=False, blocked=False, reason="", panel_ic_type=None, target_class=target_class)
    if profile.generation is not Generation.V3:
        return dataclasses.replace(plan, reason="not a 3.x device")
    display: DisplayConfig | None = config.displays[0] if config is not None and config.displays else None
    if config is None or display is None:
        return dataclasses.replace(plan, needed=True, blocked=True, reason=NO_DISPLAY_REASON)
    panel = panel_ic_type if panel_ic_type is not None else display.panel_ic_type
    # A config carried over from Firmware_NRF 2.x names the panel by its 2.x id; 3.0 names it by
    # the drive preset's id.
    if target_class is TargetClass.NRF52811:
        panel = db.nrf52811_panel_for(panel) or panel
    remap = panel if panel != display.panel_ic_type else None
    plan = dataclasses.replace(plan, panel_ic_type=panel, remap_panel_ic_type=remap)

    native = db.native_controller_for(panel)
    if native is not None:
        plan = _plan_native(plan, config, native, profile)
        return plan if experimental else _left_out(plan)
    if not needs_drive_data(panel):
        return dataclasses.replace(plan, remap_panel_ic_type=None, reason="this panel is not driven by drive packets")

    # Drive packets already present but not runnable on this class must be replaced.
    present = _drive_packets(config)
    has_panel = any(p.packet_type == PACKET_TYPE_DISPLAY_PANEL for p in present)
    has_mode = any(p.packet_type == PACKET_TYPE_DISPLAY_MODE for p in present)
    missing = not has_panel or not has_mode
    max_steps, window = _limits(profile)
    present_problems = check_drive_packets_fit(present, target_class, max_steps=max_steps, window=window)
    device_says = bool(profile.ident is not None and profile.ident.needs_migration)
    if not missing and not present_problems and not device_says and panel_ic_type is None and remap is None:
        return dataclasses.replace(plan, reason="already has drive data")

    plan = dataclasses.replace(plan, needed=True)
    if config.unparsed_tail:
        return dataclasses.replace(plan, blocked=True, reason=UNPARSED_TAIL_REASON)
    entry = db.entry_for(panel, target_class)
    if entry is None or not entry.usable:
        why = entry.blocked_reason if entry is not None and entry.blocked_reason else None
        return dataclasses.replace(
            plan,
            blocked=True,
            entry=entry,
            reason=(why or f"No 3.x drive data exists for panel_ic_type {panel} yet.")
            + " The display stays blank on 3.x firmware until it does.",
        )
    if missing:
        reason = "config has no drive packets (carried over from 2.x)"
    elif present_problems:
        reason = "stored drive packets do not run on this target (" + "; ".join(present_problems) + ")"
    elif device_says:
        reason = "device asked for migration"
    elif remap is not None:
        reason = f"the display's panel becomes {remap:#06x}, with its drive data"
    else:
        reason = f"panel {panel:#06x} was named: its drive data is written again"
    plan = dataclasses.replace(
        plan,
        entry=entry,
        reason=reason,
        remove=present,
        add=entry.packets,
        needs_confirmation=entry.verified != "glass",
    )
    return plan if experimental else _left_out(plan)


def _left_out(plan: MigrationPlan) -> MigrationPlan:
    """``plan`` adding only stock modes, naming the experimental ones it leaves out."""
    add, names = without_experimental_modes(plan.add)
    return dataclasses.replace(plan, add=add, experimental_left_out=names)


def _apply(config: GlobalConfig, plan: MigrationPlan) -> tuple[GlobalConfig, list[LengthPrefixedPacket]]:
    remaining = Counter(plan.remove)
    owners = {bytes([d.instance_number]) for d in config.displays}
    replaced = {p.body[:1] for p in (*plan.remove, *plan.add) if p.packet_type in _DEFAULT_SET_TYPES}
    keep_candidates = owners - replaced
    packets, dropped = [], []
    for p in config.length_prefixed_packets:
        if remaining[p]:
            remaining[p] -= 1
        elif (p.packet_type in _DRIVE_TYPES and p.body[:1] not in owners) or (
            p.packet_type in PANEL_CANDIDATE_TYPES and p.body[:1] not in keep_candidates
        ):
            dropped.append(p)
        else:
            packets.append(p)
    packets.extend(plan.add)
    displays = list(config.displays)
    if plan.remap_panel_ic_type is not None and displays:
        displays[0] = dataclasses.replace(displays[0], panel_ic_type=plan.remap_panel_ic_type)
    if plan.frame_layout is not None and displays:
        layout = plan.frame_layout
        displays[0] = dataclasses.replace(
            config_for_firmware(dataclasses.replace(config, displays=displays), _LAYOUT_AWARE).displays[0],
            frame_split=layout.frame_split,
            frame_scan=layout.frame_scan,
            part_width=layout.part_width,
            part_stride=layout.part_stride,
            plane_invert=layout.plane_invert,
            pixel_pack=layout.pixel_pack,
            row_order=layout.row_order,
            reserved=layout.reserved,
        )
    return dataclasses.replace(config, length_prefixed_packets=packets, displays=displays), dropped


def apply_migration(config: GlobalConfig, plan: MigrationPlan) -> GlobalConfig:
    """Apply the plan, dropping orphaned drive data and alternates of replaced panels or modes.

    The result may be in either firmware's form for colour scheme 8; the config write stores it
    in the device's (``config_for_firmware``).

    Raises:
        ValueError: The plan is blocked, or a sequence in ``add`` does not run on its class.
    """
    if plan.blocked:
        raise ValueError(f"Refusing to apply a blocked migration plan: {plan.reason}")
    if not plan.needed:
        return config
    problems = check_drive_packets_fit(plan.add, plan.target_class)
    if problems:
        raise ValueError("Refusing to write drive data that does not run on this target: " + "; ".join(problems) + ".")
    return _apply(config, plan)[0]
