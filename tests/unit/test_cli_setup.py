"""`opendisplay setup`, `upgrade` and `update`: the setup flow's requests as terminal prompts."""

from __future__ import annotations

import json
import stat
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from test_profile import _config, _display
from test_setup_runner import KEY, MANIFEST, _factory, _keyed, _migration, _World  # noqa: F401 (autouse fixture)

from opendisplay import cli, cli_setup
from opendisplay.firmware import UpdateOutcome, UpdateResult
from opendisplay.models.config_json import config_to_json
from opendisplay.models.ident import FirmwareTarget


class _Releases:
    def __init__(self) -> None:
        self.asked = 0

    async def manifest(self) -> Any:
        self.asked += 1
        return MANIFEST

    async def fetch(self, name: str) -> bytes:
        raise AssertionError("no download expected")


def _args(argv: list[str]) -> Any:
    return cli._build_parser().parse_args(argv)


def _answers(monkeypatch: pytest.MonkeyPatch, *typed: str) -> list[str]:
    prompts: list[str] = []
    queue = list(typed)

    def fake_input(prompt: str) -> str:
        prompts.append(prompt)
        if not queue:
            raise AssertionError(f"Unexpected prompt: {prompt}")
        return queue.pop(0)

    monkeypatch.setattr(cli_setup, "_input", fake_input)
    return prompts


def test_claim_code_cannot_use_the_generic_prompt(monkeypatch) -> None:
    from opendisplay.setup import requests as rq

    args = _args(["setup", "--device", "OD1", "--claim"])
    monkeypatch.setattr(cli_setup, "_input", lambda _: "yes")
    assert cli_setup._answer(rq.NeedClaimSelection("OD1"), args)
    with pytest.raises(cli_setup.SetupError, match="live terminal session"):
        cli_setup._answer(rq.NeedClaimCode(), args)


def test_the_key_choice_options() -> None:
    assert _args(["setup", "--device", "OD1"]).want_key is None
    assert _args(["setup", "--device", "OD1", "--claim"]).want_key is True
    assert _args(["setup", "--device", "OD1", "--no-key"]).want_key is False
    with pytest.raises(SystemExit):
        _args(["setup", "--device", "OD1", "--claim", "--no-key"])


