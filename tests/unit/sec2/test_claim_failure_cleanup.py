"""A failed claim cleans up and reports its own error, however slow the disconnect is."""

from __future__ import annotations

import asyncio
import signal
import threading
import time

import pytest
from test_cli_sec2 import answers, peer  # noqa: F401 - fixtures

from opendisplay import cli, cli_common
from opendisplay.sec2 import claim, wire
from opendisplay.sec2.keystore import JsonFileKeyStore

pytestmark = pytest.mark.parametrize("argv", [("claim",), ("setup", "--claim")], ids=["claim", "setup"])

SLOW = 0.15  # Three polls of the CLI countdown.
REFUSED = "Claim refused (RATE_LIMITED, wait 60s)"
UNCONFIRMED = "Ownership unconfirmed"
RATE_LIMITED = wire.value(0x5A, 0x91, bytes([8, 60, 0]))
#: The request whose reply is replaced, the replacement, and the error the user must see.
FAILURES = {
    "start": (b"\0Z\x10", RATE_LIMITED, REFUSED),
    "submit": (b"\0Z\x11", b"\0Z", "Unexpected handshake reply"),
    "install": (b"\0V\1", b"\0V", "Unexpected handshake reply"),
    "finish": (b"\0V\2", b"\0V", UNCONFIRMED),
}


def _fail(monkeypatch, peer, answers, tmp_path, capsys, argv, step, cleanup):  # noqa: F811
    """Fail at ``step``, run ``cleanup`` as its disconnect, and return the output."""
    request, reply, _ = FAILURES[step]
    read, disconnect = peer.read_response, peer.disconnect
    failed = False

    async def fail(timeout):
        nonlocal failed
        frame = await read(timeout)
        if peer.written[-1][:3] == request:
            failed = True
            return reply
        return frame

    async def close():
        nonlocal failed
        if failed:
            failed = False
            await cleanup(disconnect)
        await disconnect()

    monkeypatch.setattr(peer, "read_response", fail)
    monkeypatch.setattr(peer, "disconnect", close)
    if step != "start":
        answers.append("004729")
    error = _run(tmp_path, capsys, argv)
    assert not peer.claimed or step == "finish"
    return error


def _run(tmp_path, capsys, argv):
    """Run a claim that must fail, and return its output on one line."""
    path = tmp_path / "keys.json"
    args = cli._build_parser().parse_args([argv[0], "--device", "OD4064C9", "--key-store", str(path), *argv[1:]])
    with pytest.raises(SystemExit):
        args.func(args)
    return " ".join(capsys.readouterr().err.split())


def _pending(tmp_path, peer):  # noqa: F811
    return JsonFileKeyStore(tmp_path / "keys.json").pending_claims(peer.uid)


@pytest.mark.parametrize("event", ["none", "disconnect", "interrupt"])
@pytest.mark.parametrize("step", FAILURES)
def test_slow_cleanup_keeps_the_error(monkeypatch, peer, answers, tmp_path, capsys, argv, step, event):  # noqa: F811
    async def cleanup(disconnect):
        if event == "disconnect":
            await disconnect()
        elif event == "interrupt":
            signal.raise_signal(signal.SIGINT)
        await asyncio.sleep(SLOW)

    error = _fail(monkeypatch, peer, answers, tmp_path, capsys, argv, step, cleanup)
    assert FAILURES[step][2] in error and "Claim ended" not in error
    # Only a key that the display may have installed stays in the store.
    assert bool(_pending(tmp_path, peer)) == (step == "finish")


@pytest.fixture
def expiring(monkeypatch, peer):  # noqa: F811
    """Start the last moments of the claim: the clock reaches the deadline after ``SLOW``."""
    deadline = None

    def start():
        nonlocal deadline
        deadline = time.monotonic() + SLOW

    def now():
        return peer.now if deadline is None else peer.now + 180 + time.monotonic() - deadline

    monkeypatch.setattr(claim, "claim_time", now)
    # The stalled disconnect would otherwise hold up the exit after the error is known.
    monkeypatch.setattr(cli_common, "DROPPED_CLIENT_CLOSE_TIMEOUT", 0)
    return start


@pytest.mark.parametrize("step", FAILURES)
def test_deadline_during_stalled_disconnect(
    monkeypatch,
    peer,  # noqa: F811
    answers,  # noqa: F811
    tmp_path,
    capsys,
    argv,
    step,
    expiring,
):
    abort = claim.ClaimFlow.abort

    async def last_moments(flow):
        if flow.phase not in (claim.Phase.ENDED, claim.Phase.UNCONFIRMED):
            expiring()
        await abort(flow)

    async def stall(_):
        await asyncio.Event().wait()

    monkeypatch.setattr(claim.ClaimFlow, "abort", last_moments)
    error = _fail(monkeypatch, peer, answers, tmp_path, capsys, argv, step, stall)
    assert FAILURES[step][2] in error and "Claim ended" not in error
    assert step != "finish" or _pending(tmp_path, peer)


