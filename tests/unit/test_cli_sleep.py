"""`opendisplay sleep`: the short form, and a first sleep then a cycle (--first / --every / --save)."""

from __future__ import annotations

from datetime import datetime
from typing import Any

import pytest

from opendisplay import cli
from opendisplay.models.deep_sleep import DeepSleepCycle, DeepSleepCycleStatus


class _Opened:
    def __init__(self, legacy: object) -> None:
        self.legacy = legacy

    async def __aenter__(self) -> _Opened:
        return self

    async def __aexit__(self, *exc: object) -> None:
        return None


class _Sleeper:
    def __init__(self, answer: DeepSleepCycle | None) -> None:
        self.answer = answer
        self.calls: list[dict[str, Any]] = []

    async def deep_sleep(self, **kwargs: Any) -> DeepSleepCycle | None:
        self.calls.append(kwargs)
        return self.answer


def _sleep(monkeypatch: pytest.MonkeyPatch, *argv: str, answer: DeepSleepCycle | None = None) -> _Sleeper:
    sleeper = _Sleeper(answer)
    monkeypatch.setattr(cli, "_open_device", lambda kwargs: _Opened(sleeper))
    args = cli._build_parser().parse_args(["sleep", "--device", "OD405BD8", "--no-wait", *argv])
    args.func(args)
    return sleeper


def test_plain_sleep_is_the_short_form(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    sleeper = _sleep(monkeypatch)

    assert sleeper.calls == [{"duration_seconds": None, "cycle_seconds": None, "persist": False}]
    assert "until its next wake" in capsys.readouterr().err


def test_every_and_save_send_a_stored_cycle(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    answer = DeepSleepCycle(DeepSleepCycleStatus.PERSISTED, 3600)

    sleeper = _sleep(monkeypatch, "--first", "600", "--every", "3600", "--save", answer=answer)

    assert sleeper.calls == [{"duration_seconds": 600, "cycle_seconds": 3600, "persist": True}]
    out = capsys.readouterr().err
    assert "every 3600 s" in out and "saved" in out


def test_save_needs_every(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit):
        _sleep(monkeypatch, "--save")

    assert "--save needs --every" in capsys.readouterr().err


@pytest.mark.parametrize(
    ("value", "seconds"),
    [
        ("90", 90),
        ("07:00", 9 * 3600),  # from 22:00: the next 07:00 is tomorrow
        ("23:30", 90 * 60),  # later today
        ("22:00", 24 * 3600),  # this very minute: the next one
    ],
)
def test_first_takes_seconds_or_a_time_of_day(value: str, seconds: int) -> None:
    assert cli._parse_first_sleep(value, now=datetime(2026, 12, 1, 22, 0)) == seconds


@pytest.mark.parametrize("value", ["soon", "25:00", "7:60", "-5"])
def test_first_refuses_anything_else(value: str) -> None:
    with pytest.raises(ValueError):
        cli._parse_first_sleep(value, now=datetime(2026, 12, 1, 22, 0))


def test_the_help_names_the_command_it_sends() -> None:
    parser = cli._build_parser()
    sleep = parser._subparsers._group_actions[0].choices["sleep"]  # type: ignore[union-attr]

    assert "0x0053" in sleep.description or "0x0053" in (sleep.format_help())
    assert "0x0052" not in sleep.format_help()
