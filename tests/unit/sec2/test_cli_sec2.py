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
from opendisplay.sec2 import claim
from opendisplay.sec2.keystore import JsonFileKeyStore, owner_slot

NAME = "OD4064C9"


def _patch(monkeypatch: pytest.MonkeyPatch, device: RefDevice) -> list[dict[str, Any]]:
    calls: list[dict[str, Any]] = []

    def connect(**kwargs: Any) -> opendisplay.Device:
        calls.append(kwargs)
        return opendisplay.connect(
            transport=device,
            claim_selected_at=kwargs.get("claim_selected_at"),
            key_store=kwargs.get("key_store"),
            encryption_key=kwargs.get("encryption_key"),
        )

    monkeypatch.setattr(cli_setup, "_input", lambda _: "yes")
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

    class Answers(list):
        pass

    answers = Answers()
    answers.master = master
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
    monkeypatch.setattr(cli_sec2, "claim_time", lambda: device.now)
    monkeypatch.setattr(opendisplay.device.api, "claim_time", lambda: device.now)
    import opendisplay.setup.runner as runner

    monkeypatch.setattr(runner, "claim_time", lambda: device.now)
    return device


@pytest.mark.parametrize("argv", [("claim",), ("setup", "--claim")])
def test_hidden_claim_with_two_corrections(terminal, peer, tmp_path, capsys, argv):
    terminal.extend([b"12\n", b"000000\n", b"000001\n", b"004 729\n"])
    _run(tmp_path, *argv)
    assert peer.claimed and peer.attempts == 3
    assert peer.events.count("start") == peer.events.count("draw") == 1
    assert peer.handshake_starts >= 1
    assert JsonFileKeyStore(tmp_path / "keys.json").confirmed(owner_slot(peer.uid)) == peer.k_dev
    out = capsys.readouterr().err
    assert out.count("Attempts left: 3") == 2
    assert "Attempts left: 2" in out and "Attempts left: 1" in out
    assert "004 729" not in out and "hold the display" not in out


def test_enter_required_while_ble_loop_stays_live(terminal, peer, tmp_path, capsys):
    before_enter = []

    def type_code(master):
        os.write(master, b"004729")

        def enter():
            before_enter.append(peer.attempts)
            os.write(master, b"\n")

        asyncio.get_running_loop().call_later(0.05, enter)

    terminal.extend([type_code])
    _run(tmp_path, "claim")
    assert before_enter == [0] and peer.attempts == 1
    assert peer.handshake_starts == 1
    assert "Display claimed" in capsys.readouterr().err


def test_backspace_corrects_hidden_input_before_submit(terminal, peer, tmp_path, capsys):
    terminal.extend([b"004728\x7f9\n"])
    _run(tmp_path, "claim")
    assert peer.claimed and peer.attempts == 1
    assert "00472" not in capsys.readouterr().err


def test_echo_failure_never_draws(monkeypatch, terminal, peer, tmp_path, capsys):
    import termios
    import tty

    monkeypatch.setattr(tty, "setcbreak", Mock(side_effect=termios.error()))
    with pytest.raises(SystemExit):
        _run(tmp_path, "claim")
    assert peer.events == []
    assert "Cannot disable terminal echo" in capsys.readouterr().err


def test_claim_again_verifies_existing_owner(terminal, peer, tmp_path, capsys):
    terminal.extend([b"004729\n"])
    _run(tmp_path, "claim")
    capsys.readouterr()
    _run(tmp_path, "claim")
    assert peer.events.count("start") == 1 and peer.handshake_starts == 2
    assert "already claimed" in capsys.readouterr().err


def test_three_mismatches(terminal, peer, tmp_path, capsys):
    terminal.extend([b"000000\n", b"000001\n", b"000002\n"])
    with pytest.raises(SystemExit):
        _run(tmp_path, "claim")
    assert peer.attempts == 3 and not peer.claimed
    assert "No attempts left" in capsys.readouterr().err


@pytest.mark.parametrize("argv", [("claim",), ("setup", "--claim")])
def test_selection_required_and_escape_cancels(terminal, peer, tmp_path, argv):
    terminal.append(b"\x1b")
    with pytest.raises(SystemExit):
        _run(tmp_path, *argv)
    assert peer.events == ["start", "draw"]
    terminal.extend([b"004729\x1b"])
    with pytest.raises(SystemExit):
        _run(tmp_path, *argv)
    assert peer.events[-1] == "draw" and peer.attempts == 0


