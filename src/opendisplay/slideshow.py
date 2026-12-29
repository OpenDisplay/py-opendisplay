"""Edit the slideshow entries in an on-device action table."""

from collections.abc import Sequence
from dataclasses import dataclass

from .models.actions import ActionEffect, ActionEntry, ActionEntryFlags, ActionInfo, ActionStep, ActionTrigger
from .models.config import GlobalConfig
from .models.enums import BinaryInputType
from .models.ident import FirmwareTarget

_BUTTON_MASKS = tuple(1 << button for button in range(8))
_FORWARD_EFFECTS = (ActionEffect.DISPLAY_NEXT, ActionEffect.DISPLAY_SHUFFLE)


@dataclass(frozen=True)
class SlideshowConfig:
    """Button IDs and an optional cadence for showing stored images."""

    next_button: int | None = None
    prev_button: int | None = None
    timer_minutes: int | None = None
    on_wake: bool = False
    shuffle: bool = False

    def __post_init__(self) -> None:
        """Validate the requested triggers before connecting or editing."""
        for button in (self.next_button, self.prev_button):
            if button is not None and not 0 <= button < len(_BUTTON_MASKS):
                raise ValueError("Slideshow button IDs must be between 0 and 7")
        if self.next_button is not None and self.next_button == self.prev_button:
            raise ValueError("Next and previous must use different buttons")
        if self.timer_minutes is not None:
            if self.on_wake:
                raise ValueError("Choose either an awake timer period or deep-sleep wake")
            if not 1 <= self.timer_minutes <= 0xFFFF:
                raise ValueError("The awake timer period must be between 1 and 65535 minutes")
        if self.next_button is None and self.prev_button is None and self.timer_minutes is None and not self.on_wake:
            raise ValueError("Choose at least one slideshow trigger")

    def _entries(self) -> tuple[ActionEntry, ...]:
        advance = ActionEffect.DISPLAY_SHUFFLE if self.shuffle else ActionEffect.DISPLAY_NEXT
        entries = []
        if self.next_button is not None:
            entries.append(
                ActionEntry(ActionTrigger.BUTTON_PRESS, _BUTTON_MASKS[self.next_button], steps=(ActionStep(advance),))
            )
        if self.prev_button is not None:
            entries.append(
                ActionEntry(
                    ActionTrigger.BUTTON_PRESS,
                    _BUTTON_MASKS[self.prev_button],
                    steps=(ActionStep(ActionEffect.DISPLAY_PREV),),
                )
            )
        if self.timer_minutes is not None:
            entries.append(ActionEntry(ActionTrigger.TIMER, self.timer_minutes, steps=(ActionStep(advance),)))
        if self.on_wake:
            entries.append(ActionEntry(ActionTrigger.WAKE, steps=(ActionStep(advance),)))
        return tuple(entries)


def _is_slideshow_entry(entry: ActionEntry) -> bool:
    if entry.flags != ActionEntryFlags.ENABLED or len(entry.steps) != 1:
        return False
    step = entry.steps[0]
    if step.arg0 or step.arg1 or step.delay_cs:
        return False
    if entry.trigger == ActionTrigger.BUTTON_PRESS:
        return entry.trigger_arg in _BUTTON_MASKS and step.effect in (*_FORWARD_EFFECTS, ActionEffect.DISPLAY_PREV)
    if step.effect not in _FORWARD_EFFECTS:
        return False
    return (entry.trigger == ActionTrigger.TIMER and 1 <= entry.trigger_arg <= 0xFFFF) or (
        entry.trigger == ActionTrigger.WAKE and entry.trigger_arg == 0
    )


def _check_conflict(existing: ActionEntry, requested: ActionEntry) -> None:
    if existing.trigger != requested.trigger or not existing.flags & ActionEntryFlags.ENABLED or not existing.steps:
        return
    arg = existing.trigger_arg
    if requested.trigger == ActionTrigger.BUTTON_PRESS:
        if arg == 0 or arg & requested.trigger_arg:
            button = requested.trigger_arg.bit_length() - 1
            raise ValueError(
                f"Slideshow button {button} conflicts with an existing BUTTON_PRESS entry (mask {arg:#06x}). "
                "Change the other action before setting the slideshow."
            )
    elif requested.trigger == ActionTrigger.TIMER or arg == 0:
        # The first enabled TIMER with steps owns the period, even if its period is zero.
        trigger = ActionTrigger(requested.trigger).name
        raise ValueError(
            f"Slideshow conflicts with an existing {trigger} entry. "
            "Change the other action before setting the slideshow."
        )


