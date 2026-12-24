"""`opendisplay backup-config` and `opendisplay migrate`: give a firmware 3.0 device drive data."""

from __future__ import annotations

import argparse
import dataclasses
import json
import os
from getpass import getpass
from pathlib import Path
from typing import Any

from .cli_common import _add_device_options, _console, _device_kwargs, _error, _handle_ble_error, _parse_hex_key, _run
from .device import connect
from .exceptions import OpenDisplayError
from .firmware.download import ReleaseDownloader
from .models.config import GlobalConfig
from .models.config_json import config_from_json, config_to_json
from .models.firmware_form import config_for_firmware
from .models.panel_drive import DisplayMode, LengthPrefixedPacket
from .models.profile import Generation
from .panels import MigrationPlan, PanelDatabase, PanelEntry, apply_migration, plan_migration, plan_move
from .protocol import config_parser as packet_ids
from .protocol.config_serializer import serialize_config
from .sec2.keystore import JsonFileKeyStore
from .setup.configure import (
    ConfigMismatchError,
    find_secrets,
    missing_secrets,
    stored_secrets,
    strip_secrets,
    unclaimed_form,
    without_security,
    write_and_verify,
)

_SECRETS_REFUSAL = (
    "The backup carries secrets: {found}. An unclaimed firmware 3.0 device does not store secrets; "
    "claim it first, then enter WiFi / FindMy settings again (run `opendisplay claim`, then migrate again "
    "with the same key store to write them inside the session). "
    "Pass --strip-secrets to write the backup without them."
)
_NOT_IN_FILE = (
    "[yellow]The file does not hold the {names}: the display does not give out its secrets. "
    "A restore keeps what the display still stores; after a reset you have to enter the rest again.[/yellow]"
)
_NOT_ON_DISPLAY = (
    "[yellow]The display does not have the {names}: the file was saved without secrets. "
    "Enter what is missing again; the display has to be claimed for that.[/yellow]"
)
_WIFI_PASSWORD_PROMPT = "The backup does not hold the WiFi password. Password of {ssid} (Enter: write without it): "
_UNTESTED_PROMPT = (
    "Panel {name} ({panel:#06x}): its drive data is 'equivalent': it replays byte-identically to what "
    "firmware 2.x sent, but nobody has watched this panel draw with it. Continue? [y/N] "
)
_PACKET_LABELS = {0xAE: "drive mode", 0xAF: "waveform", 0xB0: "calibration", 0xB1: "panel", 0xB3: "display controller"}


def _connect_kwargs(device_kwargs: dict[str, Any]) -> dict[str, Any]:
    """The CLI's OpenDisplayDevice keyword names, as ``opendisplay.connect()`` takes them."""
    names = {"mac_address": "address", "device_name": "name"}
    return {names.get(key, key): value for key, value in device_kwargs.items()}


def _ask(prompt: str) -> bool:
    """Ask a yes/no question on the terminal; no answer (or no terminal) is no."""
    try:
        return input(prompt).strip().lower() in ("y", "yes")
    except EOFError:
        return False


def print_not_in_file(config: GlobalConfig) -> None:
    """Say which secrets of the display a file with ``config`` does not hold."""
    if names := stored_secrets(config):
        _console.print(_NOT_IN_FILE.format(names=" and the ".join(names)))


def print_not_on_display(names: list[str]) -> None:
    """Say which secrets the display lacks after ``missing_secrets``."""
    if names:
        _console.print(_NOT_ON_DISPLAY.format(names=" and the ".join(names)))


# ── describing packets ───────────────────────────────────────────────────────


def _packet_types(config: GlobalConfig) -> set[int]:
    """The packet types a config holds."""
    present = {
        packet_ids.PACKET_TYPE_DISPLAY: bool(config.displays),
        packet_ids.PACKET_TYPE_LED: bool(config.leds),
        packet_ids.PACKET_TYPE_SENSOR: bool(config.sensors),
        packet_ids.PACKET_TYPE_DATABUS: bool(config.data_buses),
        packet_ids.PACKET_TYPE_BINARY_INPUT: bool(config.binary_inputs),
        packet_ids.PACKET_TYPE_WIFI_CONFIG: config.wifi_config is not None,
        packet_ids.PACKET_TYPE_SECURITY_CONFIG: config.security_config is not None,
        packet_ids.PACKET_TYPE_TOUCH_CONTROLLER: bool(config.touch_controllers),
        packet_ids.PACKET_TYPE_PASSIVE_BUZZER: bool(config.buzzers),
        packet_ids.PACKET_TYPE_NFC_CONFIG: bool(config.nfc_configs),
        packet_ids.PACKET_TYPE_FLASH_CONFIG: bool(config.flash_configs),
        packet_ids.PACKET_TYPE_DATA_EXTENDED: config.data_extended is not None,
        packet_ids.PACKET_TYPE_FINDMY: config.findmy_config_raw is not None,
    }
    types = {packet_ids.PACKET_TYPE_SYSTEM, packet_ids.PACKET_TYPE_MANUFACTURER, packet_ids.PACKET_TYPE_POWER}
    types |= {packet_type for packet_type, here in present.items() if here}
    return types | {p.packet_type for p in config.length_prefixed_packets}