def test_restart_verifies_pending_owner_without_start(terminal, peer, tmp_path, capsys):
    peer.fail_auth = True
    terminal.extend([b"004729\n"])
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
    assert not device.claimed


@pytest.mark.parametrize("route", [False, None])
def test_direct_ble_required(peer, tmp_path, route):
    peer.direct_ble = route
    with pytest.raises(SystemExit):
        _run(tmp_path, "claim")
    assert peer.events == []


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
    assert device.events == []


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
            os.write(terminal.master, b"\x1b")
            assert release.wait(3)
        return original(*args, **kwargs)

    def tracked(store, record):
        try:
            promote(store, record)
        finally:
            finished.set()

    monkeypatch.setattr(module, operation, stalled)
    monkeypatch.setattr(JsonFileKeyStore, "promote_claim", tracked)
    terminal.append(b"004729\n")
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


def _exit_stalled(directory, operation, *argv):
    patch = pytest.MonkeyPatch()
    device = _claim_peer(patch)
    keys = iter("004729\n")
    entered = threading.Event()
    ready = False

    def read(flush):
        nonlocal ready
        if flush:
            ready = True
            return ""
        if entered.is_set():
            raise cli_claim.OpenDisplayError("Claim cancelled")
        return next(keys, "") if ready else ""

    patch.setattr(cli_claim, "_terminal", lambda: nullcontext(read))
    if operation == "discard":
        receive = device.read_response

        async def invalid(timeout):
            frame = await receive(timeout)
            if device.written[-1][:3] == b"\0V\1":
                device.advance(179.75)
                return b""
            return frame

        def stall_discard(*args, **kwargs):
            print("discard started", file=sys.stderr, flush=True)
            threading.Event().wait()

        patch.setattr(device, "read_response", invalid)
        patch.setattr(JsonFileKeyStore, "discard_claim", stall_discard)
        _run(Path(directory), *argv)
        return

    module = tempfile if operation == "mkstemp" else os
    original = getattr(module, operation)

    worker = None
    if operation == "unlink":
        replace = os.replace

        def fail_save(*args, **kwargs):
            nonlocal worker
            if device.handshake_starts:
                worker = threading.current_thread()
                raise OSError("promotion save failed")
            return replace(*args, **kwargs)

        patch.setattr(os, "replace", fail_save)

    def pause(*args, **kwargs):
        if operation == "unlink":
            stall = threading.current_thread() is worker
        else:
            stall = device.handshake_starts and (operation != "fsync" or stat.S_ISREG(os.fstat(args[0]).st_mode))
        if stall:
            device.advance(10)
            entered.set()
            threading.Event().wait()
        return original(*args, **kwargs)

    patch.setattr(module, operation, pause)
    _run(Path(directory), *argv)


@pytest.mark.parametrize("argv", [("claim",), ("setup", "--claim")])
@pytest.mark.parametrize("operation", ["mkstemp", "fsync", "replace", "unlink", "discard"])
def test_process_exit_removes_stalled_snapshot(tmp_path, argv, operation):
    result = subprocess.run(
        [
            sys.executable,
            "-c",
            "import sys\nfrom test_cli_sec2 import _exit_stalled\n"
            "_exit_stalled(sys.argv[1], sys.argv[2], *sys.argv[3:])",
            str(tmp_path),
            operation,
            *argv,
        ],
        cwd=Path(__file__).parent,
        capture_output=True,
        timeout=10,
        check=False,
    )
    expected = b"discard started" if operation == "discard" else b"Ownership unconfirmed"
    assert result.returncode == 1 and expected in result.stderr, result.stderr
    store = JsonFileKeyStore(tmp_path / "keys.json")
    assert list(tmp_path.iterdir()) == [store.path]
    uid = ClaimPeer().uid
    assert len(store.pending_claims(uid)) == 1
    assert store.confirmed(owner_slot(uid)) is None