def test_deadline_during_stalled_discard(monkeypatch, peer, answers, tmp_path, capsys, argv, expiring):  # noqa: F811
    entered, release = threading.Event(), threading.Event()

    def stall(*args, **kwargs):
        entered.set()
        release.wait(5)

    async def cleanup(_):
        expiring()

    monkeypatch.setattr(JsonFileKeyStore, "discard_claim", stall)
    try:
        error = _fail(monkeypatch, peer, answers, tmp_path, capsys, argv, "install", cleanup)
    finally:
        release.set()
    assert entered.is_set() and FAILURES["install"][2] in error


@pytest.mark.parametrize("step", FAILURES)
def test_clock_jump_during_stalled_disconnect(
    monkeypatch,
    peer,  # noqa: F811
    answers,  # noqa: F811
    tmp_path,
    capsys,
    argv,
    step,
):
    """After a system sleep the flow's own timers run late, so the CLI must end the cleanup."""

    async def suspend(_):
        await asyncio.sleep(0)  # Let the flow start its 180 second wait for this disconnect.
        peer.advance(180)
        await asyncio.Event().wait()

    monkeypatch.setattr(cli_common, "DROPPED_CLIENT_CLOSE_TIMEOUT", 0)
    started = time.monotonic()
    error = _fail(monkeypatch, peer, answers, tmp_path, capsys, argv, step, suspend)
    assert time.monotonic() - started < 10
    assert FAILURES[step][2] in error


@pytest.mark.parametrize("first", ["link loss", "interrupt"])
def test_interrupt_during_cleanup_after_finish(monkeypatch, peer, answers, tmp_path, capsys, argv, first):  # noqa: F811
    """Ctrl+C while the CLI waits for a cancelled operation cannot hide the doubtful ownership."""
    read, disconnect = peer.read_response, peer.disconnect
    sent = False

    def interrupt():
        asyncio.get_running_loop().call_soon(signal.raise_signal, signal.SIGINT)

    async def lose(timeout):
        nonlocal sent
        if peer.written[-1][:3] != b"\0V\2":
            return await read(timeout)
        sent = True
        if first == "interrupt":
            interrupt()
        else:
            await disconnect()
        return await asyncio.Event().wait()

    async def close():
        nonlocal sent
        if sent:
            sent = False
            interrupt()
            await asyncio.sleep(SLOW)
        await disconnect()

    monkeypatch.setattr(peer, "read_response", lose)
    monkeypatch.setattr(peer, "disconnect", close)
    answers.append("004729")
    error = _run(tmp_path, capsys, argv)
    assert UNCONFIRMED in error and "Claim cancelled" not in error
    assert _pending(tmp_path, peer)


@pytest.mark.parametrize("stalled", ["disconnect", "discard"])
def test_interrupt_ends_a_stalled_cleanup(monkeypatch, peer, answers, tmp_path, capsys, argv, stalled):  # noqa: F811
    release = threading.Event()
    interrupted = None

    async def cleanup(_):
        nonlocal interrupted
        peer.advance(175)  # Five seconds left, far more than the exit may take.
        interrupted = time.monotonic()
        asyncio.get_running_loop().call_later(SLOW, signal.raise_signal, signal.SIGINT)
        if stalled == "disconnect":
            await asyncio.Event().wait()

    if stalled == "discard":
        monkeypatch.setattr(JsonFileKeyStore, "discard_claim", lambda *args, **kwargs: release.wait(10))
    try:
        error = _fail(monkeypatch, peer, answers, tmp_path, capsys, argv, "install", cleanup)
    finally:
        release.set()
    assert time.monotonic() - interrupted < 3
    assert FAILURES["install"][2] in error and "Claim cancelled" not in error
    assert bool(_pending(tmp_path, peer)) == (stalled == "discard")


@pytest.mark.parametrize("step", ["start", "install", "finish"])
def test_failure_reported_before_stalled_cleanup(monkeypatch, peer, answers, tmp_path, capsys, argv, step):  # noqa: F811
    """There is almost a full claim window left. The error must precede the shutdown wait."""
    release = threading.Event()
    stalled = threading.Event()
    original = cli_common.drain_disconnects
    output = []

    async def drain(timeout):
        output.append(capsys.readouterr().err)
        await original(timeout)

    async def cleanup(_):
        if step != "install":
            stalled.set()
            await asyncio.sleep(2)

    def discard(*args, **kwargs):
        stalled.set()
        release.wait(2)

    monkeypatch.setattr(cli_common, "drain_disconnects", drain)
    monkeypatch.setattr(cli_common, "DROPPED_CLIENT_CLOSE_TIMEOUT", 0.1)
    monkeypatch.setattr(JsonFileKeyStore, "discard_claim", discard)
    start = time.monotonic()
    try:
        error = _fail(monkeypatch, peer, answers, tmp_path, capsys, argv, step, cleanup)
    finally:
        release.set()
    assert stalled.is_set()
    assert time.monotonic() - start < 1.5
    assert " ".join(("".join(output) + error).split()).count(FAILURES[step][2]) == 1
    assert FAILURES[step][2] in " ".join("".join(output).split())
    if step == "finish":
        assert _pending(tmp_path, peer)