async def test_an_upgrade_pauses_for_the_wired_install_and_resumes_from_the_state_file(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    world = _World(major=2, target=FirmwareTarget.ESP32, config=_keyed())
    state, backup = tmp_path / "run.json", tmp_path / "backup.json"
    argv = [
        "upgrade",
        "--device",
        "OD1",
        "--no-key",
        "--board",
        "s3-n32r8-extuart",
        "--state-file",
        str(state),
        "--backup",
        str(backup),
        "--yes-untested",
    ]
    releases = _Releases()

    await cli_setup._setup(_args(argv), open_device=_factory(world), releases=releases)

    out = capsys.readouterr().err
    assert "opendisplay-s3-n32r8-extuart-merged.bin" in out and "opendisplay.org/firmware/install" in out
    assert out.index("Backing up the config") < out.index("Installing firmware 3.0")
    assert "run the same command again" in out
    assert state.exists() and KEY.hex() not in state.read_text()
    assert KEY.hex() in backup.read_text()
    assert stat.S_IMODE(backup.stat().st_mode) == 0o600

    world.major, world.claim_mode, world.fresh, world.config = 3, True, True, None  # flashed over USB
    _answers(monkeypatch, "y")  # the panel check
    await cli_setup._setup(_args(argv), open_device=_factory(world), releases=releases)

    assert "use_without_key" in world.calls and "config_write" in world.calls
    out = capsys.readouterr().err
    assert "set up" in out.lower()
    for line in ("Leaving claim mode", "Configuring the display", "Checking the panel"):
        assert out.count(line) == 1, line
    assert releases.asked == 2  # the second run reads it again only for the drive data of its config


async def test_a_backup_never_overwrites_an_earlier_one(tmp_path: Path) -> None:
    first = tmp_path / "backup.json"
    first.write_text("earlier")
    sink = cli_setup._backup_sink(first)

    sink(b"{}")

    assert first.read_text() == "earlier"
    assert (tmp_path / "backup-1.json").read_text() == "{}"


async def test_a_bg22_install_needs_the_word_yes(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    from opendisplay.setup import requests as rq  # pylint: disable=import-outside-toplevel

    _answers(monkeypatch, "y")
    request = rq.NeedConfirmation(reason="no_rollback", detail="no old image", subject="bg22")
    assert cli_setup._answer(request, _args(["setup", "--device", "OD1", "--yes-untested"])) is False

    _answers(monkeypatch, "yes")
    assert cli_setup._answer(request, _args(["setup", "--device", "OD1"])) is True


async def test_a_config_file_answers_the_config_request(tmp_path: Path) -> None:
    from opendisplay.setup import requests as rq  # pylint: disable=import-outside-toplevel

    path = tmp_path / "config.json"
    path.write_text(json.dumps(config_to_json(_config(displays=[_display(panel_ic_type=0x0037)]))))

    config = cli_setup._answer(rq.NeedConfig(), _args(["setup", "--device", "OD1", "--config", str(path)]))

    assert config.displays[0].panel_ic_type == 0x0037


async def test_a_config_file_with_a_malformed_key_is_a_clean_error(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    exported = config_to_json(_keyed())
    next(p for p in exported["packets"] if p["id"] == "39")["fields"]["encryption_key"] = "c0ffee"
    path = tmp_path / "config.json"
    path.write_text(json.dumps(exported))
    world = _World(claim_mode=True, fresh=True, config=None)

    args = _args(["setup", "--device", "OD1", "--no-key", "--config", str(path)])
    args.backup = str(tmp_path / "backup.json")
    with pytest.raises(SystemExit) as exc:
        await cli_setup._setup(args, open_device=_factory(world), releases=_Releases())

    assert exc.value.code == 1
    err = capsys.readouterr().err
    assert "Cannot read config file" in err and "encryption_key" in err and "c0ffee" not in err
    assert "config_write" not in world.calls


async def test_update_says_whether_the_device_can_roll_back_and_asks_on_a_bg22(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    image = tmp_path / "ota.gbl"
    image.write_bytes(b"\xeb\x17\xa6\x03" + bytes(10))
    sent: list[bytes] = []

    async def update(data: bytes, **kw: Any) -> UpdateResult:
        sent.append(data)
        return UpdateResult(UpdateOutcome.UPDATED, "3.0.1", "3.0.2", "The display runs 3.0.2.")

    class _Conn:
        async def __aenter__(self) -> Any:
            return SimpleNamespace(firmware=SimpleNamespace(can_roll_back=False, update=update))

        async def __aexit__(self, *exc: object) -> None:
            return None

    monkeypatch.setattr(cli_setup, "connect", lambda **kw: _Conn())
    _answers(monkeypatch, "no")
    with pytest.raises(SystemExit):
        await cli_setup._update(_args(["update", "--device", "OD1", "--file", str(image)]))
    assert not sent and "cannot return to its old image" in capsys.readouterr().err

    _answers(monkeypatch, "yes")
    await cli_setup._update(_args(["update", "--device", "OD1", "--file", str(image)]))
    assert sent and "The display runs 3.0.2." in capsys.readouterr().err


_MANIFEST_311 = (Path(__file__).parent.parent / "fixtures" / "firmware" / "manifest-3.1.1.json").read_bytes()


class _Releases311:
    """ReleaseDownloader with the 3.1.1 manifest; fetch returns the file's name as its bytes."""

    def __init__(self, tag: str | None = None) -> None:
        self.tag, self.fetched = tag, []

    async def manifest(self) -> Any:
        from opendisplay.firmware.releases import ReleaseManifest

        return ReleaseManifest.parse(_MANIFEST_311)

    async def fetch(self, name: str) -> bytes:
        self.fetched.append(name)
        return name.encode()


def _update_conn(board: str | None, sent: list[bytes]) -> Any:
    async def update(data: bytes, **kw: Any) -> UpdateResult:
        sent.append(data)
        return UpdateResult(UpdateOutcome.UPDATED, "3.1.0", "3.1.1", "The display runs 3.1.1.")

    class _Conn:
        async def __aenter__(self) -> Any:
            ident = SimpleNamespace(board=board)
            return SimpleNamespace(
                profile=SimpleNamespace(ident=ident),
                firmware=SimpleNamespace(can_roll_back=True, update=update),
            )

        async def __aexit__(self, *exc: object) -> None:
            return None

    return _Conn()


@pytest.mark.parametrize(
    ("reported", "argv", "expected"),
    [
        ("s3-n16r8", [], "opendisplay-s3-n16r8-app.bin"),  # the board READ_IDENT reports
        (None, ["--board", "s3-n32r8-extuart"], "opendisplay-s3-n32r8-extuart-app.bin"),  # older firmware
    ],
)
async def test_update_without_a_file_takes_the_release_image_for_the_board(
    monkeypatch: pytest.MonkeyPatch, reported: str | None, argv: list[str], expected: str
) -> None:
    sent: list[bytes] = []
    monkeypatch.setattr(cli_setup, "connect", lambda **kw: _update_conn(reported, sent))
    monkeypatch.setattr(cli_setup, "ReleaseDownloader", _Releases311)

    await cli_setup._update(_args(["update", "--device", "OD1", *argv]))

    assert sent == [expected.encode()]


async def test_update_without_a_file_or_a_board_says_what_to_pass(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    sent: list[bytes] = []
    monkeypatch.setattr(cli_setup, "connect", lambda **kw: _update_conn(None, sent))
    monkeypatch.setattr(cli_setup, "ReleaseDownloader", _Releases311)

    with pytest.raises(SystemExit):
        await cli_setup._update(_args(["update", "--device", "OD1"]))

    assert not sent and "--board NAME or --file IMAGE" in " ".join(capsys.readouterr().err.split())


async def test_update_for_a_board_the_release_lacks_fails(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    sent: list[bytes] = []
    monkeypatch.setattr(cli_setup, "connect", lambda **kw: _update_conn("no-such-board", sent))
    monkeypatch.setattr(cli_setup, "ReleaseDownloader", _Releases311)

    with pytest.raises(SystemExit):
        await cli_setup._update(_args(["update", "--device", "OD1"]))

    assert not sent and "no Bluetooth image for board 'no-such-board'" in " ".join(capsys.readouterr().err.split())


# ── --usb-port: a 2.x nRF52840 installed over USB by the run ─────────────────


def test_the_usb_port_option() -> None:
    assert _args(["upgrade", "--device", "OD1"]).usb_port is None
    assert _args(["upgrade", "--device", "OD1", "--usb-port", "auto"]).usb_port == "auto"


def _usb_request(*candidates: str) -> Any:
    from opendisplay.setup import requests as rq  # pylint: disable=import-outside-toplevel

    return rq.NeedUsbPort(board="xiao_nrf52840", candidates=candidates, erases_config=True)


def test_a_given_usb_port_answers_the_port_request() -> None:
    args = _args(["upgrade", "--device", "OD1", "--usb-port", "/dev/cu.usbmodem1"])
    assert cli_setup._answer(_usb_request("/dev/cu.usbmodem1", "/dev/cu.usbmodem2"), args) == "/dev/cu.usbmodem1"


def test_auto_takes_the_only_usb_port() -> None:
    args = _args(["upgrade", "--device", "OD1", "--usb-port", "auto"])
    assert cli_setup._answer(_usb_request("/dev/cu.usbmodem1"), args) == "/dev/cu.usbmodem1"


def test_auto_asks_when_there_are_several_usb_ports(monkeypatch: pytest.MonkeyPatch) -> None:
    prompts = _answers(monkeypatch, "/dev/cu.usbmodem2")
    args = _args(["upgrade", "--device", "OD1", "--usb-port", "auto"])
    assert cli_setup._answer(_usb_request("/dev/cu.usbmodem1", "/dev/cu.usbmodem2"), args) == "/dev/cu.usbmodem2"
    assert len(prompts) == 1


def test_an_empty_answer_means_no_usb(monkeypatch: pytest.MonkeyPatch) -> None:
    _answers(monkeypatch, "")
    args = _args(["upgrade", "--device", "OD1", "--usb-port", "auto"])
    assert cli_setup._answer(_usb_request(), args) is None


async def test_an_upgrade_with_a_usb_port_installs_without_pausing(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    from test_setup_runner import (  # pylint: disable=import-outside-toplevel
        USB_PACKAGES,
        USB_PORT,
        _nrf52840_world,
        _script_install,
        _usb_manifest,
        _UsbPorts,
    )

    world = _nrf52840_world()
    installed = _script_install(monkeypatch, world)
    monkeypatch.setattr(cli_setup, "SerialxPorts", _UsbPorts)

    class Releases:
        async def manifest(self) -> Any:
            return _usb_manifest()

        async def fetch(self, name: str) -> bytes:
            return USB_PACKAGES[name]

    _answers(monkeypatch, "y")  # the panel check
    argv = ["upgrade", "--device", "OD1", "--no-key", "--usb-port", "auto", "--backup", str(tmp_path / "b.json")]
    argv += ["--state-file", str(tmp_path / "run.json"), "--yes-untested"]
    await cli_setup._setup(_args(argv), open_device=_factory(world), releases=Releases())

    assert [port for port, _ in installed] == [USB_PORT]
    out = capsys.readouterr().err
    assert "run the same command again" not in out
    assert "10%" in out and "50%" in out and "100%" in out  # in 10% steps: 55 shows as 50
    assert "set up" in out.lower()