def test_setup_requires_fresh_selection_after_resume(monkeypatch, terminal, peer, tmp_path):
    choices = iter(["yes", "no"])
    prompts = []

    def select(prompt):
        prompts.append(prompt)
        return next(choices)

    monkeypatch.setattr(cli_setup, "_input", select)
    args = ("setup", "--claim", "--state-file", str(tmp_path / "setup.json"))
    terminal.append(b"\x1b")
    with pytest.raises(SystemExit):
        _run(tmp_path, *args)
    _run(tmp_path, *args)
    assert len(prompts) == 2 and all(peer.uid.hex() in prompt for prompt in prompts)
    assert peer.events.count("draw") == 1


@pytest.mark.parametrize("argv", [("claim",), ("setup", "--claim")])
def test_overflow_cannot_submit_truncated_input(terminal, peer, tmp_path, argv, capsys):
    terminal.extend([b"004 729xx\x7f\n", b"004729\n"])
    _run(tmp_path, *argv)
    assert peer.attempts == 1 and peer.claimed
    assert "Enter six digits" in capsys.readouterr().err


@pytest.mark.parametrize("argv", [("claim",), ("setup", "--claim")])
def test_escape_during_preparing(monkeypatch, terminal, peer, tmp_path, argv, capsys):
    original = peer.read_response

    async def delay(timeout):
        if peer.written[-1][:3] == b"\0Z\x10":
            peer.advance(1)
            await asyncio.sleep(1)
        return await original(timeout)

    monkeypatch.setattr(peer, "read_response", delay)
    show = cli_claim._console.print

    def escape(text, *args, **kwargs):
        show(text, *args, **kwargs)
        if "Waiting for the display" in text:
            os.write(terminal.master, b"\x1b")

    monkeypatch.setattr(cli_claim._console, "print", escape)
    with pytest.raises(SystemExit):
        _run(tmp_path, *argv)
    assert "Preparing" in capsys.readouterr().err and not peer.is_connected
    assert peer.attempts == 0


@pytest.mark.parametrize("action", ["--recover", "--try-next"])
def test_cli_explicit_recovery(peer, tmp_path, action):
    from opendisplay.sec2.keystore import PendingClaim

    store = JsonFileKeyStore(tmp_path / "keys.json")
    peer.k_dev = b"x" * 16
    store.stage_claim(PendingClaim(peer.uid, b"a" * 28, peer.k_dev))
    if action == "--recover":
        store.advance_recovery(store.recovery_step(peer.uid))
        with pytest.raises(SystemExit):
            _run(tmp_path, "claim")
        assert peer.handshake_starts == 0
    else:
        store.stage_claim(PendingClaim(peer.uid, b"b" * 28, b"y" * 16))
        original = peer.read_response

        async def ambiguous(timeout):
            data = await original(timeout)
            return b"\xffV\0\7" if data == b"\xffV\2\7" else data

        peer.read_response = ambiguous
        with pytest.raises(SystemExit):
            _run(tmp_path, "claim")
        peer.read_response = original
    _run(tmp_path, "claim", action, peer.uid.hex())
    assert peer.handshake_starts == (2 if action == "--try-next" else 1) and "start" not in peer.events
    assert store.confirmed(owner_slot(peer.uid)) == peer.k_dev


@pytest.mark.parametrize("argv", [("claim",), ("setup", "--claim")])
def test_countdown_during_ready_and_confirming(monkeypatch, terminal, peer, tmp_path, argv, capsys):
    original = peer.read_response

    async def delay(timeout):
        if peer.written[-1][:2] == b"\0Z":
            peer.advance(1)
            await asyncio.sleep(0.12)
        return await original(timeout)

    monkeypatch.setattr(peer, "read_response", delay)
    terminal.append(b"004729\n")
    _run(tmp_path, *argv)
    out = capsys.readouterr().err
    assert "179s left   Preparing" in out and "178s left   Confirming" in out
    assert peer.claimed


async def test_overflow_survives_backspace():
    from types import SimpleNamespace

    keys = iter("004 729xx\x7f\n")
    flow = SimpleNamespace(remaining=60, attempts=0, check_active=lambda: None)
    assert not await cli_claim._input(lambda flush: "" if flush else next(keys), flow)


