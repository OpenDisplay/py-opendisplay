"""Private, non-blocking terminal interaction for direct BLE claims."""

from __future__ import annotations

import asyncio
import math
import os
import select
import sys
from collections.abc import Callable, Iterator
from contextlib import contextmanager

from .cli_common import _console
from .exceptions import OpenDisplayError
from .sec2.claim import ClaimFlow, InvalidClaimCode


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
            return typed
        elif key in ("\x7f", "\b"):
            typed = typed[:-1]
        elif len(typed) < 8:
            typed += key


async def claim_display(flow: ClaimFlow) -> None:
    """Run a selected claim with no terminal echo or automatic resubmission."""
    try:
        with _terminal() as read:
            _console.print("Waiting for the display to draw the code...")
            await flow.start()
            while True:
                code = await _input(read, flow)
                try:
                    submission = asyncio.create_task(flow.submit(code))
                    while not submission.done():
                        await asyncio.wait((submission,), timeout=0.05)
                        if not submission.done():
                            read(False)
                    if submission.result():
                        return
                except InvalidClaimCode as exc:
                    _console.print(str(exc))
                    continue
                finally:
                    del code
                    if not submission.done():
                        submission.cancel()
                        await asyncio.gather(submission, return_exceptions=True)
                        if not submission.cancelled():
                            submission.result()
                _console.print("Code did not match. Try the same display again.")
    except TimeoutError as exc:
        raise OpenDisplayError("Claim timed out") from exc
    finally:
        await flow.abort()
