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
from .exceptions import OpenDisplayError, OpenDisplayTimeoutError
from .sec2.claim import (
    Availability,
    ClaimEnded,
    ClaimFlow,
    Eligibility,
    InvalidClaimCode,
    OwnershipUnconfirmed,
    Phase,
    claim_time,
)

_STATUS = {
    Eligibility.LOCKED: "Locked. Factory reset required",
    Eligibility.CHECKING: "Checking ownership",
    Eligibility.CLAIMED: "Already claimed",
    Eligibility.BUSY: "Display busy",
    Eligibility.CONFIGURE: "Configure the display first",
    Eligibility.UNUSABLE: "Unusable display configuration",
    Eligibility.WAIT: "Please wait",
}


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


async def _input(read: Callable[[bool], str], flow: ClaimFlow, *, selection: bool) -> str:
    """Read one selection key or a bounded hidden line, keeping BLE callbacks live."""
    read(True)
    if selection:
        _console.print(f"BLE display {flow.uid.hex()} eligible. Press 1 to claim or Esc to cancel.")
    else:
        _console.print("Ready. Type the hidden six-digit code and press Enter to claim. Esc cancels.")
    typed = ""
    previous = 0
    while True:
        flow.check_active()
        if not selection:
            await flow.poll_entry()
            seconds = math.ceil(flow.remaining)
            if seconds <= 0:
                raise OpenDisplayError("Claim code expired")
            if seconds != previous:
                print(f"\r{seconds:3}s left   Attempts left: {3 - flow.attempts}", file=sys.stderr, end="", flush=True)
                previous = seconds
        key = read(False)
        if not key:
            await asyncio.sleep(0.02)
        elif selection:
            if key == "1":
                return key
        elif key in ("\n", "\r"):
            print(file=sys.stderr)
            return typed
        elif key in ("\x7f", "\b"):
            typed = typed[:-1]
        elif len(typed) < 8:
            typed += key


async def _available(flow: ClaimFlow, status: Availability) -> None:
    while status.reason != Eligibility.ELIGIBLE:
        if status.recovery_required:
            raise OpenDisplayError("Recovery required")
        message = _STATUS[status.reason]
        if status.reason in (Eligibility.LOCKED, Eligibility.CONFIGURE, Eligibility.UNUSABLE) or (
            status.reason == Eligibility.CLAIMED and status.auth == 2
        ):
            raise OpenDisplayError(message)
        _console.print(message)
        if status.wait_s:
            deadline = claim_time() + status.wait_s
            while (seconds := math.ceil(deadline - claim_time())) > 0:
                flow.check_active()
                print(f"\r{seconds:5}s left", file=sys.stderr, end="", flush=True)
                await asyncio.sleep(min(1.0, max(0, deadline - claim_time())))
            print(file=sys.stderr)
        try:
            status = await flow.refresh()
        except (OpenDisplayTimeoutError, TimeoutError) as exc:
            raise OpenDisplayError("Claim status unknown. Check the display again.") from exc


async def _progress(flow: ClaimFlow) -> None:
    recovery = False
    previous = Phase.READY
    while True:
        phase = flow.phase
        if flow.recovery_wait and not recovery:
            _console.print("Still waiting for ownership confirmation...")
        recovery = flow.recovery_wait
        if phase != previous:
            if phase == Phase.COMMITTING:
                _console.print("Waiting for ownership to be saved...")
            elif phase == Phase.VERIFYING:
                _console.print("Verifying ownership...")
            previous = phase
        await asyncio.sleep(0.05)


async def _enter(flow: ClaimFlow, read: Callable[[bool], str]) -> None:
    while True:
        code = await _input(read, flow, selection=False)
        _console.print("Checking code...")
        try:
            if await flow.submit(code):
                return
        except OwnershipUnconfirmed as exc:
            if not flow.reconciling:
                raise
            _console.print("Ownership unconfirmed. Checking in the background. Press Esc to exit and keep the key.")
            while flow.reconciling:
                try:
                    read(False)
                except OpenDisplayError:
                    raise exc from None
                await asyncio.sleep(0.05)
            await flow.wait_for_verification()
            return
        except InvalidClaimCode as exc:
            _console.print(str(exc))
            continue
        except ClaimEnded as exc:
            if exc.cause == 5:
                raise OpenDisplayError("The code did not match. No attempts left.") from exc
            raise
        finally:
            del code
        _console.print("Code did not match. Try the same display again.")


async def claim_display(flow: ClaimFlow) -> None:
    """Drive a discovered claim through fresh SEC2 verification on its original link."""
    status = flow.availability
    try:
        if status is None:
            raise OpenDisplayError("Claim status unknown")
        await _available(flow, status)
        with _terminal() as read:
            while True:
                await _input(read, flow, selection=True)
                selected = claim_time()
                _console.print("Waiting for the display to draw the code...")
                refusal = await flow.start(selected_at=selected)
                if refusal is None:
                    break
                _console.print("Claim refused.")
                await _available(flow, refusal)
            progress = asyncio.create_task(_progress(flow))
            try:
                await _enter(flow, read)
            finally:
                progress.cancel()
                await asyncio.gather(progress, return_exceptions=True)
    except TimeoutError as exc:
        raise OpenDisplayError("Claim timed out") from exc
    finally:
        await flow.abort()