@pytest.mark.parametrize("argv", [("claim",), ("setup", "--claim")])
@pytest.mark.parametrize("phase", ["preparing", "input", "finish"])
def test_escape_with_stalled_disconnect(terminal, peer, tmp_path, monkeypatch, capsys, argv, phase):
    import time

    read = peer.read_response
    disconnect = peer.disconnect
    deadline = None
    stalls = []
    reported = []
    release = asyncio.Event()
    handle = cli_sec2._handle_ble_error

    def report(exc):
        import termios

        assert termios.tcgetattr(sys.stdin.fileno())[3] & termios.ECHO
        reported.append(time.monotonic())
        asyncio.get_running_loop().call_later(0.02, release.set)
        handle(exc)

    monkeypatch.setattr(cli_sec2, "_handle_ble_error", report)
    monkeypatch.setattr(cli_setup, "_handle_ble_error", report)

    async def hang():
        if deadline is None:
            await disconnect()
            return
        stalls.append(True)
        await release.wait()
        await disconnect()

    async def delayed(timeout):
        nonlocal deadline
        header = peer.written[-1][:3]
        if (phase == "preparing" and header == b"\0Z\x10") or (phase == "finish" and header == b"\0V\2"):
            deadline = time.monotonic() + 0.25
            os.write(terminal.master, b"\x1b")
            await asyncio.sleep(2)
        return await read(timeout)

    def cancel(master):
        nonlocal deadline
        deadline = time.monotonic() + 0.25
        os.write(master, b"\x1b")

    monkeypatch.setattr(peer, "read_response", delayed)
    monkeypatch.setattr(peer, "disconnect", hang)
    monkeypatch.setattr(
        claim, "claim_time", lambda: peer.now if deadline is None else peer.now + 180 + time.monotonic() - deadline
    )
    if phase == "finish":
        terminal.append(b"004729\n")
    elif phase == "input":
        terminal.append(cancel)
    with pytest.raises(SystemExit):
        _run(tmp_path, *argv)
    assert stalls == [True] and reported[0] < deadline + 0.5 and not peer.is_connected
    assert ("Ownership unconfirmed" in capsys.readouterr().err) == (phase == "finish")
    store = JsonFileKeyStore(tmp_path / "keys.json")
    assert bool(store.pending_claims(peer.uid)) == (phase == "finish")


@pytest.mark.parametrize("state", ["new", "untried", "unqualified"])
def test_explicit_next_requires_live_paused_cursor(peer, tmp_path, state):
    from opendisplay.sec2.keystore import PendingClaim

    store = JsonFileKeyStore(tmp_path / "keys.json")
    peer.k_dev = b"x" * 16
    store.stage_claim(PendingClaim(peer.uid, b"a" * 28, peer.k_dev))
    if state != "new":
        step = store.recovery_step(peer.uid)
        if state == "unqualified":
            store.pause_recovery(step)
            peer.limits = None
    before = store.path.read_bytes()
    with pytest.raises(SystemExit):
        _run(tmp_path, "claim", "--try-next", peer.uid.hex())
    assert store.path.read_bytes() == before and peer.handshake_starts == 0


@pytest.mark.parametrize("uid", ["short", "0000000000000000", "current"])
def test_invalid_recovery_never_draws(peer, tmp_path, uid):
    with pytest.raises(SystemExit):
        _run(tmp_path, "claim", "--recover", peer.uid.hex() if uid == "current" else uid)
    assert not peer.handshake_starts and "start" not in peer.events


async def test_deadline_during_finish_cancellation():
    from types import SimpleNamespace

    stopped = asyncio.Event()
    flow = SimpleNamespace(remaining=0, phase=claim.Phase.INSTALLING)

    async def finish():
        try:
            await asyncio.Event().wait()
        finally:
            try:
                await asyncio.Event().wait()
            finally:
                stopped.set()

    def escape(flush):
        raise cli_claim.OpenDisplayError("Claim cancelled")

    with pytest.raises(claim.OwnershipUnconfirmed):
        await cli_claim._wait(finish(), escape, flow, "Confirming")
    await asyncio.wait_for(stopped.wait(), 1)


def test_cli_timeout_before_selection(peer, tmp_path, monkeypatch, capsys):
    async def timeout():
        raise TimeoutError

    monkeypatch.setattr(peer, "connect", timeout)
    with pytest.raises(SystemExit):
        _run(tmp_path, "claim")
    assert "Claim timed out" in capsys.readouterr().err and not peer.written
