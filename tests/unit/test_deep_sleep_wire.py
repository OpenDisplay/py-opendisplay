"""CMD_DEEP_SLEEP (0x0053) wire bytes, from the shared vectors in tests/fixtures/deep_sleep_vectors.json.

Protocol 2.7 adds an extended form: [first:2 BE][ver=1][flags][cycle:4 LE][first32:4 LE], sleep
``first`` now and wake every ``cycle`` after that, PERSIST writing the cycle into the stored
config. It is ACKed before the device sleeps: [0x00][0x53][status][cycle:4 LE]. Firmware_Unified
3.3.0 (shared/core/od_deep_sleep.c, targets/esp32-idf device_control.cpp).
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from opendisplay.exceptions import DeepSleepRefusedError
from opendisplay.models.deep_sleep import DeepSleepCycle, DeepSleepCycleStatus
from opendisplay.protocol.commands import build_deep_sleep_command
from opendisplay.protocol.responses import parse_deep_sleep_answer

VECTORS = json.loads((Path(__file__).parents[1] / "fixtures" / "deep_sleep_vectors.json").read_text())


def _named(cases: list[dict[str, Any]]) -> Any:
    return pytest.mark.parametrize("case", cases, ids=[c["name"] for c in cases])


@_named(VECTORS["requests"])
def test_request_bytes(case: dict[str, Any]) -> None:
    assert build_deep_sleep_command(**case["args"]).hex() == case["hex"]


@_named(VECTORS["refused"])
def test_out_of_range_requests_are_refused_before_sending(case: dict[str, Any]) -> None:
    with pytest.raises(ValueError):
        build_deep_sleep_command(**case["args"])


@_named(VECTORS["answers"])
def test_answers_name_the_status_and_the_cycle_in_force(case: dict[str, Any]) -> None:
    answer = parse_deep_sleep_answer(bytes.fromhex(case["hex"]))

    assert answer == DeepSleepCycle(DeepSleepCycleStatus(case["status"]), case["cycle_seconds"])


def test_a_two_byte_ack_is_no_cycle_answer() -> None:
    """Firmware before 2.7 (or a Silabs board) ACKs the short form: it ignored the tail."""
    assert parse_deep_sleep_answer(bytes.fromhex("0053")) is None


@pytest.mark.parametrize(
    ("code", "awake", "match"),
    [
        (0x00, False, "not support"),
        (0x01, True, "disabled"),
        (0x02, True, "mains"),
        (0x03, True, "arguments"),
        (0x04, True, "save"),
    ],
)
def test_a_refusal_names_its_reason_and_whether_the_device_is_still_awake(code: int, awake: bool, match: str) -> None:
    with pytest.raises(DeepSleepRefusedError, match=match) as info:
        parse_deep_sleep_answer(bytes([0xFF, 0x53, code, 0x00]))

    assert info.value.code == code
    assert info.value.still_awake is awake
