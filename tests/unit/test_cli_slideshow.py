"""The slideshow CLI delegates edits and reports runner support."""

from contextlib import asynccontextmanager
from dataclasses import replace
from types import SimpleNamespace

import pytest
from test_device_api import ESP32_CONFIG

from opendisplay import (
    ActionEffect,
    ActionEntry,
    ActionInfo,
    ActionRunnerNotSupportedError,
    ActionStep,
    ActionTrigger,
    cli,
    cli_slideshow,
)
from opendisplay.models.config import BinaryInputs
from opendisplay.models.enums import BinaryInputType, PowerMode
from opendisplay.models.ident import FirmwareTarget
from opendisplay.slideshow import SlideshowConfig, slideshow_messages


@pytest.mark.parametrize(
    ("command", "options", "expected", "target", "power_mode", "interval", "message"),
    [
        (
            "set",
            ["--timer", "30", "--next-button", "0", "--prev-button", "7", "--shuffle"],
            SlideshowConfig(next_button=0, prev_button=7, timer_minutes=30, shuffle=True),
            FirmwareTarget.ESP32,
            PowerMode.BATTERY,
            1800,
            "the timer starts again at every wake, so it may never advance. Use --wake or on_wake=True in Python",
        ),
        (
            "set",
            ["--wake"],
            SlideshowConfig(on_wake=True),
            FirmwareTarget.ESP32,
            PowerMode.BATTERY,
            1800,
            "advances about every 1800 s (the stored deep-sleep interval).",
        ),
        (
            "set",
            ["--wake"],
            SlideshowConfig(on_wake=True),
            FirmwareTarget.ESP32,
            PowerMode.USB,
            1800,
            "deep sleep is disabled. The slideshow cannot advance on wake.",
        ),
        (
            "set",
            ["--wake"],
            SlideshowConfig(on_wake=True),
            FirmwareTarget.ESP32,
            PowerMode.BATTERY,
            0,
            "deep sleep is disabled. The slideshow cannot advance on wake.",
        ),
        (
            "set",
            ["--wake"],
            SlideshowConfig(on_wake=True),
            FirmwareTarget.EFR32BG22,
            PowerMode.BATTERY,
            1800,
            "this firmware cannot start the slideshow on wake from deep sleep.",
        ),
        (
            "off",
            [],
            None,
            FirmwareTarget.ESP32,
            PowerMode.USB,
            0,
            "part of the action table will not run as configured on this firmware",
        ),
    ],
)
def test_slideshow_edit_cli(
    monkeypatch, capsys, command, options, expected, target, power_mode, interval, message
) -> None:
    legacy = SimpleNamespace(config=None)

    async def set_slideshow(settings: SlideshowConfig | None) -> ActionInfo:
        assert settings == expected
        legacy.config = replace(
            ESP32_CONFIG,
            power=replace(ESP32_CONFIG.power, power_mode=power_mode, deep_sleep_time_seconds=interval),
            binary_inputs=[],
        )
        return ActionInfo(2, 1, 1, 0, 0, 0, 0, 1)

    @asynccontextmanager
    async def open_device(kwargs):
        assert kwargs["device_name"] == "OD123456"
        legacy.set_slideshow = set_slideshow
        yield SimpleNamespace(legacy=legacy, profile=SimpleNamespace(target=target))

    monkeypatch.setattr(cli_slideshow, "_open_device", open_device)
    args = cli._build_parser().parse_args(["slideshow", command, "--device", "OD123456", *options])
    args.func(args)
    output = " ".join(capsys.readouterr().err.split())
    assert ("Slideshow configured." if expected else "Slideshow off.") in output
    assert "(1 inactive)" in output
    assert ("The slideshow's own entries may be among them." in output) == (expected is not None)
    assert message in output
    if expected is not None and expected.timer_minutes:
        assert "advances every 30 awake minutes" in output
        assert "no binary input provides button 0" in output
        assert "no binary input provides button 7" in output


