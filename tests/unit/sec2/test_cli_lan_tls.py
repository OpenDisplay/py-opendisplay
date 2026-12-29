"""The CLI's LAN TLS options: which pre-shared key a command connects with, and how it explains a missing UID."""

from __future__ import annotations

from pathlib import Path

import pytest
from test_lan_tls import _K_LAN, _KEY, _MDNS_MAC, _PSK_2X, _UID, _StopTransport

from opendisplay import cli
from opendisplay.device import facade
from opendisplay.sec2.keystore import JsonFileKeyStore, owner_slot

_UID_OPTION = ("--uid", _UID.hex())
_KEY_OPTION = ("--key", _KEY.hex())


@pytest.fixture
def store(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> JsonFileKeyStore:
    monkeypatch.setattr(facade, "TcpTransport", _StopTransport)
    monkeypatch.setattr(_StopTransport, "psk", None)
    return JsonFileKeyStore(tmp_path / "keys.json")


def _run(store: JsonFileKeyStore, command: tuple[str, ...], *options: str) -> None:
    argv = [*command, "--host", "192.0.2.7", "--tls", "--key-store", str(store.path), *options]
    args = cli._build_parser().parse_args(argv)
    with pytest.raises(SystemExit) as exit_info:
        args.func(args)
    assert exit_info.value.code == 1


def _commands(tmp_path: Path) -> list[tuple[str, ...]]:
    """One command for each way the CLI modules open a connection."""
    return [
        ("info",),
        ("slideshow", "show"),
        ("raw", "--cmd", "0043"),
        ("migrate", "--dry-run"),
        ("backup-config", str(tmp_path / "backup.json")),
        ("setup",),
    ]


def test_every_command_reaches_a_claimed_display_with_its_stored_key(store, tmp_path) -> None:
    store.promote(owner_slot(_UID), _KEY, uid=_UID)
    for command in _commands(tmp_path):
        _StopTransport.psk = None
        _run(store, command, *_UID_OPTION)
        assert _StopTransport.psk == _K_LAN, command


@pytest.mark.parametrize(
    ("options", "expected"),
    [
        pytest.param((*_KEY_OPTION, *_UID_OPTION), _K_LAN, id="key-and-uid"),
        pytest.param((*_KEY_OPTION, "--uid", _UID.hex().upper()), _K_LAN, id="upper-case-uid"),
        pytest.param(_KEY_OPTION, _PSK_2X, id="key-alone-is-2x"),
    ],
)
def test_given_key(store, options, expected) -> None:
    _run(store, ("info",), *options)
    assert _StopTransport.psk == expected


def test_stored_key_is_found_by_bluetooth_address(store) -> None:
    store.promote(_MDNS_MAC.upper(), _KEY, uid=_UID)
    _run(store, ("info",), "--mac", _MDNS_MAC)
    assert _StopTransport.psk == _K_LAN


def test_missing_uid_names_the_options_to_pass(store, tmp_path, capsys) -> None:
    store.promote(owner_slot(_UID), _KEY, uid=_UID)
    for command in _commands(tmp_path):
        _run(store, command)
        error = " ".join(capsys.readouterr().err.split())
        assert "pass --uid" in error and "--key" in error and "uid=" not in error, command
    assert _StopTransport.psk is None


@pytest.mark.parametrize("uid", ["", "0001", "000102aabbccddf", "000102aabbccddff00", "000102aabbccddfg"])
def test_bad_uid_is_refused(capsys, uid) -> None:
    with pytest.raises(SystemExit) as exit_info:
        cli._build_parser().parse_args(["info", "--host", "192.0.2.7", "--tls", "--uid", uid])
    assert exit_info.value.code == 2
    assert "16 hex digits" in capsys.readouterr().err
