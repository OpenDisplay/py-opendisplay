"""`opendisplay claim`, `unclaim` and `rotate-key`, against the SEC2 reference device."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from refdevice import ClaimPeer, RefDevice

import opendisplay
from opendisplay import cli, cli_sec2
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
    return calls


def _run(tmp_path: Path, *argv: str) -> None:
    args = cli._build_parser().parse_args(
        [argv[0], "--device", NAME, "--key-store", str(tmp_path / "keys.json"), *argv[1:]]
    )
    args.func(args)


def test_claim_asks_for_the_code_and_stores_the_key(monkeypatch, tmp_path, capsys):
    device = ClaimPeer()
    _patch(monkeypatch, device)
    monkeypatch.setattr(cli_sec2, "_require_claim_terminal", lambda: None)
    codes = iter(["000000", "000001", "004 729"])
    monkeypatch.setattr(cli_sec2.getpass, "getpass", lambda prompt: next(codes))
    _run(tmp_path, "claim")
    assert device.claimed and device.attempts == 3 and device.events.count("start") == 1
    assert JsonFileKeyStore(tmp_path / "keys.json").keys_to_try(owner_slot(device.uid)) == [device.k_dev]
    out = capsys.readouterr().err
    assert "claimed" in out and "004 729" not in out and "hold the display" not in out


def test_old_firmware_never_uses_legacy_claim(monkeypatch, tmp_path, capsys):
    device = RefDevice()
    device.direct_ble = True
    _patch(monkeypatch, device)
    with pytest.raises(SystemExit):
        _run(tmp_path, "claim")
    assert all(frame[:2] != b"\0U" for frame in device.written)
    assert "compatible" in capsys.readouterr().err.lower()


def test_unusable_panel_cannot_skip_the_code(monkeypatch, tmp_path):
    device = ClaimPeer()
    device.reason = 6
    _patch(monkeypatch, device)
    with pytest.raises(SystemExit):
        _run(tmp_path, "claim")
    assert device.events == ["discover"] and not device.claimed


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
    monkeypatch.setattr(cli_sec2.sys, "stdin", None)
    with pytest.raises(SystemExit):
        _run(tmp_path, "claim")
    assert device.events == ["discover"]
