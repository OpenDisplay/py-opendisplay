"""`opendisplay upload --state-file`: the file must match what the library knows after the upload."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from PIL import Image

from opendisplay import PartialState, cli
from opendisplay.exceptions import BLETimeoutError


def _upload(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, error: BaseException | None) -> Path:
    """Run the command against a device whose upload raises ``error``; return the state file."""

    class Device:
        async def __aenter__(self) -> Device:
            return self

        async def __aexit__(self, *exc: object) -> None:
            return None

        @property
        def legacy(self) -> Device:
            return self

        async def upload_image(self, _image: Image.Image, *, state: PartialState, **_kwargs: Any) -> None:
            state.invalidate()  # as the library does when it starts sending
            if error is not None:
                raise error
            state.commit(2, b"\x01" * 4, 2, 2)

    monkeypatch.setattr(cli, "_open_device", lambda _kwargs: Device())
    image, state_file = tmp_path / "img.png", tmp_path / "state"
    Image.new("RGB", (2, 2), "white").save(image)
    state_file.write_bytes(PartialState(1, b"\x00" * 4, 2, 2, 1).to_bytes())
    args = cli._build_parser().parse_args(
        ["upload", str(image), "--device", "OD58D951", "--state-file", str(state_file)]
    )

    if error is None:
        args.func(args)
    else:
        with pytest.raises((SystemExit, KeyboardInterrupt)):
            args.func(args)
    return state_file


@pytest.mark.parametrize("error", [None, BLETimeoutError("no 0x73"), KeyboardInterrupt()])
def test_state_file_is_saved_whether_or_not_the_upload_succeeds(
    error: BaseException | None, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    state_file = _upload(monkeypatch, tmp_path, error)

    saved = PartialState.from_bytes(state_file.read_bytes())
    assert (saved.etag, saved.last_image) == ((2, b"\x01" * 4) if error is None else (0, None))


def test_failed_save_does_not_hide_the_upload_error(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    def full(_path: str, _state: PartialState) -> None:
        raise OSError("No space left on device")

    monkeypatch.setattr(cli, "_save_partial_state", full)
    _upload(monkeypatch, tmp_path, BLETimeoutError("no 0x73"))

    shown = " ".join(capsys.readouterr().err.split())
    assert "Error: BLE timeout: no 0x73" in shown
    assert "No space left on device" in shown and "may be out of date" in shown
