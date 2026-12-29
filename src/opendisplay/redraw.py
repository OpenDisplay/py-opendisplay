"""Which displays are redrawing their panel: an in-process record, no I/O.

A display that redraws goes silent: no advertisements, and commands are held until the refresh
ends (Firmware_Unified: Bluetooth starts only after the boot screen; ``loop()`` is blocked for a
whole refresh). Telling "redrawing" from "gone" is impossible over the air. So the library notes
"this display is redrawing until T" whenever it sends something that makes the firmware redraw,
and connects and replies wait until T instead of failing at their normal timeout. Waiting ends as
soon as the display answers.

A note is keyed by every identity the library knows for the display (name, BLE address, host),
case-insensitively. A note only ever extends; it is never cleared early, and simply expires.
"""

from __future__ import annotations

import asyncio
import contextlib
import contextvars
import time
from collections.abc import Awaitable, Callable, Iterator, Sequence
from typing import Final, TypeVar

_T = TypeVar("_T")

REDRAW_ALLOWANCE_S: Final = 60.0  # firmware: a refresh takes up to 60 s
BUSY_RETRY_S: Final = 10.0  # ≤ 6 BUSY a minute against the device limiter's 10 (SECURITY_V2 § 8.7)
REDRAW_HINT: Final = (
    "If the display is redrawing (some colour panels take about 30 s after a power-up, reboot or "
    "config change), try again in 30 s."
)

_clock: Callable[[], float] = time.monotonic
_sleep = asyncio.sleep
_deadlines: dict[str, float] = {}
# A store display confirms support across reconnects, only for the duration of its own redraw.
_store_deadlines: dict[str, float] = {}

#: Called each time the library actually waits past a normal timeout for a redraw (the CLI prints
#: one line from it). ``None``: nobody is told.
waiting_hook: Callable[[], None] | None = None  # pylint: disable=invalid-name  # a hook, reassigned


def notify_waiting() -> None:
    """Tell ``waiting_hook`` that a wait for a redraw is happening now."""
    if waiting_hook is not None:
        waiting_hook()


def _keys(keys: Sequence[str | None]) -> list[str]:
    return [k.lower() for k in keys if k]


_no_wait: contextvars.ContextVar[bool] = contextvars.ContextVar("opendisplay_redraw_no_wait", default=False)


@contextlib.contextmanager
def no_wait() -> Iterator[None]:
    """Reads in this block keep their normal timeout: a probe whose silence is its answer.

    Firmware that lacks a command stays silent (READ_IDENT before 3.0, PIPE_WRITE, NFC); waiting
    out a redraw there would turn a 2 s "not supported" into up to ``REDRAW_ALLOWANCE_S``.
    """
    token = _no_wait.set(True)
    try:
        yield
    finally:
        _no_wait.reset(token)


def mark_redrawing(*keys: str | None, allowance: float = REDRAW_ALLOWANCE_S, store_display: bool = False) -> None:
    """Note that the display known by ``keys`` is redrawing for up to ``allowance`` seconds."""
    deadline = _clock() + allowance
    for key in _keys(keys):
        _deadlines[key] = max(_deadlines.get(key, 0.0), deadline)
        if store_display:
            _store_deadlines[key] = max(_store_deadlines.get(key, 0.0), deadline)


def store_redrawing(*keys: str | None) -> bool:
    """Whether this device may still be refreshing a stored image it agreed to display."""
    now = _clock()
    return any(_store_deadlines.get(key, 0.0) > now for key in _keys(keys))


def link(*keys: str | None) -> None:
    """Give every key the latest deadline any of them has (a name resolved to an address)."""
    names = _keys(keys)
    for deadlines in (_deadlines, _store_deadlines):
        latest = max((deadlines.get(k, 0.0) for k in names), default=0.0)
        if latest > _clock():
            for key in names:
                deadlines[key] = latest


def remaining(*keys: str | None) -> float:
    """Seconds until the latest pending deadline among ``keys``; 0.0 when none is pending.

    Always 0.0 inside ``no_wait()``.
    """
    if _no_wait.get():
        return 0.0
    latest = max((_deadlines.get(k, 0.0) for k in _keys(keys)), default=0.0)
    return max(0.0, latest - _clock())


async def retry_busy(op: Callable[[], Awaitable[_T]], *keys: str | None) -> _T:
    """Run a SEC2 handshake start; on BUSY, retry it every ``BUSY_RETRY_S`` until the redraw ends.

    BUSY means a display pass holds the device, and each one counts in the device's handshake rate
    limiter (SECURITY_V2 § 8.7), so retries are spaced, not immediate. Without a pending note the
    allowance starts at the first BUSY. Every other error, ``RateLimitedError`` included, is raised
    at once.
    """
    from .sec2.errors import Sec2BusyError  # pylint: disable=import-outside-toplevel  # no cycle at import

    deadline: float | None = None
    while True:
        try:
            return await op()
        except Sec2BusyError:
            if deadline is None:  # a pending note, or one allowance from this first BUSY
                deadline = _clock() + (remaining(*keys) or REDRAW_ALLOWANCE_S)
                mark_redrawing(*keys, allowance=deadline - _clock())
            notify_waiting()
            await _sleep(BUSY_RETRY_S)
            if _clock() >= deadline:
                raise


def _reset() -> None:
    """Forget every note (tests)."""
    _deadlines.clear()
    _store_deadlines.clear()
