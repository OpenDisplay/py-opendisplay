"""Claim-code entry through the host's own pipes and console, in a child process with nothing mocked on stdin."""

import os
import subprocess
import sys
from pathlib import Path

import pytest
from test_cli_sec2 import _blocked_prompt, _claim_peer, _run

CLAIMS = pytest.mark.parametrize("argv", [("claim",), ("setup", "--claim")])


def _claim(directory, *argv):
    _claim_peer(pytest.MonkeyPatch())
    _run(Path(directory), *argv)
    print(input())


def _claim_from_pipe(directory, argv, data):
    return subprocess.run(
        [sys.executable, "-c", "import sys; from test_claim_input import _claim; _claim(*sys.argv[1:])", directory]
        + list(argv),
        cwd=Path(__file__).parent,
        input=data,
        capture_output=True,
        timeout=30,
        check=False,
    )


@CLAIMS
def test_pipe_gives_up_exactly_one_line(tmp_path, argv):
    lines = os.linesep.join(["004 729", "next answer", ""]).encode()
    result = _claim_from_pipe(str(tmp_path), argv, lines)
    assert result.returncode == 0, result.stderr
    assert result.stdout.split() == [b"next", b"answer"]
    assert result.stderr.count(b"Attempts left:") == 1


@CLAIMS
def test_closed_pipe_cancels(tmp_path, argv):
    result = _claim_from_pipe(str(tmp_path), argv, b"")
    assert result.returncode == 1 and b"Claim cancelled" in result.stderr, result.stderr
    assert b"Traceback" not in result.stderr


def _blocked_console(directory, *argv):
    # Only stderr leaves the console: stdin has to stay the one Windows opened for this process.
    sys.stderr = open(Path(directory) / "stderr.txt", "w", encoding="utf-8", buffering=1)
    assert sys.stdin.isatty()
    _blocked_prompt(directory, *argv)


@pytest.mark.skipif(sys.platform != "win32", reason="POSIX terminals: test_cli_sec2.py::test_exit_without_enter")
def test_exit_without_enter_on_a_windows_console(tmp_path):
    """The abandoned ReadConsole call must not keep the process alive after the deadline."""
    result = subprocess.run(
        [
            sys.executable,
            "-c",
            "import sys; from test_claim_input import _blocked_console; _blocked_console(*sys.argv[1:])",
            str(tmp_path),
            "expiry",
            "claim",
        ],
        cwd=Path(__file__).parent,
        # With no stream redirected, the child's stdin is its own new (hidden) console.
        creationflags=subprocess.CREATE_NEW_CONSOLE,
        startupinfo=subprocess.STARTUPINFO(dwFlags=subprocess.STARTF_USESHOWWINDOW),
        timeout=30,
        check=False,
    )
    output = (tmp_path / "stderr.txt").read_text(encoding="utf-8")
    assert result.returncode == 1 and "daemon True" in output, output
    assert "deadline expired" in output and "Traceback" not in output, output
