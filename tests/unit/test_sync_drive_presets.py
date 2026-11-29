"""tools/sync_drive_presets.py: which manifest entries it takes from a release."""

from __future__ import annotations

import hashlib
import importlib.util
import json
from pathlib import Path
from types import ModuleType

import pytest

_TOOL = Path(__file__).resolve().parents[2] / "tools" / "sync_drive_presets.py"


def _load() -> ModuleType:
    spec = importlib.util.spec_from_file_location("sync_drive_presets", _TOOL)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _release(monkeypatch: pytest.MonkeyPatch, entries: list[tuple[str, str]]) -> tuple[ModuleType, list[str]]:
    """A release whose manifest lists ``entries`` (file, type)."""
    tool = _load()
    blobs = {name: json.dumps({"file": name}).encode() for name, _ in entries}
    presets = [
        {"file": name, "type": kind, "size": len(blobs[name]), "sha256": hashlib.sha256(blobs[name]).hexdigest()}
        for name, kind in entries
    ]
    blobs["manifest.json"] = json.dumps({"commit": "abc", "presets": presets}).encode()
    fetched: list[str] = []

    def get(url: str, *, api: bool = False) -> bytes:
        name = url.rsplit("/", 1)[1]
        fetched.append(name)
        return blobs[name]

    monkeypatch.setattr(tool, "_get", get)
    return tool, fetched


def test_other_preset_types_are_skipped(monkeypatch: pytest.MonkeyPatch) -> None:
    """Releases after 3.2.0 list simple_config_presets.json in ``presets`` too (Firmware_Unified #129)."""
    tool, fetched = _release(
        monkeypatch,
        [
            ("drive_presets.json", "drive-presets"),
            ("drive_presets_nrf52811.json", "drive-presets"),
            ("simple_config_presets.json", "simple-config-presets"),
        ],
    )

    _, files = tool.fetch_release("3.3.0")

    assert set(files) == {"drive_presets.json", "drive_presets_nrf52811.json"}
    assert "simple_config_presets.json" not in fetched


def test_a_new_drive_database_still_stops_the_sync(monkeypatch: pytest.MonkeyPatch) -> None:
    tool, _ = _release(
        monkeypatch,
        [
            ("drive_presets.json", "drive-presets"),
            ("drive_presets_nrf52811.json", "drive-presets"),
            ("drive_presets_telink.json", "drive-presets"),
        ],
    )

    with pytest.raises(SystemExit, match="does not bundle yet: drive_presets_telink.json"):
        tool.fetch_release("3.3.0")
