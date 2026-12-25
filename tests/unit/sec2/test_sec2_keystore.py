"""The SEC2 key store: key retention rules of SECURITY_V2.md § 8.8, mirrored from od-keystore.js."""

from __future__ import annotations

import json
import os
import stat
import sys
from contextlib import nullcontext
from pathlib import Path

import pytest

from opendisplay.sec2.errors import Sec2StorageError
from opendisplay.sec2.keystore import JsonFileKeyStore, KeyStore, MemoryKeyStore

K1, K2, K3, K4 = (bytes([i]) * 16 for i in (1, 2, 3, 4))
UID = bytes.fromhex("0000441bf6c96440")


@pytest.fixture(params=["memory", "json"])
def store(request: pytest.FixtureRequest, tmp_path: Path) -> KeyStore:
    if request.param == "memory":
        return MemoryKeyStore()
    return JsonFileKeyStore(tmp_path / "keys.json")


def test_an_unknown_device_has_no_keys(store: KeyStore) -> None:
    assert store.keys_to_try("OD4064C9") == []
    assert store.uid("OD4064C9") is None


def test_a_staged_key_is_tried_and_promoting_it_drops_the_others(store: KeyStore) -> None:
    store.add_candidate("OD4064C9", K1, "user")
    store.stage("OD4064C9", K2, "claim")

    assert store.keys_to_try("OD4064C9") == [K2, K1]  # the pending key first

    store.promote("OD4064C9", K2, uid=UID)

    assert store.keys_to_try("OD4064C9") == [K2]
    assert store.uid("OD4064C9") == UID


def test_keys_to_try_is_at_most_three_confirmed_first(store: KeyStore) -> None:
    store.promote("OD4064C9", K1, uid=UID)
    for key in (K2, K3, K4):
        store.add_candidate("OD4064C9", key, "user")

    assert store.keys_to_try("OD4064C9") == [K1, K4, K3]


def test_staging_keeps_the_confirmed_key_until_the_new_one_is_proven(store: KeyStore) -> None:  # Review Focus 5
    store.promote("OD4064C9", K1, uid=UID)
    store.stage("OD4064C9", K2, "rotation")

    assert store.keys_to_try("OD4064C9") == [K1, K2]


def test_forget_removes_every_key(store: KeyStore) -> None:
    store.promote("OD4064C9", K1, uid=UID)
    store.forget("OD4064C9")

    assert store.keys_to_try("OD4064C9") == []


def test_a_key_of_the_wrong_length_is_refused(store: KeyStore) -> None:
    with pytest.raises(ValueError, match="16"):
        store.stage("OD4064C9", bytes(15), "claim")


def test_the_json_store_survives_a_new_instance_and_is_private(tmp_path: Path) -> None:
    path = tmp_path / "sub" / "keys.json"
    JsonFileKeyStore(path).stage("OD4064C9", K2, "claim")
    JsonFileKeyStore(path).promote("OD4064C9", K2, uid=UID)

    assert JsonFileKeyStore(path).keys_to_try("OD4064C9") == [K2]
    if os.name == "posix":
        assert stat.S_IMODE(os.stat(path).st_mode) == 0o600
    assert json.loads(path.read_text())["format"] == 1


def test_an_unreadable_json_store_is_not_overwritten(tmp_path: Path) -> None:
    path = tmp_path / "keys.json"
    path.write_text("{not json")

    store = JsonFileKeyStore(path)
    with pytest.raises(Sec2StorageError, match="unreadable"):
        store.stage("OD4064C9", K1, "claim")
    assert path.read_text() == "{not json"


@pytest.mark.skipif(os.name != "posix", reason="Creating symlinks on Windows can require privileges")
def test_claim_preflight_replaces_a_symlink_without_changing_its_target(tmp_path: Path) -> None:
    target = tmp_path / "original.json"
    JsonFileKeyStore(target).promote("OD4064C9", K1, uid=UID)
    original = target.read_bytes()
    path = tmp_path / "keys.json"
    path.symlink_to(target)
    JsonFileKeyStore(path).check_claim_storage()
    assert not path.is_symlink()
    assert JsonFileKeyStore(path).confirmed("OD4064C9") == K1
    assert target.read_bytes() == original


def test_staging_fails_loudly_when_the_store_cannot_be_written(tmp_path: Path) -> None:
    blocked = tmp_path / "not-a-directory"
    blocked.touch()
    with pytest.raises(Sec2StorageError):
        JsonFileKeyStore(blocked / "keys.json").stage("OD4064C9", K1, "claim")


def test_keys_are_not_in_the_repr() -> None:
    store = MemoryKeyStore()
    store.promote("OD4064C9", K1, uid=UID)

    assert K1.hex() not in repr(store)


def _simulate_windows(monkeypatch: pytest.MonkeyPatch) -> None:
    """Windows skips the POSIX directory lock and cannot open directories."""
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(JsonFileKeyStore, "_locked", lambda self, **kwargs: nullcontext())
    real_open = os.open

    def fake_open(path: str | os.PathLike[str], flags: int, mode: int = 0o777) -> int:
        if os.path.isdir(path):
            raise PermissionError(13, "Permission denied", str(path))
        return real_open(path, flags, mode)

    monkeypatch.setattr(os, "open", fake_open)


def test_the_json_store_is_written_on_windows(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = tmp_path / "keys.json"
    _simulate_windows(monkeypatch)

    JsonFileKeyStore(path).stage("OD4064C9", K1, "claim")
    JsonFileKeyStore(path).promote("OD4064C9", K1, uid=UID)

    assert JsonFileKeyStore(path).keys_to_try("OD4064C9") == [K1]
    assert list(tmp_path.iterdir()) == [path]


@pytest.mark.parametrize("failing", ["fsync", "replace"])
def test_a_failed_file_write_still_fails_loudly_on_windows(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failing: str
) -> None:
    path = tmp_path / "keys.json"
    _simulate_windows(monkeypatch)

    def fail(*_args: object) -> None:
        raise OSError(5, "Input/output error")

    monkeypatch.setattr(os, failing, fail)

    with pytest.raises(Sec2StorageError, match="could not be written"):
        JsonFileKeyStore(path).stage("OD4064C9", K1, "claim")
    assert not path.exists()
    assert not list(tmp_path.iterdir())


def test_a_directory_that_cannot_be_flushed_fails_loudly_off_windows(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(sys, "platform", "linux")
    real_fsync = os.fsync

    def fail_directory_flush(fd: int) -> None:
        if stat.S_ISDIR(os.fstat(fd).st_mode):
            raise OSError(5, "Input/output error")
        real_fsync(fd)

    monkeypatch.setattr(os, "fsync", fail_directory_flush)

    with pytest.raises(Sec2StorageError, match="could not be written"):
        JsonFileKeyStore(tmp_path / "keys.json").stage("OD4064C9", K1, "claim")
