"""tools/sync_drive_presets.py: which manifest entries it takes from a release."""

from __future__ import annotations

import hashlib
import importlib.util
import json
import sys
from importlib.resources import files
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


def _release(
    monkeypatch: pytest.MonkeyPatch, entries: list[tuple[str, str]], simple: bytes | None = None
) -> tuple[ModuleType, list[str]]:
    """A release whose manifest lists ``entries`` (file, type)."""
    tool = _load()
    blobs = {name: json.dumps({"file": name}).encode() for name, _ in entries}
    if simple is not None:
        blobs[tool.SIMPLE_PRESETS] = simple
    presets = [
        {
            "file": name,
            "type": kind,
            "schema_version": 2 if simple is not None and name == tool.SIMPLE_PRESETS else 1,
            "size": len(blobs[name]),
            "sha256": hashlib.sha256(blobs[name]).hexdigest(),
        }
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
    """The first simple-config schema had no alternates."""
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


@pytest.mark.parametrize("with_candidates", [False, True])
def test_sync_candidate_provenance(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, with_candidates: bool) -> None:
    package = files("opendisplay.panels")
    bundled = package.joinpath("panel_candidates.json").read_bytes()
    candidate = json.loads(bundled)[0]
    packet_list = [{"id": 0xB4, "number": 0, "body_hex": "000101030405"}]
    simple = json.dumps(
        {
            "boards": [
                {
                    "id": candidate["board"],
                    "index": candidate["board_index"],
                    "drive_class": candidate["drive_class"],
                    "fields": {
                        "system_config": {"ic_type": candidate["ic_type"]},
                        "manufacturer_data": {
                            k: candidate[k] for k in ("manufacturer_id", "board_type", "board_revision")
                        },
                    },
                    "panel_candidates": {candidate["display"]: packet_list},
                }
            ],
            "displays": [
                {
                    "id": candidate["display"],
                    "index": candidate["display_index"],
                    "panel_ic_type_2x": candidate["panel_ic_type_2x"],
                    "fields": {"display": {k: candidate[k] for k in ("pixel_width", "pixel_height", "color_scheme")}},
                    "drive": {candidate["drive_class"]: {"panel_ic_type": candidate["panel_ic_type"]}},
                }
            ],
        }
    ).encode()
    tool, _ = _release(
        monkeypatch,
        [
            ("drive_presets.json", "drive-presets"),
            ("drive_presets_nrf52811.json", "drive-presets"),
            ("simple_config_presets.json", "simple-config-presets"),
        ],
        simple if with_candidates else None,
    )
    record = tmp_path / "source.json"
    target = tmp_path / "panel_candidates.json"
    original = json.loads(package.joinpath("source.json").read_bytes())
    record.write_text(json.dumps(original), encoding="utf-8")
    target.write_bytes(bundled)
    monkeypatch.setattr(tool, "PANELS", tmp_path)
    monkeypatch.setattr(tool, "RECORD", record)
    monkeypatch.setattr(sys, "argv", [str(_TOOL), "--release", "test"])

    assert tool.main() == 0
    written = json.loads(record.read_bytes())["panel_candidates"]
    if with_candidates:
        assert written["release"] == "test" and written["commit"] == "abc"
        assert written["source_sha256"] == hashlib.sha256(simple).hexdigest()
        assert written["sha256"] == hashlib.sha256(target.read_bytes()).hexdigest()
        assert json.loads(target.read_bytes()) == [{**candidate, "packets": packet_list}]
    else:
        assert written == original["panel_candidates"]
        assert target.read_bytes() == bundled
    sys.argv.append("--check")
    assert tool.main() == 0
    if with_candidates:
        expected = target.read_bytes()
        target.write_bytes(b"[]\n")
        assert tool.main() == 1
        summary = tmp_path / "summary.md"
        sys.argv[-1:] = ["--summary", str(summary)]
        assert tool.main() == 0
        assert target.read_bytes() == expected
        assert "Panel candidate presets changed." in summary.read_text(encoding="utf-8")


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
