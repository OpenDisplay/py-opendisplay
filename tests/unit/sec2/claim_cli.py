"""Run claim commands against the reference device in tests and their subprocesses."""

from __future__ import annotations

import asyncio
import sys
import threading
from pathlib import Path
from typing import Any

import pytest
from refdevice import ClaimPeer, RefDevice

import opendisplay
from opendisplay import cli, cli_claim, cli_sec2, cli_setup
from opendisplay.protocol.config_parser import parse_config_response
from opendisplay.sec2 import claim

NAME = "OD4064C9"


def patch_cli(monkeypatch: pytest.MonkeyPatch, device: RefDevice) -> list[dict[str, Any]]:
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


def run_cli(tmp_path: Path, *argv: str) -> None:
    args = cli._build_parser().parse_args(
        [argv[0], "--device", NAME, "--key-store", str(tmp_path / "keys.json"), *argv[1:]]
    )
    args.func(args)


def claim_peer(monkeypatch):
    config = parse_config_response(
        (Path(__file__).parents[2] / "fixtures/configs/bg22_alpha_drive_packets.bin").read_bytes()
    )
    device = ClaimPeer(config=config)
    patch_cli(monkeypatch, device)
    monkeypatch.setattr(claim, "claim_time", lambda: device.now)
    monkeypatch.setattr(cli_sec2, "claim_time", lambda: device.now)
    monkeypatch.setattr(opendisplay.device.api, "claim_time", lambda: device.now)
    import opendisplay.setup.runner as runner

    monkeypatch.setattr(runner, "claim_time", lambda: device.now)
    return device


def claim_answers(monkeypatch):
    lines = []

    def read():
        if not lines:
            raise EOFError
        line = lines.pop(0)
        if callable(line):
            return line()
        return line

    monkeypatch.setattr("builtins.input", read)
    yield lines
    assert not lines


def blocked_prompt(directory, event, *argv):
    patch = pytest.MonkeyPatch()
    peer = claim_peer(patch)
    # A failed claim must leave setup before it asks for any further input.
    selections = iter(["yes"])
    patch.setattr(cli_setup, "_input", lambda _: next(selections))
    prompt = cli_claim._input

    async def waiting(flow):
        loop = asyncio.get_running_loop()
        task = asyncio.current_task()

        def interrupt():
            if event == "expiry":
                peer.advance(180)
            elif event == "disconnect":
                asyncio.create_task(peer.disconnect())
            else:
                task.cancel()  # asyncio.run delivers Ctrl+C to the main task this way.

        def read():
            print("daemon", threading.current_thread().daemon, file=sys.stderr, flush=True)
            loop.call_soon_threadsafe(loop.call_later, 0.1, interrupt)
            return real_input()

        real_input = input
        patch.setattr("builtins.input", read)
        return await prompt(flow)

    patch.setattr(cli_claim, "_input", waiting)
    run_cli(Path(directory), *argv)


if __name__ == "__main__":
    mode, directory, *args = sys.argv[1:]
    if mode == "pipe":
        claim_peer(pytest.MonkeyPatch())
        run_cli(Path(directory), *args)
        print(input())  # The next line must still be available after the claim.
    else:
        if mode == "console":
            # Keep stdin and stdout attached to the new Windows console.
            sys.stderr = open(Path(directory) / "stderr.txt", "w", encoding="utf-8", buffering=1)
            assert sys.stdin.isatty()
        blocked_prompt(directory, *args)
