"""The Battery and State columns of ``opendisplay scan``: what an advertisement says about them."""

from __future__ import annotations

import dataclasses
import io

import pytest
from rich.console import Console

from opendisplay import cli
from opendisplay.cli import _battery_text, _scan_state
from opendisplay.models.advertisement import parse_advertisement

FRESH_3_0 = "ffffffffffffffffffffff860016"  # no config, claim mode, not claimed (captured from hardware)
CONFIGURED_OPEN = "0a000000000000000000007e8a10"  # ordinary 2.x device without a key
CONFIGURED_KEYED = "0a000000000000000000007e8a18"  # status bit 3: a session (2.x: the key) is required
CLAIMED_UNCONFIGURED = "ffffffffffffffffffffff86001a"  # claimed 3.0 device whose config lacks drive data


@pytest.mark.parametrize(
    ("payload", "state"),
    [
        (FRESH_3_0, "awaiting claim, unconfigured"),
        (CONFIGURED_OPEN, ""),
        (CONFIGURED_KEYED, "key required"),
        (CLAIMED_UNCONFIGURED, "key required, unconfigured"),
    ],
)
def test_scan_state(payload: str, state: str) -> None:
    assert _scan_state(parse_advertisement(bytes.fromhex(payload))) == state


def test_scan_state_without_an_advertisement() -> None:
    assert _scan_state(None) == ""


def test_battery_text() -> None:
    assert _battery_text(4200) == "100% (4200 mV)"
    assert _battery_text(0) == "\u2014"  # no battery measured: not an empty one


async def test_scan_lists_the_battery_of_each_display(monkeypatch: pytest.MonkeyPatch) -> None:
    adv = parse_advertisement(bytes.fromhex(CONFIGURED_OPEN))
    found = {
        "OD000001": ("AA:BB:CC:00:00:01", dataclasses.replace(adv, battery_mv=4200)),
        "OD000002": ("AA:BB:CC:00:00:02", dataclasses.replace(adv, battery_mv=0)),
    }

    async def discover(timeout: float) -> dict:
        return found

    output = io.StringIO()
    monkeypatch.setattr(cli, "discover_devices_with_adv", discover)
    monkeypatch.setattr(cli, "_console", Console(file=output, width=120))

    await cli._scan(1.0, output_json=False)

    rows = {name: line for line in output.getvalue().splitlines() for name in found if name in line}
    assert "100% (4200 mV)" in rows["OD000001"]
    assert "mV" not in rows["OD000002"]
