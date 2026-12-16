"""`opendisplay claim`, `unclaim` and `rotate-key`, against the SEC2 reference device."""

from __future__ import annotations

import asyncio
import os
import stat
import subprocess
import sys
import tempfile
import threading
from contextlib import nullcontext
from pathlib import Path
from typing import Any
from unittest.mock import Mock

import pytest
from refdevice import ClaimPeer, RefDevice

import opendisplay
from opendisplay import cli, cli_claim, cli_sec2, cli_setup
from opendisplay.protocol.config_parser import parse_config_response
from opendisplay.sec2 import claim, wire
from opendisplay.sec2.keystore import JsonFileKeyStore, owner_slot

NAME = "OD4064C9"


def _patch(monkeypatch: pytest.MonkeyPatch, device: RefDevice) -> list[dict[str, Any]]:
    calls: list[dict[str, Any]] = []

    def connect(**kwargs: Any) -> opendisplay.Device:
        calls.append(kwargs)
        return opendisplay.connect(
            transport=device, key_store=kwargs.get("key_store"), encryption_key=kwargs.get("encryption_key")
        )

    monkeypatch.setattr(cli_sec2, "connect", connect)
    monkeypatch.setattr(cli_setup, "connect", connect)
    return calls


def _run(tmp_path: Path, *argv: str) -> None:
    args = cli._build_parser().parse_args(
        [argv[0], "--device", NAME, "--key-store", str(tmp_path / "keys.json"), *argv[1:]]
    )
    args.func(args)


@pytest.fixture
def terminal(monkeypatch):
    """Exercise real private input and restore the terminal even on a failed exchange."""
    termios = pytest.importorskip("termios")
    master, slave = os.openpty()
    saved = termios.tcgetattr(slave)
    answers = []
    show = cli_claim._console.print

    def prompt(text, *args, **kwargs):
        show(text, *args, **kwargs)
        if "Press 1" in text or "Ready." in text:
            assert not termios.tcgetattr(slave)[3] & termios.ECHO
            answer = answers.pop(0)
            if callable(answer):
                answer(master)
            else:
                os.write(master, answer)

    monkeypatch.setattr(cli_claim._console, "print", prompt)
    with os.fdopen(master, "rb"), os.fdopen(slave) as tty:
        monkeypatch.setattr(sys, "stdin", tty)
        yield answers
        assert not answers
        assert termios.tcgetattr(slave) == saved


@pytest.fixture
def peer(monkeypatch):
    return _claim_peer(monkeypatch)


def _claim_peer(monkeypatch):
    config = parse_config_response(
        (Path(__file__).parents[2] / "fixtures/configs/bg22_alpha_drive_packets.bin").read_bytes()
    )
    device = ClaimPeer(config=config)
    _patch(monkeypatch, device)
    monkeypatch.setattr(claim, "claim_time", lambda: device.now)
    monkeypatch.setattr(cli_claim, "claim_time", lambda: device.now)
    return device


@pytest.mark.parametrize("argv", [("claim",), ("setup", "--claim")])
def test_hidden_claim_with_two_corrections(terminal, peer, tmp_path, capsys, argv):
    terminal.extend([b"1", b"12\n", b"000000\n", b"000001\n", b"004 729\n"])
    _run(tmp_path, *argv)
    assert peer.claimed and peer.attempts == 3
    assert peer.events.count("start") == peer.events.count("draw") == 1
    assert peer.handshake_starts >= 1
    assert JsonFileKeyStore(tmp_path / "keys.json").confirmed(owner_slot(peer.uid)) == peer.k_dev
    out = capsys.readouterr().err
    assert out.count("Press 1") == 1 and out.count("Attempts left: 3") == 2
    assert "Attempts left: 2" in out and "Attempts left: 1" in out
    assert "004 729" not in out and "hold the display" not in out


@pytest.mark.parametrize("receipt", ["valid", "lost"])
def test_enter_required_while_ble_loop_stays_live(terminal, peer, tmp_path, capsys, receipt):
    peer.receipt = receipt
    before_enter = []

    def type_code(master):
        os.write(master, b"004729")

        def enter():
            before_enter.append(peer.attempts)
            os.write(master, b"\n")

        asyncio.get_running_loop().call_later(0.05, enter)

    terminal.extend([b"1", type_code])
    _run(tmp_path, "claim")
    assert before_enter == [0] and peer.attempts == 1
    assert peer.handshake_starts == 1 and peer.events.count("readiness") == int(receipt == "lost")
    assert "Display claimed" in capsys.readouterr().err


