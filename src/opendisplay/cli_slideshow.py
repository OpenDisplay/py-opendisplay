"""The slideshow show, set and off commands."""

from __future__ import annotations

import argparse
from typing import Any

from .cli_common import (
    _add_device_options,
    _console,
    _device_kwargs,
    _error,
    _handle_ble_error,
    _open_device,
    _parse_hex_key,
    _run,
)
from .device import OpenDisplayDevice
from .exceptions import OpenDisplayError
from .models.actions import ActionEffect, ActionTrigger
from .models.ident import FirmwareTarget
from .slideshow import SlideshowConfig, apply_slideshow, slideshow_messages

_FEEDBACK = "On ESP32, a non-empty action table disables built-in LED and buzzer feedback on button presses."


def add_slideshow_parser(subparsers: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    """Register the slideshow command group."""
    group = subparsers.add_parser("slideshow", help="Configure playback of images in device slots")
    commands = group.add_subparsers(dest="slideshow_command", required=True)
    show = commands.add_parser("show", help="Show the action table and runner counts")
    setting = commands.add_parser("set", help="Set up slideshow triggers", epilog=_FEEDBACK)
    off = commands.add_parser("off", help="Remove slideshow entries")
    for parser in (show, setting, off):
        _add_device_options(parser)
        parser.set_defaults(func=_cmd_slideshow)
    setting.add_argument("--next-button", metavar="ID", type=int, help="Button ID (0–7) that advances the slideshow")
    setting.add_argument("--prev-button", metavar="ID", type=int, help="Button ID (0–7) that goes back in history")
    cadence = setting.add_mutually_exclusive_group()
    cadence.add_argument(
        "--timer", metavar="MINUTES", type=int, help="Advance every N awake minutes. The timer cannot wake the device."
    )
    cadence.add_argument(
        "--wake", action="store_true", help="Advance on unattended timer wakes at the configured deep-sleep interval."
    )
    setting.add_argument("--shuffle", action="store_true", help="Shuffle when advancing")


def _cmd_slideshow(args: argparse.Namespace) -> None:
    try:
        settings = None
        if args.slideshow_command == "set":
            settings = SlideshowConfig(args.next_button, args.prev_button, args.timer, args.wake, args.shuffle)
        options = _device_kwargs(
            args.device, _parse_hex_key(args.key), args.timeout, args.host, args.port, args.tls, args.key_store
        )
        _run(_slideshow(options, args.slideshow_command, settings))
    except ValueError as exc:
        _error(str(exc))
    except OpenDisplayError as exc:
        _handle_ble_error(exc)


async def _slideshow(options: dict[str, Any], command: str, settings: SlideshowConfig | None) -> None:
    async with _open_device(options) as dev:
        if command == "show":
            await _show(dev.legacy, dev.profile.target)
            return
        info = await dev.legacy.set_slideshow(settings)
        messages = slideshow_messages(apply_slideshow((), settings), dev.legacy.config, info, target=dev.profile.target)
    _console.print("Slideshow configured." if settings is not None else "Slideshow off.")
    for message in messages:
        _console.print(message)
    if settings is not None:
        _console.print(_FEEDBACK)


def _describe_trigger(trigger: ActionTrigger | int, arg: int) -> str:
    name = trigger.name if isinstance(trigger, ActionTrigger) else str(trigger)
    if trigger == ActionTrigger.TIMER:
        return f"{name} every {arg} awake minutes" if arg else f"{name} disabled"
    if trigger == ActionTrigger.WAKE and arg == 0:
        return f"{name} at the configured deep-sleep interval"
    if trigger == ActionTrigger.BUTTON_PRESS:
        return f"{name} mask {arg:#06x}" if arg else f"{name} any button"
    return f"{name} arg {arg}"


async def _show(device: OpenDisplayDevice, target: FirmwareTarget | int | None) -> None:
    info = await device.read_action_info()
    entries = await device.read_action_table()
    if entries is None:
        _console.print("No action table.")
    for entry in entries or ():
        steps = ", ".join(
            f"{step.effect.name if isinstance(step.effect, ActionEffect) else step.effect}"
            f" ({step.arg0}, {step.arg1}, {step.delay_cs * 10} ms)"
            for step in entry.steps
        )
        _console.print(
            f"{_describe_trigger(entry.trigger, entry.trigger_arg)} (flags {entry.flags:#04x}) → {steps or 'no steps'}"
        )
    _console.print(
        f"Entries: {info.entries}, active: {info.active}, inactive: {info.inactive}, rejected: {info.rejected}."
    )
    if info.tables is not None and info.tables > 1:
        _console.print(f"The config has {info.tables} non-empty action tables. Only the first runs.")
    for message in slideshow_messages(entries or (), device.config, info, target=target):
        _console.print(message)
    if entries is not None:
        _console.print(_FEEDBACK)
