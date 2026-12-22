"""Claim-code entry through the host's own pipes and console, in a child process with nothing mocked on stdin."""

import os
import subprocess
import sys
from contextlib import ExitStack
from pathlib import Path

import pytest

CLAIM_CLI = Path(__file__).with_name("claim_cli.py")

CLAIMS = pytest.mark.parametrize("argv", [("claim",), ("setup", "--claim")])


def _claim_from_pipe(directory, argv, data):
    return subprocess.run(
        [sys.executable, CLAIM_CLI, "pipe", directory, *argv],
        input=data,
        capture_output=True,
        timeout=30,
        check=False,
    )


@CLAIMS
def test_pipe_gives_up_exactly_one_line(tmp_path, argv):
    lines = os.linesep.join(["004 729", "next answer", ""]).encode()
    result = _claim_from_pipe(tmp_path, argv, lines)
    assert result.returncode == 0, result.stderr
    assert result.stdout.split() == [b"next", b"answer"]
    assert result.stderr.count(b"Attempts left:") == 1


@CLAIMS
def test_closed_pipe_cancels(tmp_path, argv):
    result = _claim_from_pipe(tmp_path, argv, b"")
    assert result.returncode == 1 and b"Claim cancelled" in result.stderr, result.stderr
    assert b"Traceback" not in result.stderr


@CLAIMS
@pytest.mark.parametrize(
    ("event", "message"),
    [("expiry", b"deadline expired"), ("disconnect", b"connection changed"), ("interrupt", b"Claim cancelled")],
)
@pytest.mark.parametrize("terminal", [False, True] if hasattr(os, "openpty") else [False])
def test_exit_without_enter(tmp_path, argv, event, message, terminal):
    with ExitStack() as stack:
        stdin, stdout = subprocess.PIPE, None
        if terminal:
            # Exercise CPython's interactive input path with both streams on a tty.
            master, slave = os.openpty()
            stack.callback(os.close, master)
            stack.callback(os.close, slave)
            stdin = stdout = slave
        child = stack.enter_context(
            subprocess.Popen(
                [sys.executable, CLAIM_CLI, "blocked", tmp_path, event, *argv],
                stdin=stdin,
                stdout=stdout,
                stderr=subprocess.PIPE,
            )
        )
        try:
            child.wait(timeout=10)  # Keep stdin open until the command exits.
        finally:
            if child.poll() is None:
                child.kill()
        output = child.stderr.read()
        assert child.returncode == 1 and b"daemon True" in output, output
        assert message in output, output
        assert b"Traceback" not in output and b"Confirming" not in output


@pytest.mark.skipif(sys.platform != "win32", reason="POSIX terminals: test_exit_without_enter")
def test_exit_without_enter_on_a_windows_console(tmp_path):
    """The abandoned ReadConsole call must not keep the process alive after the deadline."""
    result = subprocess.run(
        [sys.executable, CLAIM_CLI, "console", tmp_path, "expiry", "claim"],
        # With no stream redirected, the child's stdin is its own new (hidden) console.
        creationflags=subprocess.CREATE_NEW_CONSOLE,
        startupinfo=subprocess.STARTUPINFO(dwFlags=subprocess.STARTF_USESHOWWINDOW),
        timeout=30,
        check=False,
    )
    output = (tmp_path / "stderr.txt").read_text(encoding="utf-8")
    assert result.returncode == 1 and "daemon True" in output, output
    assert "deadline expired" in output and "Traceback" not in output, output