def test_backspace_corrects_hidden_input_before_submit(terminal, peer, tmp_path, capsys):
    terminal.extend([b"1", b"004728\x7f9\n"])
    _run(tmp_path, "claim")
    assert peer.claimed and peer.attempts == 1
    assert "00472" not in capsys.readouterr().err


def test_echo_failure_never_draws(monkeypatch, terminal, peer, tmp_path, capsys):
    import termios
    import tty

    monkeypatch.setattr(tty, "setcbreak", Mock(side_effect=termios.error()))
    with pytest.raises(SystemExit):
        _run(tmp_path, "claim")
    assert peer.events == ["discover"]
    assert "Cannot disable terminal echo" in capsys.readouterr().err


def test_claim_again_verifies_existing_owner(terminal, peer, tmp_path, capsys):
    terminal.extend([b"1", b"004729\n"])
    _run(tmp_path, "claim")
    capsys.readouterr()
    _run(tmp_path, "claim")
    assert peer.events.count("discover") == 1 and peer.handshake_starts == 2
    assert "already claimed" in capsys.readouterr().err


async def test_progress_announces_each_phase_once(monkeypatch, capsys):
    flow = Mock(phase=claim.Phase.COMMITTING)
    phases = iter([claim.Phase.COMMITTING, claim.Phase.VERIFYING, claim.Phase.VERIFYING])

    async def tick(delay):
        flow.phase = next(phases, None)
        if flow.phase is None:
            raise asyncio.CancelledError

    monkeypatch.setattr(asyncio, "sleep", tick)
    with pytest.raises(asyncio.CancelledError):
        await cli_claim._progress(flow)
    out = capsys.readouterr().err
    assert out.count("Waiting for ownership") == out.count("Verifying ownership") == 1


@pytest.mark.parametrize(
    "status, message",
    [(None, "Claim status unknown"), (claim.Availability(claim.Eligibility.CHECKING, 0, 4, True), "Recovery required")],
)
async def test_missing_or_failed_status_closes_claim(status, message):
    flow = Mock(spec=claim.ClaimFlow, availability=status)
    with pytest.raises(opendisplay.OpenDisplayError, match=message):
        await cli_claim.claim_display(flow)
    flow.start.assert_not_awaited()
    flow.abort.assert_awaited_once()


def test_start_timeout_closes_terminal(monkeypatch, terminal, peer, tmp_path, capsys):
    async def timeout(self, *, selected_at):
        raise TimeoutError

    monkeypatch.setattr(claim.ClaimFlow, "start", timeout)
    terminal.append(b"1")
    with pytest.raises(SystemExit):
        _run(tmp_path, "claim")
    assert "Claim timed out" in capsys.readouterr().err
    assert peer.attempts == 0


def test_end_during_submit_preserves_cause(monkeypatch, terminal, peer, tmp_path, capsys):
    reply = peer.reply

    def end_on_share(kind, body):
        if kind == wire.ClaimKind.SHARE_B:
            reply(wire.ClaimKind.END, b"\x02\0\0")
        else:
            reply(kind, body)

    monkeypatch.setattr(peer, "reply", end_on_share)
    terminal.extend([b"1", b"004729\n"])
    with pytest.raises(SystemExit):
        _run(tmp_path, "claim")
    assert "Claim ended (cause 2" in capsys.readouterr().err
    assert "confirm_a" not in peer.events


def test_three_mismatches(terminal, peer, tmp_path, capsys):
    terminal.extend([b"1", b"000000\n", b"000001\n", b"000002\n"])
    with pytest.raises(SystemExit):
        _run(tmp_path, "claim")
    assert peer.attempts == 3 and not peer.claimed
    assert "No attempts left" in capsys.readouterr().err


@pytest.mark.parametrize("argv", [("claim",), ("setup", "--claim")])
def test_selection_required_and_escape_cancels(terminal, peer, tmp_path, argv):
    terminal.append(b"\x1b")
    with pytest.raises(SystemExit):
        _run(tmp_path, *argv)
    assert peer.events == ["discover"]
    terminal.extend([b"1", b"004729\x1b"])
    with pytest.raises(SystemExit):
        _run(tmp_path, *argv)
    assert peer.events[-1] == "cancel" and peer.attempts == 0


def test_reselect_after_refusal(terminal, peer, tmp_path):
    peer.refuse = 4

    def reselect(master):
        assert peer.events == ["discover", "start", "discover"]
        peer.refuse = 0
        os.write(master, b"1")

    terminal.extend([b"1", reselect, b"004729\n"])
    _run(tmp_path, "claim")
    assert peer.events.count("start") == 2 and peer.claimed