def apply_slideshow(entries: Sequence[ActionEntry], settings: SlideshowConfig | None) -> tuple[ActionEntry, ...]:
    """Replace canonical slideshow entries or remove them when settings is None.

    Canonical entries are enabled one-step advances on TIMER/WAKE or one-step
    advances/backsteps on a single button, with zero effect arguments and delay.
    The wire has no ownership marker. An identical user-authored entry is treated
    as part of the slideshow. Refuse overlapping enabled actions with steps.
    """
    kept = tuple(entry for entry in entries if not _is_slideshow_entry(entry))
    if settings is None:
        return kept
    requested = settings._entries()  # pylint: disable=protected-access
    for entry in kept:
        for new_entry in requested:
            _check_conflict(entry, new_entry)
    return kept + requested


def _configured_button_ids(config: GlobalConfig, *, bg22: bool) -> set[int]:
    buttons: set[int] = set()
    for inputs in config.binary_inputs:
        if inputs.published_button_byte_index is None:
            continue
        if inputs.input_type == BinaryInputType.DIGITAL:
            # Both runners use the pin slot as the low three bits of the ID.
            # ESP32 also accepts a zero pins_used mask as its legacy default.
            mask = inputs.input_flags or (0 if bg22 else 0xFF)
            buttons.update(
                slot for slot, pin in enumerate(inputs.reserved_pins[:8]) if pin != 0xFF and mask & (1 << slot)
            )
        elif (
            not bg22
            and inputs.input_type == BinaryInputType.ADC_LADDER
            and inputs.reserved_pins[:1] not in (b"", b"\xff")
        ):
            count, base = inputs.reserved.ljust(2, b"\x00")[:2]
            if 1 <= count <= inputs.MAX_LADDER_BUTTONS and base + count <= 8:
                buttons.update(range(base, base + count))
    return buttons


def slideshow_messages(
    entries: Sequence[ActionEntry],
    config: GlobalConfig | None,
    info: ActionInfo,
    *,
    target: FirmwareTarget | int | None,
) -> list[str]:
    """Describe configured playback and return warnings without querying the device."""
    slides = [entry for entry in entries if _is_slideshow_entry(entry)]
    esp32 = target == FirmwareTarget.ESP32
    deep_sleep = config.power.deep_sleep_enabled if config is not None else None
    buttons = _configured_button_ids(config, bg22=target == FirmwareTarget.EFR32BG22) if config is not None else None
    messages = []
    for entry in slides:
        if entry.trigger == ActionTrigger.WAKE:
            if target in FirmwareTarget and target not in (FirmwareTarget.ESP32, FirmwareTarget.THIRD_PARTY):
                messages.append("Warning: this firmware cannot start the slideshow on wake from deep sleep.")
            elif deep_sleep is False:
                messages.append("Warning: deep sleep is disabled. The slideshow cannot advance on wake.")
            elif esp32 and config is not None:
                period = config.power.deep_sleep_time_seconds
                messages.append(f"Slideshow advances about every {period} s (the stored deep-sleep interval).")
            else:
                messages.append("Warning: could not confirm the slideshow's deep-sleep wake interval.")
        elif entry.trigger == ActionTrigger.TIMER:
            messages.append(f"Slideshow advances every {entry.trigger_arg} awake minutes.")
            if esp32 and deep_sleep:
                messages.append(
                    "Warning: the device deep-sleeps and the timer starts again at every wake, "
                    "so it may never advance. Use --wake or on_wake=True in Python instead."
                )
        else:
            button = entry.trigger_arg.bit_length() - 1
            if buttons is not None and button not in buttons:
                messages.append(
                    f"Warning: no binary input provides button {button}. That slideshow action cannot fire."
                )
    if info.inactive:
        detail = " The slideshow's own entries may be among them." if slides else ""
        messages.append(
            f"Warning: part of the action table will not run as configured on this firmware "
            f"({info.inactive} inactive).{detail}"
        )
    return messages
