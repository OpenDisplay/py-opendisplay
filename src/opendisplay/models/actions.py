"""Action-table entries, steps and runner statistics."""

from dataclasses import dataclass
from enum import IntEnum, IntFlag


class ActionTrigger(IntEnum):
    """Events that can start an action entry."""

    NONE = 0
    BOOT = 1
    BUTTON_PRESS = 2
    BUTTON_LONG = 3
    NFC_FIELD = 4
    HOST = 5
    TEMP_ENTER = 6
    TEMP_EXIT = 7
    TIMER = 8
    WAKE = 9


class ActionEffect(IntEnum):
    """Effects that can run in an action step."""

    NONE = 0
    LED = 1
    LED_STOP = 2
    DISPLAY_SLOT = 3
    BUZZER = 4
    DISPLAY_NEXT = 5
    DISPLAY_SHUFFLE = 6
    DISPLAY_PREV = 7
    DISPLAY_STORE_SLOT = 8  # arg0: stable store ID, arg1: local slot


class ActionEntryFlags(IntFlag):
    """Entry flags, including unknown bits preserved on read."""

    ENABLED = 1


@dataclass(frozen=True)
class ActionStep:
    """One effect followed by a delay in centiseconds."""

    effect: ActionEffect | int
    arg0: int = 0
    arg1: int = 0
    delay_cs: int = 0


@dataclass(frozen=True)
class ActionEntry:
    """An event match and its ordered steps."""

    trigger: ActionTrigger | int
    trigger_arg: int = 0
    flags: ActionEntryFlags | int = ActionEntryFlags.ENABLED
    steps: tuple[ActionStep, ...] = ()


@dataclass(frozen=True)
class ActionInfo:
    """Runner counts and last event. Support counts wrap modulo 256."""

    entries: int
    active: int
    inactive: int
    rejected: int
    last_trigger: ActionTrigger | int
    fire_count: int
    last_temp_c: int
    tables: int | None = None