def test_restart_verifies_pending_owner_without_start(terminal, peer, tmp_path, capsys):
    peer.receipt, peer.readiness = "lost", 4
    terminal.extend([b"1", b"004729\n"])
    with pytest.raises(SystemExit):
        _run(tmp_path, "claim")
    out = capsys.readouterr().err
    assert "Ownership unconfirmed" in out and "Display claimed" not in out
    assert JsonFileKeyStore(tmp_path / "keys.json").pending_claims(peer.uid)
    result = subprocess.run(
        [
            sys.executable,
            "-c",
            """
import sys
from pathlib import Path
from pytest import MonkeyPatch
from test_cli_sec2 import ClaimPeer, _patch, _run
peer = ClaimPeer(k_dev=sys.stdin.buffer.read())
_patch(MonkeyPatch(), peer)
_run(Path(sys.argv[1]), "claim")
assert not peer.events and peer.handshake_starts == 1
""",
            str(tmp_path),
        ],
        cwd=Path(__file__).parent,
        input=peer.k_dev,
        timeout=10,
        capture_output=True,
        check=True,
    )
    assert b"Ownership verified" in result.stderr
    store = JsonFileKeyStore(tmp_path / "keys.json")
    assert not store.pending_claims(peer.uid) and store.confirmed(owner_slot(peer.uid)) == peer.k_dev


def test_old_firmware_never_uses_legacy_claim(monkeypatch, tmp_path, capsys):
    device = RefDevice()
    device.direct_ble = True
    _patch(monkeypatch, device)
    with pytest.raises(SystemExit):
        _run(tmp_path, "claim")
    assert all(frame[:2] != b"\0U" for frame in device.written)
    assert "compatible" in capsys.readouterr().err.lower()


@pytest.mark.parametrize("route", [False, None])
def test_direct_ble_required(peer, tmp_path, route):
    peer.direct_ble = route
    with pytest.raises(SystemExit):
        _run(tmp_path, "claim")
    assert peer.events == []


@pytest.mark.parametrize("reason, message", [(1, "Locked"), (2, "status unknown"), (6, "Unusable")])
def test_unavailable(peer, tmp_path, capsys, reason, message):
    peer.reason, peer.auth = reason, int(reason == 2)
    with pytest.raises(SystemExit):
        _run(tmp_path, "claim")
    assert peer.events == ["discover"] and not peer.claimed
    assert message in capsys.readouterr().err


def test_wait_refresh_needs_selection(monkeypatch, terminal, peer, tmp_path, capsys):
    peer.reason, peer.wait_s = 7, 2

    async def tick(delay):
        peer.advance(delay)
        if peer.now >= 2:
            peer.reason = peer.wait_s = 0

    monkeypatch.setattr(asyncio, "sleep", tick)
    terminal.append(b"\x1b")
    with pytest.raises(SystemExit):
        _run(tmp_path, "claim")
    assert peer.events == ["discover", "discover"]
    out = capsys.readouterr().err
    assert "2s left" in out and "1s left" in out and "Press 1" in out


@pytest.mark.parametrize("selected", [False, True])
def test_disconnect_closes_idle_prompt(terminal, peer, tmp_path, capsys, selected):
    def disconnect(master):
        peer.link_identity = object()

    if selected:
        terminal.append(b"1")
    terminal.append(disconnect)
    with pytest.raises(SystemExit):
        _run(tmp_path, "claim")
    assert peer.events.count("start") == int(selected) and not peer.attempts
    assert "connection lost" in capsys.readouterr().err


@pytest.mark.parametrize("argv", [("claim",), ("setup", "--claim")])
@pytest.mark.parametrize("enter", [False, True])
def test_end_closes_entry_before_a_share(terminal, peer, tmp_path, capsys, argv, enter):
    def idle(master):
        os.write(master, b"004729")
        loop = asyncio.get_running_loop()
        loop.call_soon(peer.reply, wire.ClaimKind.END, b"\x02\0\0")
        if enter:
            loop.call_soon(os.write, master, b"\n")
        loop.call_later(1, peer.advance, 120)  # bound a missing End handler

    terminal.extend([b"1", idle])
    with pytest.raises(SystemExit):
        _run(tmp_path, *argv)
    assert "Claim ended" in capsys.readouterr().err
    assert not peer.attempts and "share_a" not in peer.events


