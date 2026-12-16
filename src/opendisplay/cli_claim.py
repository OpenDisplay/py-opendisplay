"""Private, non-blocking terminal interaction for direct BLE claims."""

from __future__ import annotations

import asyncio
import math
import os
import select
import sys
from collections.abc import Callable, Coroutine, Iterator
from contextlib import contextmanager
from typing import Any

from .cli_common import _console
from .exceptions import OpenDisplayError
from .sec2.claim import ClaimFlow, InvalidClaimCode, OwnershipUnconfirmed, Phase


@contextmanager
def _terminal() -> Iterator[Callable[[bool], str]]:
    """Keep echo off across retries and discard typeahead before each new prompt."""
    if sys.platform != "linux" or sys.stdin is None or not sys.stdin.isatty():
        raise OpenDisplayError("Claiming requires a private interactive Linux terminal")
    import termios  # pylint: disable=import-outside-toplevel
    import tty  # pylint: disable=import-outside-toplevel

    fd = sys.stdin.fileno()

    def read(flush: bool) -> str:
        if flush:
            termios.tcflush(fd, termios.TCIFLUSH)
            return ""
        if not select.select([fd], [], [], 0)[0]:
            return ""
        key = os.read(fd, 1)
        if key in (b"", b"\x04", b"\x1b"):
            raise OpenDisplayError("Claim cancelled")
        return key.decode("ascii", "replace")

    try:
        saved = tty.setcbreak(fd)
    except termios.error as exc:
        raise OpenDisplayError("Cannot disable terminal echo") from exc
    try:
        yield read
    finally:
        termios.tcsetattr(fd, termios.TCSAFLUSH, saved)


async def _input(read: Callable[[bool], str], flow: ClaimFlow) -> str:
    """Keep BLE callbacks live while reading hidden input."""
    read(True)
    _console.print("Ready. Ignore stale images. Type the new six-digit code and press Enter. Esc cancels.")
    typed = ""
    overflow = 0
    previous = 0
    while True:
        flow.check_active()
        seconds = math.ceil(flow.remaining)
        if seconds != previous:
            print(f"\r{seconds:3}s left   Attempts left: {3 - flow.attempts}", file=sys.stderr, end="", flush=True)
            previous = seconds
        key = read(False)
        if not key:
            await asyncio.sleep(0.02)
        elif key in ("\n", "\r"):
            print(file=sys.stderr)
            return "" if overflow else typed
        elif key in ("\x7f", "\b"):
            if overflow:
                overflow -= 1
            else:
                typed = typed[:-1]
        elif len(typed) < 7:
            typed += key
        else:
            overflow += 1


async def _wait[T](operation: Coroutine[Any, Any, T], read: Callable[[bool], str], flow: ClaimFlow, label: str) -> T:
    """Keep the original countdown and Escape live through every BLE wait."""
    task = asyncio.create_task(operation)
    previous = None
    try:
        while not task.done():
            seconds = math.ceil(flow.remaining)
            if previous != seconds:
                print(f"\r{seconds:3}s left   {label}", file=sys.stderr, end="", flush=True)
                previous = seconds
            await asyncio.wait((task,), timeout=0.05)
            if not task.done():
                read(False)
                flow.check_active()
        return task.result()
    finally:
        print(file=sys.stderr)
        if not task.done():
            task.cancel()
            await asyncio.wait((task,), timeout=flow.remaining)
            if not task.done():
                task.cancel()
                task.add_done_callback(lambda finished: None if finished.cancelled() else finished.exception())
                if flow.phase in (Phase.INSTALLING, Phase.UNCONFIRMED):
                    raise OwnershipUnconfirmed("Ownership unconfirmed. Keep the staged key for recovery")
            elif not task.cancelled():
                task.result()


async def claim_display(flow: ClaimFlow) -> None:
    """Run a selected claim with no terminal echo or automatic resubmission."""
    try:
        with _terminal() as read:
            _console.print("Waiting for the display to draw the code...")
            await _wait(flow.start(), read, flow, "Preparing")
            while True:
                code = await _input(read, flow)
                try:
                    if await _wait(flow.submit(code), read, flow, "Confirming"):
                        return
                except InvalidClaimCode as exc:
                    _console.print(str(exc))
                    continue
                finally:
                    del code
                _console.print("Code did not match. Try the same display again.")
    except TimeoutError as exc:
        raise OpenDisplayError("Claim timed out") from exc
    finally:
        await flow.abort()