def _describe(packet: LengthPrefixedPacket) -> str:
    label = _PACKET_LABELS.get(packet.packet_type, "packet")
    if packet.packet_type == 0xAE and len(packet.body) >= 14:
        label += f" {packet.body[1]} '{packet.body[2:14].split(bytes(1), 1)[0].decode('ascii', 'replace')}'"
    return f"0x{packet.packet_type:02X} {label}: {len(packet.to_bytes())} bytes"


def _print_plan(plan: MigrationPlan) -> None:
    entry = plan.entry
    if isinstance(entry, PanelEntry):
        _console.print(f"Panel {entry.name} ({entry.panel_ic_type:#06x}), drive data verified: {entry.verified}")
    elif entry is not None:
        _console.print(
            f"Panel {entry.name} ({entry.panel_ic_type:#06x}), board {entry.board}: {entry.controller_class}"
        )
    if plan.remap_panel_ic_type is not None:
        _console.print(f"Display panel id becomes {plan.remap_panel_ic_type:#06x}")
    if plan.frame_layout is not None:
        fields = ", ".join(f"{k}={v}" for k, v in plan.frame_layout.to_mapping().items() if v)
        _console.print(f"Display frame layout becomes {fields or 'all zero'}")
    for packet in plan.add:
        _console.print(f"  Add    {_describe(packet)}")
    for packet in plan.remove:
        _console.print(f"  Remove {_describe(packet)}")
    experimental = _experimental_names(plan.add)
    if experimental:
        _console.print(
            "Experimental modes (checked on few panels; --no-experimental leaves them out): " + ", ".join(experimental)
        )
    if plan.experimental_left_out:
        _console.print("Experimental modes left out: " + ", ".join(plan.experimental_left_out))
    if plan.unsupported_left_out:
        _console.print(
            "Modes left out because this firmware cannot run them (stored deflated; Firmware_Unified "
            "3.3.0 or later can): " + ", ".join(plan.unsupported_left_out)
        )


def _experimental_names(packets: tuple[LengthPrefixedPacket, ...]) -> list[str]:
    names = []
    for packet in packets:
        if packet.packet_type != 0xAE:
            continue
        try:
            mode = DisplayMode.from_body(packet.body)
        except ValueError:
            continue
        if mode.ext is not None and mode.ext.experimental:
            names.append(mode.name)
    return names


# ── backup-config ────────────────────────────────────────────────────────────