@pytest.mark.parametrize("after_poll", [False, True])
def test_expiry_closes_input_without_enter(monkeypatch, terminal, peer, tmp_path, capsys, after_poll):
    poll = claim.ClaimFlow.poll_entry

    async def expire_after_poll(flow):
        await poll(flow)
        peer.advance(118)

    if after_poll:
        monkeypatch.setattr(claim.ClaimFlow, "poll_entry", expire_after_poll)

    def idle(master):
        os.write(master, b"004729")
        if not after_poll:
            asyncio.get_running_loop().call_soon(peer.advance, 118)

    terminal.extend([b"1", idle])
    with pytest.raises(SystemExit):
        _run(tmp_path, "claim")
    assert peer.attempts == 0 and peer.events[-1] == "cancel"
    assert "expired" in capsys.readouterr().err


def test_rotate_key_replaces_the_stored_key(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    device = RefDevice(k_dev=b"\x01" * 16)
    store = JsonFileKeyStore(tmp_path / "keys.json")
    store.promote(NAME, device.k_dev, uid=device.uid)  # type: ignore[arg-type]
    _patch(monkeypatch, device)

    _run(tmp_path, "rotate-key")

    assert device.k_dev != b"\x01" * 16
    assert store.keys_to_try(NAME) == [device.k_dev]


def test_unclaim_asks_first_and_forgets_the_key(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    device = RefDevice(k_dev=b"\x02" * 16)
    store = JsonFileKeyStore(tmp_path / "keys.json")
    store.promote(NAME, device.k_dev, uid=device.uid)  # type: ignore[arg-type]
    _patch(monkeypatch, device)
    monkeypatch.setattr(cli_sec2, "_input", lambda prompt: "n")

    with pytest.raises(SystemExit):
        _run(tmp_path, "unclaim")
    assert device.claimed

    _run(tmp_path, "unclaim", "--yes")
    assert not device.claimed and store.keys_to_try(NAME) == []


def test_a_claimed_device_without_a_known_key_is_explained(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _patch(monkeypatch, RefDevice(k_dev=b"\x03" * 16))

    with pytest.raises(SystemExit):
        _run(tmp_path, "rotate-key")

    assert "factory-reset" in " ".join(capsys.readouterr().err.split())


def test_no_private_terminal_never_draws(monkeypatch, tmp_path):
    device = ClaimPeer()
    _patch(monkeypatch, device)
    monkeypatch.setattr(sys, "stdin", None)
    with pytest.raises(SystemExit):
        _run(tmp_path, "claim")
    assert device.events == ["discover"]


@pytest.mark.parametrize("argv", [("claim",), ("setup", "--claim")])
def test_exit_during_slow_commit(terminal, peer, tmp_path, capsys, argv, monkeypatch):
    write = peer.write_command

    async def slow(data, **kwargs):
        if data[:4] == b"\0Y\6\0":
            peer.advance(10)
            await asyncio.Event().wait()
        await write(data, **kwargs)

    monkeypatch.setattr(peer, "write_command", slow)
    terminal.extend([b"1", b"004729\n\x1b"])
    with pytest.raises(SystemExit):
        _run(tmp_path, *argv)
    out = capsys.readouterr().err
    assert "Ownership unconfirmed" in out and "Press Esc" in out
    assert "Claim cancelled" not in out and "Display claimed" not in out
    assert "cancel" not in peer.events and peer.events.count("start") == 1
    assert len(JsonFileKeyStore(tmp_path / "keys.json").pending_claims(peer.uid)) == 1


@pytest.mark.parametrize("argv", [("claim",), ("setup", "--claim")])
@pytest.mark.parametrize("operation", ["mkstemp", "fsync", "replace"])
def test_exit_during_paused_promotion(terminal, peer, tmp_path, capsys, argv, operation, monkeypatch):
    entered, release, finished = threading.Event(), threading.Event(), threading.Event()
    promote = JsonFileKeyStore.promote_claim
    module = tempfile if operation == "mkstemp" else os
    original = getattr(module, operation)

    def stalled(*args, **kwargs):
        if peer.handshake_starts and not entered.is_set():
            peer.advance(10)
            entered.set()
            assert release.wait(3)
        return original(*args, **kwargs)

    def tracked(store, record):
        try:
            promote(store, record)
        finally:
            finished.set()

    monkeypatch.setattr(module, operation, stalled)
    monkeypatch.setattr(JsonFileKeyStore, "promote_claim", tracked)
    terminal.extend([b"1", b"004729\n\x1b"])
    try:
        with pytest.raises(SystemExit):
            _run(tmp_path, *argv)
        assert entered.is_set() and not finished.is_set()
        assert list(tmp_path.iterdir()) == [tmp_path / "keys.json"]
        assert "Ownership unconfirmed" in capsys.readouterr().err
    finally:
        release.set()
    assert finished.wait(1)
    store = JsonFileKeyStore(tmp_path / "keys.json")
    assert not store.confirmed(owner_slot(peer.uid))
    assert store.pending_claims(peer.uid)[0].key == peer.k_dev
    assert list(tmp_path.iterdir()) == [store.path]
    assert "cancel" not in peer.events


@pytest.mark.parametrize("argv", [("claim",), ("setup", "--claim")])
def test_cli_waits_for_late_receipt(terminal, peer, tmp_path, capsys, argv, monkeypatch):
    stage, write, show = JsonFileKeyStore.stage_claim, peer.write_command, cli_claim._console.print
    release = asyncio.Event()
    phases = []

    def staged(store, record):
        stage(store, record)
        peer.advance(3)

    async def slow(data, **kwargs):
        if data[:4] == b"\0Y\6\0":
            peer.advance(5)
            await release.wait()
        await write(data, **kwargs)

    def progress(text, *args, **kwargs):
        show(text, *args, **kwargs)
        if "Still waiting" in text:
            phases.append(peer.now)
            peer.advance(5)
        if "Checking in the background" in text:
            phases.append(peer.now)
            peer.advance(1.1)
            release.set()

    monkeypatch.setattr(JsonFileKeyStore, "stage_claim", staged)
    monkeypatch.setattr(peer, "write_command", slow)
    monkeypatch.setattr(cli_claim._console, "print", progress)
    terminal.extend([b"1", b"004729\n"])
    _run(tmp_path, *argv)
    assert phases == [8, 13] and peer.now == 14.1
    assert peer.events.count("commit") == peer.events.count("start") == 1
    assert peer.handshake_starts >= 1 and "cancel" not in peer.events
    assert JsonFileKeyStore(tmp_path / "keys.json").confirmed(owner_slot(peer.uid)) == peer.k_dev
    assert "Ownership unconfirmed" in capsys.readouterr().err


def _exit_stalled(directory, operation, stall, *argv):
    patch = pytest.MonkeyPatch()
    device = _claim_peer(patch)
    keys = iter("1004729\n\x1b")
    patch.setattr(cli_claim, "_terminal", lambda: nullcontext(lambda flush: "" if flush else next(keys)))
    module = tempfile if operation == "mkstemp" else os
    original = getattr(module, operation)

    worker = None
    if operation == "unlink":
        replace = os.replace

        def fail_save(*args, **kwargs):
            nonlocal stall, worker
            if device.handshake_starts:
                stall -= 1
                if not stall:
                    worker = threading.current_thread()
                    raise OSError("promotion save failed")
            return replace(*args, **kwargs)

        patch.setattr(os, "replace", fail_save)

    def pause(*args, **kwargs):
        nonlocal stall
        if operation == "unlink":
            if threading.current_thread() is not worker:
                return original(*args, **kwargs)
        elif device.handshake_starts and (operation != "fsync" or stat.S_ISREG(os.fstat(args[0]).st_mode)):
            stall -= 1
        if not stall:
            device.advance(10)
            threading.Event().wait()
        return original(*args, **kwargs)

    patch.setattr(module, operation, pause)
    _run(Path(directory), *argv)


@pytest.mark.parametrize("argv", [("claim",), ("setup", "--claim")])
@pytest.mark.parametrize("stall", [1, 2])
@pytest.mark.parametrize("operation", ["mkstemp", "fsync", "replace", "unlink"])
def test_process_exit_removes_stalled_snapshot(tmp_path, argv, operation, stall):
    result = subprocess.run(
        [
            sys.executable,
            "-c",
            "import sys\nfrom test_cli_sec2 import _exit_stalled\n"
            "_exit_stalled(sys.argv[1], sys.argv[2], int(sys.argv[3]), *sys.argv[4:])",
            str(tmp_path),
            operation,
            str(stall),
            *argv,
        ],
        cwd=Path(__file__).parent,
        capture_output=True,
        timeout=10,
        check=False,
    )
    assert result.returncode == 1 and b"Ownership unconfirmed" in result.stderr
    store = JsonFileKeyStore(tmp_path / "keys.json")
    assert list(tmp_path.iterdir()) == [store.path]
    uid = ClaimPeer().uid
    (pending,) = store.pending_claims(uid)
    assert store.confirmed(owner_slot(uid)) == (pending.key if stall == 2 else None)
