"""A failed claim cleans up and reports its own error, however slow the disconnect is."""

from __future__ import annotations

import asyncio
import signal
import threading
import time

import pytest
from claim_cli import claim_answers, claim_peer, run_cli

from opendisplay import cli_common
from opendisplay.sec2 import wire
from opendisplay.sec2.keystore import JsonFileKeyStore

answers = pytest.fixture(claim_answers)
peer = pytest.fixture(claim_peer)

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


@pytest.fixture(params=[("claim",), ("setup", "--claim")], ids=["claim", "setup"])
def argv(request):
    return request.param


@pytest.fixture
def fail_claim(monkeypatch, peer, answers, tmp_path, capsys, argv):
    """Replace one response and capture stderr as soon as its disconnect starts."""
    read, disconnect = peer.read_response, peer.disconnect

    def run(step, cleanup, *, near_deadline=False):
        request, reply, expected = FAILURES[step]
        output = []

        async def fail(timeout):
            frame = await read(timeout)
            if peer.written[-1][:3] == request:
                # Setup also disconnects before selecting the display.
                monkeypatch.setattr(peer, "disconnect", close)
                if near_deadline:
                    peer.advance(179.9)
                return reply
            return frame

        async def close():
            output.append(capsys.readouterr().err)
            await cleanup(disconnect)
            await disconnect()

        monkeypatch.setattr(peer, "read_response", fail)
        if step != "start":
            answers.append("004729")
        with pytest.raises(SystemExit):
            run_cli(tmp_path, *argv)
        assert not peer.claimed or step == "finish"
        assert len(output) == 1 and expected in " ".join(output[0].split())
        error = " ".join((output[0] + capsys.readouterr().err).split())
        assert error.count(expected) == 1 and "Claim ended" not in error and "Claim cancelled" not in error
        return bool(_pending(tmp_path, peer))

    return run


def _pending(tmp_path, peer):
    return JsonFileKeyStore(tmp_path / "keys.json").pending_claims(peer.uid)


@pytest.mark.parametrize("event", ["none", "disconnect", "interrupt"])
@pytest.mark.parametrize("step", FAILURES)
def test_slow_cleanup_keeps_the_error(fail_claim, step, event):
    async def cleanup(disconnect):
        if event == "disconnect":
            await disconnect()
        elif event == "interrupt":
            signal.raise_signal(signal.SIGINT)
        await asyncio.sleep(SLOW)

    assert fail_claim(step, cleanup) == (step == "finish")


@pytest.mark.parametrize("clock", ["normal", "deadline", "suspend"])
@pytest.mark.parametrize("step", FAILURES)
def test_stalled_disconnect(fail_claim, monkeypatch, peer, step, clock):
    """Shutdown stays bounded regardless of the time left on the device."""

    async def stall(_):
        if clock == "suspend":
            peer.advance(180)
        await asyncio.sleep(3)

    monkeypatch.setattr(cli_common, "DROPPED_CLIENT_CLOSE_TIMEOUT", 0.1)
    start = time.monotonic()
    pending = fail_claim(step, stall, near_deadline=clock == "deadline")
    assert time.monotonic() - start < 1.5
    assert step != "finish" or pending


@pytest.mark.parametrize("stalled", ["disconnect", "discard"])
@pytest.mark.parametrize("event", ["timeout", "deadline", "interrupt"])
def test_bounded_cleanup_after_staging(fail_claim, monkeypatch, stalled, event):
    entered, release = threading.Event(), threading.Event()

    def discard(*args, **kwargs):
        entered.set()
        release.wait(5)

    async def cleanup(_):
        if event == "interrupt":
            asyncio.get_running_loop().call_later(SLOW, signal.raise_signal, signal.SIGINT)
        if stalled == "disconnect":
            await asyncio.sleep(5)

    if event != "interrupt":
        monkeypatch.setattr(cli_common, "DROPPED_CLIENT_CLOSE_TIMEOUT", 0.1)
    if stalled == "discard":
        monkeypatch.setattr(JsonFileKeyStore, "discard_claim", discard)
    start = time.monotonic()
    try:
        pending = fail_claim("install", cleanup, near_deadline=event == "deadline")
    finally:
        release.set()
    assert time.monotonic() - start < 1.5
    assert entered.is_set() == pending == (stalled == "discard")


@pytest.mark.parametrize("first", ["link loss", "interrupt"])
def test_interrupt_during_cleanup_after_finish(monkeypatch, peer, answers, tmp_path, capsys, argv, first):
    """Ctrl+C while the CLI waits for a cancelled operation cannot hide the doubtful ownership."""
    read, disconnect = peer.read_response, peer.disconnect

    def interrupt():
        asyncio.get_running_loop().call_soon(signal.raise_signal, signal.SIGINT)

    async def lose(timeout):
        if peer.written[-1][:3] != b"\0V\2":
            return await read(timeout)
        monkeypatch.setattr(peer, "disconnect", close)
        if first == "interrupt":
            interrupt()
        else:
            await disconnect()
        return await asyncio.Event().wait()

    async def close():
        interrupt()
        await asyncio.sleep(SLOW)
        await disconnect()

    monkeypatch.setattr(peer, "read_response", lose)
    answers.append("004729")
    with pytest.raises(SystemExit):
        run_cli(tmp_path, *argv)
    error = capsys.readouterr().err
    assert UNCONFIRMED in error and "Claim cancelled" not in error
    assert _pending(tmp_path, peer)
