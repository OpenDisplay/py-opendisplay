"""Portable line input for direct BLE claims."""

from __future__ import annotations

import asyncio
import math
import sys
from collections.abc import Coroutine
from concurrent.futures import Future
from contextlib import redirect_stdout
from threading import Thread
from typing import Any

from .cli_common import _console
from .exceptions import OpenDisplayError
from .sec2.claim import ClaimFlow, InvalidClaimCode, OwnershipUnconfirmed, Phase
from .transport.connection import DROPPED_CLIENT_CLOSE_TIMEOUT

_POLL = 0.05
_CLEANUP_LIMIT = 2 * DROPPED_CLIENT_CLOSE_TIMEOUT  # Both teardown steps of a normal disconnect.
_GRACE = 0.2  # A cleanup that ends at the deadline may still report its error.
_FAILED = (Phase.ENDED, Phase.UNCONFIRMED)  # The flow has retired itself and is cleaning up.


async def _input(flow: ClaimFlow) -> str:
    """Read exactly one line while BLE callbacks and the claim deadline stay live."""
    flow.check_active()
    _console.print("Ready. Ignore stale images. Type the new six-digit code and press Enter. Ctrl+C cancels.")
    print(f"{math.ceil(flow.remaining)}s left   Attempts left: {3 - flow.attempts}", file=sys.stderr, flush=True)
    answer: Future[str] = Future()

    def read() -> None:
        try:
            answer.set_result(input())
        except (EOFError, KeyboardInterrupt, OSError, RuntimeError, ValueError):
            answer.set_exception(OpenDisplayError("Claim cancelled"))

    # asyncio.run waits for executor workers at shutdown. A blocked read must
    # instead be abandoned on failure, which ends setup before any more prompts.
    # Route input() to the same stderr stream as the prompt. With stdin and
    # stdout both on a terminal, CPython can hold the C stdin lock during
    # interactive readline and block process exit even for a daemon thread.
    with redirect_stdout(sys.stderr):
        Thread(target=read, daemon=True).start()
        while True:
            flow.check_active()
            if answer.done():
                return answer.result()
            await asyncio.sleep(0.05)


async def _wait[T](operation: Coroutine[Any, Any, T], flow: ClaimFlow, label: str) -> T:
    """Keep the original countdown live through every BLE wait."""
    task = asyncio.create_task(operation)
    previous = None
    try:
        while not task.done():
            seconds = math.ceil(flow.remaining)
            if previous != seconds:
                print(f"\r{seconds:3}s left   {label}", file=sys.stderr, end="", flush=True)
                previous = seconds
            await asyncio.wait((task,), timeout=_POLL)
            if task.done():
                break
            if flow.phase not in _FAILED:
                flow.check_active()
            elif not flow.remaining:
                raise TimeoutError
    finally:
        print(file=sys.stderr)
        await _settle(task, flow)
    return task.result()


async def _settle(task: asyncio.Task[Any], flow: ClaimFlow) -> None:
    """Stop waiting for the operation, but give its cleanup a short time to finish.

    Ctrl+C during that time ends it at once. An unsent key may then stay staged, which is safe.
    """
    try:
        if not task.done():
            # A failed flow is already closing the link and discarding an unsent key.
            # Cancelling it here would hide its error and leave that key staged.
            if flow.phase not in _FAILED:
                task.cancel()
            await asyncio.wait((task,), timeout=min(flow.remaining, _CLEANUP_LIMIT) + _GRACE)
    finally:
        _report(task, flow)


def _report(task: asyncio.Task[Any], flow: ClaimFlow) -> None:
    """Raise what the flow knows. It matters more than why the wait ended, Ctrl+C included."""
    if not task.done():
        task.cancel()
        task.add_done_callback(lambda finished: None if finished.cancelled() else finished.exception())
    elif not task.cancelled():
        if flow.phase in _FAILED:
            task.result()
        return
    if flow.phase in (Phase.INSTALLING, Phase.UNCONFIRMED):
        raise OwnershipUnconfirmed("Ownership unconfirmed. Keep the staged key for recovery")


async def claim_display(flow: ClaimFlow) -> None:
    """Run a selected claim without automatic resubmission."""
    try:
        _console.print("Waiting for the display to draw the code...")
        await _wait(flow.start(), flow, "Preparing")
        while True:
            code = await _input(flow)
            try:
                if await _wait(flow.submit(code), flow, "Confirming"):
                    return
            except InvalidClaimCode as exc:
                _console.print(str(exc))
                continue
            finally:
                del code
            _console.print("Code did not match. Try the same display again.")
    except asyncio.CancelledError as exc:
        raise OpenDisplayError("Claim cancelled") from exc
    except TimeoutError as exc:
        raise OpenDisplayError("Claim timed out") from exc
    finally:
        await flow.abort()
