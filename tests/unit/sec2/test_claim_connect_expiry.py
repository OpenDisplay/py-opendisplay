"""The claim deadline running out while the link is still being opened."""

from __future__ import annotations

import asyncio

import pytest
from test_cli_sec2 import answers, peer  # noqa: F401 (fixtures)

import opendisplay
from opendisplay import cli, cli_sec2, cli_setup
from opendisplay.exceptions import OpenDisplayTimeoutError


def _run(tmp_path, command, *options):
    argv = [command, "--device", "OD4064C9", "--key-store", str(tmp_path / "keys.json"), *options]
    args = cli._build_parser().parse_args(argv)
    args.func(args)


def _stall(monkeypatch, peer, on_connect):  # noqa: F811
    """Hang connection number ``on_connect``, opened 179.95 s after its selection."""
    opened = 0
    link_up = peer.connect

    async def connect():
        nonlocal opened
        opened += 1
        if opened == on_connect:
            await asyncio.Event().wait()
        await link_up()

    monkeypatch.setattr(peer, "connect", connect)
    for module in (cli_sec2, cli_setup):

        def late(_connect=module.connect, **kwargs):
            peer.advance(179.95)
            return _connect(**kwargs)

        monkeypatch.setattr(module, "connect", late)


@pytest.mark.parametrize("command", ["claim", "setup", "upgrade"])
def test_an_expired_connect_ends_with_a_message(monkeypatch, peer, tmp_path, capsys, command):  # noqa: F811
    # The setup flow reads the display on a first connection, before the selection.
    _stall(monkeypatch, peer, on_connect=1 if command == "claim" else 2)
    options = () if command == "claim" else ("--claim", "--state-file", str(tmp_path / "run.json"))

    with pytest.raises(SystemExit) as exit_info:
        _run(tmp_path, command, *options)

    assert exit_info.value.code == 1
    assert "Error: Device error: Claim timed out" in capsys.readouterr().err
    assert "start" not in peer.events


@pytest.mark.parametrize("command", ["setup", "upgrade"])
def test_the_same_command_goes_on_after_an_expired_connect(
    monkeypatch,
    answers,  # noqa: F811
    peer,  # noqa: F811
    tmp_path,
    capsys,
    command,
):
    state = tmp_path / "run.json"
    argv = (command, "--claim", "--state-file", str(state))
    with monkeypatch.context() as patch:
        _stall(patch, peer, on_connect=2)
        with pytest.raises(SystemExit):
            _run(tmp_path, *argv)
    assert state.exists() and not peer.claimed

    answers.append("004729")
    _run(tmp_path, *argv)

    assert "Going on from" in capsys.readouterr().err
    assert peer.claimed and not state.exists()


async def test_a_callers_own_timeout_is_not_converted(monkeypatch, peer):  # noqa: F811
    monkeypatch.setattr(peer, "connect", asyncio.Event().wait)

    with pytest.raises(TimeoutError):
        async with asyncio.timeout(0.01), opendisplay.connect(transport=peer, claim_selected_at=peer.now):
            pytest.fail("connected")


async def test_a_timeout_from_the_link_is_not_the_deadline(monkeypatch, peer):  # noqa: F811
    async def refuse():
        raise TimeoutError("from the adapter")

    monkeypatch.setattr(peer, "connect", refuse)

    with pytest.raises(TimeoutError, match="from the adapter"):
        async with opendisplay.connect(transport=peer, claim_selected_at=peer.now):
            pytest.fail("connected")


async def test_the_deadline_raises_the_librarys_timeout(monkeypatch, peer):  # noqa: F811
    monkeypatch.setattr(peer, "connect", asyncio.Event().wait)
    connection = opendisplay.connect(transport=peer, claim_selected_at=peer.now)
    peer.advance(179.99)

    with pytest.raises(OpenDisplayTimeoutError, match="Claim timed out"):
        async with connection:
            pytest.fail("connected")