def add_backup_config_parser(subparsers: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    """Register ``backup-config``."""
    p = subparsers.add_parser(
        "backup-config", help="Save the device's configuration to a new JSON file (never overwrites)"
    )
    _add_device_options(p)
    p.add_argument("output", metavar="FILE", help="Path of the backup file to create")
    p.set_defaults(func=_cmd_backup_config)


def _cmd_backup_config(args: argparse.Namespace) -> None:
    path = Path(args.output)
    if path.exists():
        _error(f"{path} exists; a backup never overwrites a file. Choose another name.")
    kwargs = _device_kwargs(args.device, _parse_hex_key(args.key), args.timeout, args.host, args.port, args.tls)
    kwargs["key_store"] = JsonFileKeyStore(Path(args.key_store))
    _run(_backup_config(kwargs, path))


async def _backup_config(device_kwargs: dict[str, Any], path: Path) -> None:
    try:
        async with connect(**_connect_kwargs(device_kwargs)) as dev:
            config = dev.config.cached
    except OpenDisplayError as exc:
        _handle_ble_error(exc)
    if config is None:
        _error("The device has no stored configuration to back up.")
    # The backup can hold the device key: create it readable by its owner only, never overwriting.
    with os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w", encoding="utf-8") as file:
        json.dump(config_to_json(config), file, indent=2)
    _console.print(f"Backup written to [bold]{path}[/bold]")
    secrets = find_secrets(config)
    if secrets:
        _console.print(f"[yellow]The file contains the device's {', '.join(secrets)}. Keep this file private.[/yellow]")
    print_not_in_file(config)


# ── migrate ──────────────────────────────────────────────────────────────────


def add_migrate_parser(subparsers: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    """Register ``migrate``."""
    p = subparsers.add_parser("migrate", help="Give a firmware 3.0 device the drive data for its panel")
    _add_device_options(p)
    p.add_argument("--dry-run", action="store_true", help="Show what would change and write nothing")
    p.add_argument("--from-backup", metavar="FILE", help="Start from a backup file instead of the device's config")
    p.add_argument("--panel", metavar="ID", type=lambda v: int(v, 0), help="Migrate to this panel_ic_type")
    p.add_argument(
        "--yes-untested", action="store_true", help="Do not ask before writing drive data not yet seen on a panel"
    )
    p.add_argument(
        "--strip-secrets",
        action="store_true",
        help="With --from-backup: write the backup without its key, WiFi password and FindMy settings",
    )
    p.add_argument("--release", metavar="TAG", help="Take the drive data from this release (default: the latest)")
    p.add_argument(
        "--offline", action="store_true", help="Use the drive data bundled with py-opendisplay, without a download"
    )
    p.add_argument(
        "--no-experimental",
        dest="experimental",
        action="store_false",
        help="Write only the preset's stock modes, without its experimental ones",
    )
    p.set_defaults(func=_cmd_migrate, parser=p)


async def _panel_database(args: argparse.Namespace) -> PanelDatabase:
    """The release's drive data (``--release``, else the latest), or the bundled copy."""
    if getattr(args, "offline", False):
        return PanelDatabase.load()
    releases = ReleaseDownloader(getattr(args, "release", None))
    try:
        manifest = await releases.manifest()
    except OpenDisplayError as err:
        _console.print(f"Release not read ({err}); using the bundled drive data.")
        return PanelDatabase.load()
    return await PanelDatabase.for_release(manifest, releases.fetch)


def _cmd_migrate(args: argparse.Namespace) -> None:
    if args.strip_secrets and not args.from_backup:
        args.parser.error("--strip-secrets applies only with --from-backup")
    backup = _load_backup(args.from_backup) if args.from_backup else None
    kwargs = _device_kwargs(args.device, _parse_hex_key(args.key), args.timeout, args.host, args.port, args.tls)
    kwargs["key_store"] = JsonFileKeyStore(Path(args.key_store))
    _run(_migrate(kwargs, args, backup))


def _load_backup(path: str) -> GlobalConfig:
    try:
        return config_from_json(json.loads(Path(path).read_text(encoding="utf-8")))
    except FileNotFoundError:
        _error(f"Backup file not found: {path}")
    except (OSError, ValueError, KeyError) as exc:
        _error(f"Cannot read backup file: {exc}")


def _prepare_backup(dev: Any, config: GlobalConfig, strip: bool) -> GlobalConfig:
    """The backup as it may be written to this device; refuses before any write.

    A claimed device with an open SEC2 session takes the secrets (SECURITY_V2.md § 10.5): the
    backup goes out sealed without its 0x27, and the device inserts its own key at rest. An
    unclaimed device does not store secrets: refused unless ``--strip-secrets``.
    """
    secrets = find_secrets(config)
    if secrets and dev.security.sec2_session_open:
        _console.print(f"Writing the backup's {', '.join(secrets)} inside the session; the display keeps its own key.")
        return dataclasses.replace(config, security_config=None)
    if secrets and not strip:
        _error(_SECRETS_REFUSAL.format(found=", ".join(secrets)))
    if secrets:
        _console.print(f"Writing the backup without its {', '.join(secrets)}.")
        config = strip_secrets(config)
    stored_form = unclaimed_form(config)
    if stored_form != config:
        _console.print("Writing the security packet as an unclaimed device stores it (show-key flag cleared).")
    return stored_form


def _with_wifi_password(dev: Any, config: GlobalConfig) -> GlobalConfig:
    """The backup with the WiFi password it was read without, asked for when the display would take it."""
    wifi = config.wifi_config
    missing = missing_secrets(config, dev.config.cached)
    if wifi is None or not dev.security.sec2_session_open or "WiFi password" not in missing:
        return config
    try:
        typed = getpass(_WIFI_PASSWORD_PROMPT.format(ssid=wifi.ssid_text))
    except EOFError:
        typed = ""
    if not typed:
        return config
    try:
        wifi = dataclasses.replace(wifi, password=typed.encode("utf-8").ljust(32, b"\x00"), reserved=b"")
        return dataclasses.replace(config, wifi_config=wifi)
    except ValueError as exc:
        _error(f"{exc}. Nothing was written.")


async def _migrate(device_kwargs: dict[str, Any], args: argparse.Namespace, backup: GlobalConfig | None) -> None:
    try:
        async with connect(**_connect_kwargs(device_kwargs)) as dev:
            await _migrate_connected(dev, args, backup)
    except OpenDisplayError as exc:
        _handle_ble_error(exc)


def _plan_move(start: GlobalConfig | None, db: PanelDatabase, args: argparse.Namespace) -> None:
    """On a 2.x display: print the plan for after the move to firmware 3, and write nothing."""
    _console.print("Plan for after the move to firmware 3:")
    plan = plan_move(start, db, panel_ic_type=args.panel, experimental=args.experimental)
    if plan.blocked:
        _error(plan.reason)
    _console.print(plan.reason)
    if plan.needed:
        _print_plan(plan)
    if not args.dry_run:
        _console.print(
            "The display runs firmware 2.x: update it to firmware 3 first, then run migrate again. Nothing was written."
        )


async def _migrate_connected(dev: Any, args: argparse.Namespace, backup: GlobalConfig | None) -> None:
    profile = dev.profile
    _console.print(
        f"Firmware {profile.generation.value}, target {getattr(profile.target, 'name', profile.target)}, "
        f"configured: {'yes' if profile.configured else 'no'}, needs migration: "
        f"{'yes' if profile.needs_migration else 'no'}"
    )
    if backup is not None:
        backup = _prepare_backup(dev, backup, args.strip_secrets)
        if not args.dry_run and not args.strip_secrets:
            backup = _with_wifi_password(dev, backup)
    start = backup if backup is not None else dev.config.cached
    if backup is not None:
        _console.print("The device's existing packets are replaced by the backup's.")
        if dev.config.cached is not None:
            lost = sorted(_packet_types(dev.config.cached) - _packet_types(backup))
            if lost:
                _console.print("The device has packet types the backup lacks: " + ", ".join(f"0x{t:02X}" for t in lost))

    db = await _panel_database(args)
    _console.print(f"Drive data: {db.source}")
    if profile.generation is Generation.V2:
        _plan_move(start, db, args)
        return
    plan = plan_migration(start, profile, db, panel_ic_type=args.panel, experimental=args.experimental)
    if plan.blocked:
        _error(plan.reason)
    _console.print(plan.reason)
    if not plan.needed:
        if backup is not None:
            await _restore(dev, backup, dry_run=args.dry_run)
        return
    _print_plan(plan)
    if args.dry_run:
        _console.print("Dry run: nothing written.")
        return
    entry = plan.entry
    if plan.needs_confirmation and not args.yes_untested and isinstance(entry, PanelEntry):
        if not _ask(_UNTESTED_PROMPT.format(name=entry.name, panel=entry.panel_ic_type)):
            _error("Not written.")
    assert start is not None  # a plan that is needed and not blocked has a starting config
    await _write_and_verify(dev, apply_migration(start, plan))


async def _restore(dev: Any, backup: GlobalConfig, *, dry_run: bool) -> None:
    """Write a backup that needs no migration, unless the device already stores exactly it."""
    stored = dev.config.cached
    backup = config_for_firmware(backup, dev.profile.firmware)  # the form a write would store
    same = stored is not None and serialize_config(stored) == serialize_config(backup)
    if same and not missing_secrets(backup, stored):
        _console.print("The device already stores this backup: already stored, nothing written.")
        return
    if dry_run:
        _console.print(f"Dry run: would write the backup ({len(serialize_config(backup))} bytes); nothing written.")
        return
    await _write_and_verify(dev, backup)


async def _write_and_verify(dev: Any, config: GlobalConfig) -> None:
    """Write ``config``, read it back and compare the bytes; exit 1 on a mismatch."""
    _console.print("Writing...")
    try:
        rewrote_security = await write_and_verify(dev, config)
    except ConfigMismatchError as exc:
        _error(str(exc))
    if rewrote_security:
        _console.print("The device stored the security packet (0x27) in its own form; everything else matches.")
    _console.print(f"Config written and verified ({len(serialize_config(config))} bytes).")
    print_not_on_display(missing_secrets(config, dev.config.cached))


__all__ = ["find_secrets", "missing_secrets", "strip_secrets", "unclaimed_form", "without_security"]
