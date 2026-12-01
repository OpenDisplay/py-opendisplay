"""The answer to an extended CMD_DEEP_SLEEP (0x0053, protocol 2.7): the cycle now in force."""

from __future__ import annotations

from enum import Enum
from typing import NamedTuple


class DeepSleepCycleStatus(Enum):
    """Where the device keeps the cycle it ACKed (OD_DEEP_SLEEP_CYCLE_*)."""

    RTC = "rtc"  # held in RTC memory: dropped by a reset, a config write or the next extended 0x0053
    PERSISTED = "persisted"  # written into the stored deep_sleep_time_seconds
    UNCHANGED = "unchanged"  # PERSIST asked, and the stored value was already that cycle


class DeepSleepCycle(NamedTuple):
    """What the device ACKed before it went to sleep."""

    status: DeepSleepCycleStatus
    cycle_seconds: int  # the cycle now in force: every wake after the first is this far apart