@pytest.mark.parametrize(
    ("target", "mask", "byte_index", "provided"),
    [
        (FirmwareTarget.ESP32, 0b101, 0, {0, 6, 7}),
        (FirmwareTarget.ESP32, 0, 0, {0, 1, 6, 7}),
        (FirmwareTarget.ESP32, 0, 0xFF, {6, 7}),
        (FirmwareTarget.THIRD_PARTY, 0, 0, {0, 1, 6, 7}),
        (None, 0, 0, {0, 1, 6, 7}),
        (FirmwareTarget.EFR32BG22, 0, 0, set()),
        (FirmwareTarget.EFR32BG22, 0b111, 0, {0, 1}),
    ],
)
def test_slideshow_button_ids_follow_the_firmware(target, mask, byte_index, provided) -> None:
    digital = BinaryInputs(
        instance_number=3,
        input_type=BinaryInputType.DIGITAL,
        display_as=0,
        reserved_pins=b"\x00\x04" + b"\xff" * 6,
        input_flags=mask,
        invert=0,
        pullups=0,
        pulldowns=0,
        button_data_byte_index=byte_index,
    )
    ladder = BinaryInputs.adc_ladder(
        instance_number=1, adc_pin=4, id_base=6, button_data_byte_index=1, thresholds=[4000, 2000, 0]
    )
    ladder = replace(ladder, reserved=ladder.reserved[:2] + bytes(10))
    config = replace(ESP32_CONFIG, binary_inputs=[digital, ladder])
    entries = [
        ActionEntry(ActionTrigger.BUTTON_PRESS, 1 << button, steps=(ActionStep(ActionEffect.DISPLAY_NEXT),))
        for button in range(8)
    ]
    messages = slideshow_messages(entries, config, ActionInfo(8, 8, 0, 0, 0, 0, 0), target=target)
    assert messages == [
        f"Warning: no binary input provides button {button}. That slideshow action cannot fire."
        for button in range(8)
        if button not in provided
    ]


@pytest.mark.parametrize("with_table", [False, True])
def test_slideshow_show_cli(monkeypatch, capsys, with_table) -> None:
    async def read_action_info() -> ActionInfo:
        return ActionInfo(2, 1, 1, 0, 0, 0, 0, 2) if with_table else ActionInfo(0, 0, 0, 0, 0, 0, 0, 0)

    async def read_action_table() -> tuple[ActionEntry, ...] | None:
        if not with_table:
            return None
        return (
            ActionEntry(ActionTrigger.TIMER, 15, steps=(ActionStep(ActionEffect.DISPLAY_SHUFFLE),)),
            ActionEntry(ActionTrigger.WAKE, steps=(ActionStep(ActionEffect.DISPLAY_NEXT),)),
        )

    @asynccontextmanager
    async def open_device(kwargs):
        assert kwargs["host"] == "display.local"
        yield SimpleNamespace(
            legacy=SimpleNamespace(read_action_info=read_action_info, read_action_table=read_action_table, config=None),
            profile=SimpleNamespace(target=FirmwareTarget.ESP32),
        )

    monkeypatch.setattr(cli_slideshow, "_open_device", open_device)
    args = cli._build_parser().parse_args(["slideshow", "show", "--host", "display.local"])
    args.func(args)
    output = capsys.readouterr().err
    if not with_table:
        assert "No action table." in output
        assert "disables built-in LED" not in output
        return
    assert "TIMER every 15 awake minutes" in output
    assert "Slideshow advances every 15 awake minutes." in output
    assert "WAKE at the configured deep-sleep interval" in output
    assert "DISPLAY_SHUFFLE" in output
    assert "inactive: 1" in output
    assert "2 non-empty action tables" in output
    assert "disables built-in LED and buzzer feedback" in output


def test_slideshow_unsupported_cli(monkeypatch, capsys) -> None:
    async def read_action_info() -> ActionInfo:
        raise ActionRunnerNotSupportedError("Action runner is not supported (ACTION_INFO refused)")

    @asynccontextmanager
    async def open_device(_):
        yield SimpleNamespace(
            legacy=SimpleNamespace(read_action_info=read_action_info), profile=SimpleNamespace(target=None)
        )

    monkeypatch.setattr(cli_slideshow, "_open_device", open_device)
    args = cli._build_parser().parse_args(["slideshow", "show", "--device", "OD123456"])
    with pytest.raises(SystemExit) as error:
        args.func(args)
    assert error.value.code == 1
    assert "Action runner is not supported" in capsys.readouterr().err


def test_slideshow_cli_timer_and_wake_are_mutually_exclusive() -> None:
    with pytest.raises(SystemExit) as error:
        cli._build_parser().parse_args(["slideshow", "set", "--device", "OD123456", "--timer", "15", "--wake"])
    assert error.value.code == 2
