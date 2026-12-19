"""The setup runner: one scripted run per starting state, each saved and restored mid-way.

A ``_World`` is the display across connections (firmware, security state, stored config); every
``run_until_input`` opens a fresh ``_Dev`` on it, as the runner re-reads the device each time.
"""

from __future__ import annotations

import dataclasses
import hashlib
import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest
from test_profile import _config, _display

from opendisplay.device.channel import SecureChannel
from opendisplay.firmware.releases import ReleaseManifest
from opendisplay.models.config import FlashConfig, GlobalConfig, SecurityConfig
from opendisplay.models.enums import ColorScheme, ICType
from opendisplay.models.ident import FirmwareTarget
from opendisplay.sec2.wire import SecState, SecStatus
from opendisplay.setup import Step
from opendisplay.setup import requests as rq
from opendisplay.setup import runner as runner_mod
from opendisplay.setup.runner import SetupError, SetupRun

KEY = bytes(range(1, 17))
MANIFEST = ReleaseManifest.parse(
    (Path(__file__).parents[1] / "fixtures" / "firmware" / "manifest-3.0.2.json").read_bytes()
)


def _keyed(ic_type: int = ICType.ESP32_S3) -> GlobalConfig:
    security = SecurityConfig(
        encryption_enabled=1,
        encryption_key=KEY,
        session_timeout_seconds=0,
        flags=0,
        reset_pin=0xFF,
        reserved=bytes(43),
    )
    return _config(ic_type=ic_type, displays=[_display(panel_ic_type=0x0037)], security_config=security)


@dataclasses.dataclass
class _World:  # pylint: disable=too-many-instance-attributes
    major: int = 3
    target: int = FirmwareTarget.ESP32
    state: SecState = SecState.UNCLAIMED
    lan: bool = False
    claim_mode: bool = False
    hold: bool = False
    ending_reads: int = 0
    quarantined: bool = False
    fresh: bool = False
    key_legacy: bool = False
    config: GlobalConfig | None = None
    needs_migration: bool = False
    code: str = "123456"
    calls: list[str] = dataclasses.field(default_factory=list)
    on_wired_install: Any = None  # what the USB install leaves behind
    untested: bool = False  # the move's drive data needs the user's confirmation

    def status(self) -> SecStatus | None:
        if self.major < 3:
            return None
        flags = (0x01 if self.claim_mode else 0) | (0x20 if self.fresh else 0)
        if self.claim_mode and self.hold:
            flags |= 0x40  # CONFIG_LOCKED
        return SecStatus(
            2,
            self.state,
            flags,
            300 if self.claim_mode else 0,
            bytes(8),
            3600,
            (0x04 if self.key_legacy else 0)
            | (0x01 if self.config else 0)
            | (0x10 if self.hold and (self.claim_mode or self.state == SecState.UNCLAIMED) else 0),
            3,
        )


class _Flow:
    def __init__(self, world: _World) -> None:
        self.world = world

    uid = bytes(8)
    remaining = 118
    attempts = 0

    async def start(self) -> None:
        self.world.calls.append("claim_begin")

    async def submit(self, typed: str) -> bool:
        self.attempts += 1
        if typed.replace(" ", "") != self.world.code:
            return False
        self.world.calls.append("claim_confirm")
        self.world.state, self.world.fresh = SecState.CLAIMED, False
        self.world.claim_mode = bool(self.world.ending_reads)
        return True

    async def abort(self) -> None:
        self.world.calls.append("claim_abort")


class _Dev:
    def __init__(self, world: _World) -> None:
        w = self.world = world
        self.profile = SimpleNamespace(
            firmware={"major": w.major, "minor": 0, "patch": 2, "sha": ""},
            ident=None,
            target=w.target,
            configured=w.config is not None,
            needs_migration=w.needs_migration,
            color_scheme=ColorScheme.BWRY,
            width=800,
            height=480,
        )

        async def use_without_key() -> None:
            w.calls.append("use_without_key")
            w.quarantined = w.hold
            w.claim_mode = w.fresh = False

        async def claim(*, selected_at: float, expected_uid: bytes) -> _Flow:
            assert expected_uid == w.status().uid
            return _Flow(w)

        async def rotate_key() -> bytes:
            w.calls.append("rotate_key")
            w.key_legacy = False
            return bytes(16)

        async def read() -> GlobalConfig | None:
            return w.config

        async def write(config: GlobalConfig) -> None:
            w.calls.append("config_write")
            w.config, w.needs_migration = config, False

        async def trigger_dfu_bootloader() -> None:
            w.calls.append("enter_dfu")

        async def clear_gatt_cache() -> bool:
            w.calls.append("clear_gatt_cache")
            return True

        async def read_ident() -> None:
            w.calls.append("read_ident")

        async def show(image: Any, **kw: Any) -> None:
            if w.quarantined:
                w.calls.append("quarantined")
                await SecureChannel(
                    SimpleNamespace(read_response=AsyncMock(return_value=bytes.fromhex("ff70fb")))
                ).read(1)
            w.calls.append(f"show:{image.size[0]}x{image.size[1]}")

        self.security = SimpleNamespace(
            status=w.status(),
            sec2_session_open=w.state == SecState.CLAIMED and not w.lan,
            connected_as_owner=w.state == SecState.CLAIMED,
            over_lan=w.lan,
            use_without_key=use_without_key,
            claim=claim,
            rotate_key=rotate_key,
        )
        self.config = SimpleNamespace(cached=w.config, read=read, write=write)
        self.legacy = SimpleNamespace(
            mac_address="AA:BB:CC:DD:EE:FF",
            device_name="OD123456",
            trigger_dfu_bootloader=trigger_dfu_bootloader,
            clear_gatt_cache=clear_gatt_cache,
            read_ident=read_ident,
            _redraw_keys=lambda: ("AA:BB:CC:DD:EE:FF",),
        )
        self.display = SimpleNamespace(show=show)


def _factory(world: _World) -> Any:
    @asynccontextmanager
    async def open_device() -> AsyncIterator[_Dev]:
        world.calls.append("connect")
        dev = _Dev(world)
        yield dev
        world.calls.append("disconnect")
        if world.ending_reads and dev.security.status.state == SecState.CLAIMED:
            world.calls.append("claim_ending")
            world.ending_reads -= 1
            if not world.ending_reads:
                world.claim_mode = False

    return open_device


@pytest.fixture(autouse=True)
def _migration(monkeypatch: pytest.MonkeyPatch) -> list[Any]:
    """plan_migration as a script: needed when the device needs it, equivalent data for 0x0037."""
    seen: list[Any] = []

    def plan(config: Any, profile: Any, db: Any, *, panel_ic_type: int | None = None) -> Any:
        seen.append(panel_ic_type)
        _DBS_USED.append(db.source)
        needed = config is not None and (profile.needs_migration or not profile.configured)
        blocked = config is None or not config.displays
        return SimpleNamespace(
            needed=needed or blocked,
            blocked=blocked,
            reason="no panel" if blocked else "Panel EP397YR_800x480 (0x0037)",
            needs_confirmation=needed,
            entry=SimpleNamespace(name="EP397YR_800x480", panel_ic_type=panel_ic_type or 0x0037),
            panel_ic_type=panel_ic_type or 0x0037,
        )

    monkeypatch.setattr(runner_mod, "plan_migration", plan)
    monkeypatch.setattr(runner_mod, "apply_migration", lambda config, plan: config)
    monkeypatch.setattr(runner_mod.PanelDatabase, "load", classmethod(lambda cls, path=None: _DB_BUNDLED))

    async def for_release(cls: Any, manifest: Any, fetch: Any) -> Any:
        return SimpleNamespace(source=f"release {manifest.version}")

    monkeypatch.setattr(runner_mod.PanelDatabase, "for_release", classmethod(for_release))
    return seen


_DB_BUNDLED = SimpleNamespace(source="bundled")


_DBS_USED: list[str] = []


def _restart(run: SetupRun, **kw: Any) -> SetupRun:
    """Save and restore, as Home Assistant does across a restart."""
    data = run.to_json()
    json.loads(data)  # plain JSON
    return SetupRun.from_json(
        data,
        backup_sink=kw.get("sink", lambda b: None),
        manifest=MANIFEST,
        fetch_image=kw.get("fetch"),
        find_device=kw.get("find"),
        usb_ports=kw.get("usb_ports"),
    )


# ── 3.0 devices ──────────────────────────────────────────────────────────────


async def test_a_virgin_device_is_configured_checked_and_claimed() -> None:
    world = _World(claim_mode=True, fresh=True)
    run = SetupRun.start(want_key=True, backup_sink=lambda b: None, manifest=MANIFEST)

    req = await run.run_until_input(_factory(world))
    assert isinstance(req, rq.NeedConfig)  # no config on the device and no backup
    run.answer(req, _config(displays=[_display(panel_ic_type=0x0037)]))

    req = await run.run_until_input(_factory(world))
    assert isinstance(req, rq.NeedConfirmation) and req.reason == "untested_panel"
    run = _restart(run)
    run.answer(run.pending, True)

    req = await run.run_until_input(_factory(world))
    assert isinstance(req, rq.NeedConfirmation) and req.reason == "panel_ok"
    # Claim mode refuses every draw: the check is the device's own SETUP MODE screen.
    assert "config_write" in world.calls and not any(c.startswith("show:") for c in world.calls)
    assert "SETUP MODE" in req.detail and "OD123456" in req.detail
    run.answer(req, True)

    selection = await run.run_until_input(_factory(world))
    assert isinstance(selection, rq.NeedClaimSelection) and "claim_begin" not in world.calls
    run.answer(selection, True)
    req = await run.run_until_input(_factory(world))
    assert isinstance(req, rq.NeedClaimCode) and req.remaining_s == 118
    run.answer(req, "123456")

    assert await run.run_until_input(_factory(world)) is None
    assert run.finished and world.state is SecState.CLAIMED
    assert world.calls.count("claim_confirm") == 1


async def test_a_claim_code_is_confirmed_on_the_link_that_asked_for_it() -> None:
    world = _World(claim_mode=True, config=_keyed())  # GESTURE, configured
    run = SetupRun.start(want_key=True, backup_sink=lambda b: None)

    selection = await run.run_until_input(_factory(world))
    assert isinstance(selection, rq.NeedClaimSelection) and "claim_begin" not in world.calls
    run.answer(selection, True)
    req = await run.run_until_input(_factory(world))
    assert isinstance(req, rq.NeedClaimCode)
    connects = world.calls.count("connect")
    assert world.calls[-1] != "disconnect"  # held open across the request
    run.answer(req, "123456")
    await run.run_until_input(_factory(world))

    assert world.calls.index("claim_confirm") < world.calls.index("disconnect", world.calls.index("claim_begin"))
    assert world.calls.count("connect") >= connects


async def test_a_wrong_claim_code_is_asked_again() -> None:
    world = _World(claim_mode=True, config=_keyed())
    run = SetupRun.start(want_key=True, backup_sink=lambda b: None)

    selection = await run.run_until_input(_factory(world))
    assert isinstance(selection, rq.NeedClaimSelection) and "claim_begin" not in world.calls
    run.answer(selection, True)
    req = await run.run_until_input(_factory(world))
    run.answer(req, "000000")
    again = await run.run_until_input(_factory(world))

    assert isinstance(again, rq.NeedClaimCode) and again.retry
    run.answer(again, "111111")
    second = await run.run_until_input(_factory(world))
    assert isinstance(second, rq.NeedClaimCode) and second.retry
    assert "disconnect" not in world.calls[world.calls.index("claim_begin") :]
    run.answer(second, world.code)
    assert await run.run_until_input(_factory(world)) is None
    assert "claim_abort" not in world.calls and world.calls.count("claim_begin") == 1


async def test_an_open_device_asks_for_the_key_choice_then_needs_explicit_ble_selection() -> None:
    world = _World(config=_keyed())
    run = SetupRun.start(want_key=None, backup_sink=lambda b: None)

    req = await run.run_until_input(_factory(world))
    assert isinstance(req, rq.NeedKeyChoice)
    run.answer(req, True)

    req = await run.run_until_input(_factory(world))
    assert isinstance(req, rq.NeedClaimSelection) and "claim_begin" not in world.calls
    run.answer(req, True)
    resumed = _restart(run)
    assert isinstance(await resumed.run_until_input(_factory(world)), rq.NeedClaimSelection)
    assert "claim_begin" not in world.calls
    assert isinstance(await run.run_until_input(_factory(world)), rq.NeedClaimCode)
    await run.abort_claim()


async def test_claim_mode_without_a_key_is_left_and_the_device_configured() -> None:
    # The EN05 on 2026-11-18: fresh 3.0, no config, in claim mode, owner wants no key.
    world = _World(claim_mode=True, fresh=True)
    run = SetupRun.start(want_key=False, backup_sink=lambda b: None)

    req = await run.run_until_input(_factory(world))

    assert world.calls.count("use_without_key") == 1 and not world.claim_mode
    assert isinstance(req, rq.NeedConfig)  # no config, no backup: the caller supplies one


async def test_an_undecided_run_in_claim_mode_checks_the_setup_screen_and_draws_nothing() -> None:
    # The EE02 on 2026-11-26: a fresh 3.1.1 device refused the test pattern (NACK 0x70).
    world = _World(claim_mode=True, fresh=True)
    run = SetupRun.start(want_key=None, backup_sink=lambda b: None, manifest=MANIFEST)

    req = await run.run_until_input(_factory(world))
    run.answer(req, _config(displays=[_display(panel_ic_type=0x0037)]))
    req = await run.run_until_input(_factory(world))
    run.answer(req, True)  # untested panel

    req = await run.run_until_input(_factory(world))
    assert isinstance(req, rq.NeedConfirmation) and req.reason == "panel_ok"
    assert "SETUP MODE" in req.detail
    assert not any(c.startswith("show:") for c in world.calls)


async def test_a_config_the_run_wrote_is_checked_on_the_panel_also_without_a_key() -> None:
    # The E1002 on 2026-11-18: once configured, the device no longer plans a panel check itself.
    world = _World(claim_mode=True, fresh=True)
    run = SetupRun.start(want_key=False, backup_sink=lambda b: None)

    req = await run.run_until_input(_factory(world))
    assert isinstance(req, rq.NeedConfig)
    run.answer(req, _config(displays=[_display(panel_ic_type=0x0037)]))
    req = await run.run_until_input(_factory(world))
    assert isinstance(req, rq.NeedConfirmation) and req.reason == "untested_panel"
    run.answer(req, True)

    req = await run.run_until_input(_factory(world))
    assert "config_write" in world.calls
    assert isinstance(req, rq.NeedConfirmation) and req.reason == "panel_ok"
    run.answer(req, False)  # not yet: the user stops, and goes on later
    assert await run.run_until_input(_factory(world)) is None and run.stopped == "panel_ok"

    run = _restart(run)  # the owed check survives a save
    req = await run.run_until_input(_factory(world))
    assert isinstance(req, rq.NeedConfirmation) and req.reason == "panel_ok"
    run.answer(req, True)

    assert await run.run_until_input(_factory(world)) is None
    assert run.finished and world.calls.count("show:800x480") == 2


@pytest.mark.parametrize(("want_key", "ending_reads"), [(True, 1), (True, 2), (False, 0)])
async def test_hold_resumed_with_panel_check_owed_draws_after_claim_mode(
    monkeypatch: pytest.MonkeyPatch, want_key: bool, ending_reads: int
) -> None:
    world = _World(claim_mode=True, fresh=True)
    run = SetupRun.start(want_key=want_key, backup_sink=lambda b: None)
    run.answer(await run.run_until_input(_factory(world)), _config(displays=[_display(panel_ic_type=0x0037)]))
    run.answer(await run.run_until_input(_factory(world)), True)  # untested panel
    check = await run.run_until_input(_factory(world))
    assert isinstance(check, rq.NeedConfirmation) and check.reason == "panel_ok"
    assert "config_write" in world.calls
    run.answer(check, False)
    assert await run.run_until_input(_factory(world)) is None and not run.finished

    world.claim_mode, world.fresh = True, False
    gesture = _restart(run)
    check = await gesture.run_until_input(_factory(world))
    assert isinstance(check, rq.NeedConfirmation) and "SETUP MODE" in check.detail

    world.hold = True
    world.ending_reads = ending_reads
    world.calls.clear()
    sleep = AsyncMock()
    monkeypatch.setattr(runner_mod.asyncio, "sleep", sleep)
    run = _restart(run)
    request = await run.run_until_input(_factory(world))
    if want_key:
        assert isinstance(request, rq.NeedClaimSelection)
        run.answer(request, True)
        request = await run.run_until_input(_factory(world))
        assert isinstance(request, rq.NeedClaimCode)
        run.answer(request, world.code)
        if ending_reads == 2:
            with pytest.raises(SetupError, match="Resume setup"):
                await run.run_until_input(_factory(world))
            assert not run.finished and "show:800x480" not in world.calls
            run = _restart(run)
        request = await run.run_until_input(_factory(world))
        assert "claim_confirm" in world.calls
        assert world.calls.count("claim_ending") == ending_reads
        sleep.assert_awaited_once_with(1)
    else:
        assert isinstance(request, rq.NeedConfirmation) and request.reason == "quarantine"
        assert "10 minutes" in request.detail and "power-cycle" in request.detail
        assert not run.finished and "show:800x480" not in world.calls and "claim_begin" not in world.calls
        assert world.calls.count("quarantined") == 1
        run.answer(request, False)
        assert await run.run_until_input(_factory(world)) is None and not run.finished
        run = _restart(run)
        again = await run.run_until_input(_factory(world))
        assert again == request
        world.quarantined = False  # the owner power-cycles once
        run.answer(again, True)
        request = await run.run_until_input(_factory(world))
        assert world.calls.count("use_without_key") == 1 and world.state == SecState.UNCLAIMED
    action = "claim_confirm" if want_key else "use_without_key"
    assert world.calls.index(action) < world.calls.index("show:800x480")
    assert isinstance(request, rq.NeedConfirmation) and request.reason == "panel_ok"
    assert "bands" in request.detail and not run.finished
    run.answer(request, True)
    assert await run.run_until_input(_factory(world)) is None and run.finished
    assert world.calls.count("show:800x480") == 1


async def test_each_step_is_announced_before_it_runs() -> None:
    world = _World(claim_mode=True, fresh=True)
    run = SetupRun.start(want_key=False, backup_sink=lambda b: None)
    seen: list[tuple[Step, int]] = []
    run.on_step = lambda step: seen.append((step, world.calls.count("use_without_key")))

    await run.run_until_input(_factory(world))

    assert seen[0] == (Step.USE_WITHOUT_KEY, 0)  # announced, then performed
    assert [s for s, _ in seen] == [Step.USE_WITHOUT_KEY, Step.CONFIGURE_DISPLAY]


async def test_a_claimed_device_with_a_2x_key_is_rotated() -> None:
    world = _World(state=SecState.CLAIMED, key_legacy=True, config=_keyed())
    run = SetupRun.start(want_key=True, backup_sink=lambda b: None)

    assert await run.run_until_input(_factory(world)) is None
    assert run.finished and world.calls.count("rotate_key") == 1


@pytest.mark.parametrize(
    "world",
    [
        pytest.param(
            _World(state=SecState.CLAIMED, key_legacy=True, config=_keyed(), needs_migration=True), id="rotate"
        ),
        pytest.param(_World(config=_keyed(), needs_migration=True), id="claim"),
    ],
)
async def test_a_key_change_over_lan_is_refused_before_the_display_is_changed(world: _World) -> None:
    world.lan = True
    run = SetupRun.start(want_key=True, backup_sink=lambda b: None)

    with pytest.raises(SetupError, match="over Bluetooth"):
        await run.run_until_input(_factory(world))

    assert world.calls == ["connect"]


async def test_an_unclaimed_device_is_set_up_without_a_key_over_lan() -> None:
    world = _World(lan=True)
    run = SetupRun.start(want_key=False, backup_sink=lambda b: None)
    run.answer(await run.run_until_input(_factory(world)), _keyed())  # NeedConfig
    run.answer(await run.run_until_input(_factory(world)), True)  # untested_panel
    run.answer(await run.run_until_input(_factory(world)), True)  # panel_ok

    assert await run.run_until_input(_factory(world)) is None
    assert run.finished and "config_write" in world.calls


async def test_a_2x_device_to_be_claimed_is_still_backed_up_over_lan() -> None:
    world = _World(major=2, config=_keyed(), lan=True)
    backups: list[bytes] = []
    run = SetupRun.start(want_key=True, backup_sink=backups.append)

    with pytest.raises(SetupError, match="manifest"):
        await run.run_until_input(_factory(world))
    assert backups


async def test_a_locked_device_finishes_with_the_factory_reset_note() -> None:
    world = _World(state=SecState.LOCKED, config=_keyed())
    run = SetupRun.start(want_key=True, backup_sink=lambda b: None)

    assert await run.run_until_input(_factory(world)) is None
    assert run.finished and "factory_reset" in run.notes


async def test_a_declined_panel_check_stops_the_run_and_asks_again_on_resume() -> None:
    world = _World(claim_mode=True, fresh=True, config=_keyed())  # FRESH: verify, claim
    run = SetupRun.start(want_key=True, backup_sink=lambda b: None)

    req = await run.run_until_input(_factory(world))
    assert isinstance(req, rq.NeedConfirmation) and req.reason == "panel_ok"
    run.answer(req, False)

    assert await run.run_until_input(_factory(world)) is None
    assert not run.finished and run.stopped == "panel_ok"
    run = _restart(run)
    again = await run.run_until_input(_factory(world))
    assert isinstance(again, rq.NeedConfirmation) and again.reason == "panel_ok"


# ── from 2.x ─────────────────────────────────────────────────────────────────


async def test_a_2x_esp32_is_backed_up_then_asked_for_a_wired_install_and_resumed_on_3_0() -> None:
    world = _World(major=2, target=FirmwareTarget.ESP32, config=_keyed())
    sunk: list[bytes] = []
    run = SetupRun.start(want_key=False, backup_sink=sunk.append, manifest=MANIFEST)

    req = await run.run_until_input(_factory(world))
    assert isinstance(req, rq.NeedBoardChoice)  # several ESP32-S3 boards
    assert "s3-n32r8-extuart" in req.candidates
    run.answer(req, "s3-n32r8-extuart")

    req = await run.run_until_input(_factory(world))
    assert isinstance(req, rq.NeedWiredInstall)
    assert req.files == ("opendisplay-s3-n32r8-extuart-merged.bin",) and req.erases_config
    assert req.url.startswith("https://opendisplay.org/firmware/install")

    # The backup went to the sink with its key; the saved run holds none.
    assert len(sunk) == 1 and KEY.hex() in json.dumps(json.loads(sunk[0]))
    saved = run.to_json()
    assert KEY.hex() not in saved and KEY.hex().upper() not in saved

    run = _restart(run, sink=sunk.append)
    world.major, world.claim_mode, world.fresh, world.config = 3, True, True, None  # flashed, config gone
    run.answer(run.pending, None)

    req = await run.run_until_input(_factory(world))
    assert "use_without_key" in world.calls
    assert isinstance(req, rq.NeedConfirmation) and req.reason == "untested_panel"  # from the backup
    assert len(sunk) == 1  # not backed up twice


async def test_a_saved_wired_install_request_is_not_repeated_once_the_device_runs_3_0() -> None:
    world = _World(major=2, config=_keyed())
    run = SetupRun.start(want_key=False, backup_sink=lambda b: None, manifest=MANIFEST)
    run.answer(await run.run_until_input(_factory(world)), "s3-n32r8-extuart")
    assert isinstance(await run.run_until_input(_factory(world)), rq.NeedWiredInstall)

    run = _restart(run)
    world.major, world.config = 3, _keyed()  # updated meanwhile, config kept, open
    req = await run.run_until_input(_factory(world))  # the request is not answered

    assert not isinstance(req, rq.NeedWiredInstall)


async def test_a_2x_bg22_is_installed_over_bluetooth_after_the_no_rollback_confirmation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    world = _World(major=2, target=FirmwareTarget.EFR32BG22, config=_keyed(ICType.EFR32BG22))
    sent: list[tuple[int, Any]] = []

    async def fake_flash(address: str, image: bytes, *, find_device: Any = None, on_progress: Any = None) -> None:
        sent.append((len(image), address))
        world.major, world.needs_migration = 3, True  # BG22 keeps its config; it needs drive data

    monkeypatch.setattr(runner_mod, "flash_apploader", fake_flash)
    monkeypatch.setattr(runner_mod.redraw, "mark_redrawing", lambda *k, allowance: None)
    fetched: list[str] = []

    image = b"\xeb\x17\xa6\x03" + bytes(60)

    async def fetch(name: str) -> bytes:
        fetched.append(name)
        return image

    async def find(address: str) -> Any:
        return SimpleNamespace(address=address, name="OTA")

    run = SetupRun.start(
        want_key=False, backup_sink=lambda b: None, manifest=_manifest_with(image), fetch_image=fetch, find_device=find
    )
    req = await run.run_until_input(_factory(world))
    assert isinstance(req, rq.NeedConfirmation) and req.reason == "no_rollback"
    assert not sent
    run.answer(req, True)

    req = await run.run_until_input(_factory(world))
    assert fetched == ["opendisplay-bg22-ota.gbl"] and len(sent) == 1
    assert "enter_dfu" in world.calls
    # Through a proxy the AppLoader is otherwise read from the app's cached GATT table.
    assert world.calls.index("clear_gatt_cache") < world.calls.index("enter_dfu")
    assert isinstance(req, rq.NeedConfirmation) and req.reason == "untested_panel"


def _manifest_with(image: bytes, name: str = "opendisplay-bg22-ota.gbl") -> ReleaseManifest:
    """The 3.0.2 manifest with ``name`` standing for ``image`` (size and SHA-256)."""
    digest = hashlib.sha256(image).hexdigest()
    artefacts = tuple(
        dataclasses.replace(a, size=len(image), sha256=digest) if a.file == name else a for a in MANIFEST.artefacts
    )
    return dataclasses.replace(MANIFEST, artefacts=artefacts)


async def test_an_image_that_does_not_match_the_manifest_is_not_sent(monkeypatch: pytest.MonkeyPatch) -> None:
    world = _World(major=2, target=FirmwareTarget.EFR32BG22, config=_keyed(ICType.EFR32BG22))
    sent: list[bytes] = []

    async def fake_flash(address: str, image: bytes, *, find_device: Any = None, on_progress: Any = None) -> None:
        sent.append(image)

    async def fetch(name: str) -> bytes:
        return b"not the release"

    async def find(address: str) -> Any:
        return SimpleNamespace(address=address)

    monkeypatch.setattr(runner_mod, "flash_apploader", fake_flash)
    run = SetupRun.start(
        want_key=False, backup_sink=lambda b: None, manifest=MANIFEST, fetch_image=fetch, find_device=find
    )
    run.answer(await run.run_until_input(_factory(world)), True)  # no_rollback

    with pytest.raises(SetupError, match="SHA-256"):
        await run.run_until_input(_factory(world))
    assert not sent and "enter_dfu" not in world.calls


async def test_a_2x_device_without_a_manifest_is_an_error() -> None:
    world = _World(major=2, config=_keyed())
    run = SetupRun.start(want_key=False, backup_sink=lambda b: None)

    with pytest.raises(SetupError, match="manifest"):
        await run.run_until_input(_factory(world))


@pytest.mark.parametrize("lan", [False, True], ids=["bluetooth", "lan"])
async def test_a_claimed_device_that_lost_its_config_is_configured_from_the_backup_without_its_0x27(lan: bool) -> None:
    world = _World(state=SecState.CLAIMED, config=None, lan=lan)
    run = SetupRun.start(want_key=True, backup_sink=lambda b: None)
    run.answer(await run.run_until_input(_factory(world)), _keyed())  # NeedConfig
    run.answer(await run.run_until_input(_factory(world)), True)  # untested_panel

    await run.run_until_input(_factory(world))

    assert world.config is not None and world.config.security_config is None  # the device keeps its key


async def test_a_panel_the_database_cannot_place_is_asked_for(_migration: list[Any]) -> None:
    world = _World(config=_config(displays=[]), needs_migration=True)
    run = SetupRun.start(want_key=False, backup_sink=lambda b: None)

    req = await run.run_until_input(_factory(world))
    assert isinstance(req, rq.NeedPanelChoice) and req.reason == "no panel"
    run.answer(req, 0x0037)
    await run.run_until_input(_factory(world))

    assert _migration[-1] == 0x0037


async def test_a_step_the_device_never_takes_is_an_error_not_a_loop() -> None:
    world = _World(claim_mode=True, fresh=True, config=_keyed())

    async def ignored() -> None:
        world.calls.append("use_without_key")  # claim mode stays on

    run = SetupRun.start(want_key=False, backup_sink=lambda b: None)

    @asynccontextmanager
    async def open_device() -> AsyncIterator[_Dev]:
        dev = _Dev(world)
        dev.security.use_without_key = ignored
        yield dev

    with pytest.raises(SetupError, match="use_without_key"):
        await run.run_until_input(open_device)
    assert world.calls.count("use_without_key") == 2


async def test_a_2x_nrf54_is_installed_over_smp(monkeypatch: pytest.MonkeyPatch) -> None:
    from opendisplay.firmware import smp  # pylint: disable=import-outside-toplevel

    world = _World(major=1, target=FirmwareTarget.NRF54, config=_keyed(ic_type=0xFF))
    image = bytes.fromhex("3db8f396") + bytes(60)
    done: list[str] = []

    @asynccontextmanager
    async def session(ble_device: Any, **kw: Any) -> AsyncIterator[str]:
        done.append(f"session:{ble_device.address}")
        yield "client"

    async def upload(client: Any, data: bytes, **kw: Any) -> None:
        done.append(f"upload:{len(data)}")

    async def test_and_reset(client: Any) -> bytes:
        done.append("test_and_reset")
        world.major = 3
        return b""

    monkeypatch.setattr(smp, "session", session)
    monkeypatch.setattr(smp, "upload", upload)
    monkeypatch.setattr(smp, "test_and_reset", test_and_reset)
    monkeypatch.setattr(runner_mod.redraw, "mark_redrawing", lambda *k, allowance: None)

    async def fetch(name: str) -> bytes:
        return image

    async def find(address: str) -> Any:
        return SimpleNamespace(address=address)

    name = "opendisplay-xiao_nrf54l15-ota.bin"
    run = SetupRun.start(
        want_key=False,
        backup_sink=lambda b: None,
        manifest=_manifest_with(image, name),
        fetch_image=fetch,
        find_device=find,
    )
    req = await run.run_until_input(_factory(world))
    assert isinstance(req, rq.NeedBoardChoice)  # an unknown chip: every board is offered
    run.answer(req, "xiao_nrf54l15")
    await run.run_until_input(_factory(world))

    assert done == ["session:AA:BB:CC:DD:EE:FF", f"upload:{len(image)}", "test_and_reset"]
    assert "enter_dfu" not in world.calls  # 1.1.x serves SMP in its app


async def test_the_manifest_may_be_fetched_only_when_a_2x_device_needs_it() -> None:
    asked: list[str] = []

    async def manifest() -> ReleaseManifest:
        asked.append("manifest")
        return MANIFEST

    open_device = _World(config=_keyed())  # 3.0, open, configured: nothing to install
    run = SetupRun.start(want_key=False, backup_sink=lambda b: None, manifest=manifest)
    assert await run.run_until_input(_factory(open_device)) is None
    assert asked == []

    legacy = _World(major=2, config=_keyed())
    run = SetupRun.start(want_key=False, backup_sink=lambda b: None, manifest=manifest)
    assert isinstance(await run.run_until_input(_factory(legacy)), rq.NeedBoardChoice)
    assert isinstance(await run.run_until_input(_factory(legacy)), rq.NeedBoardChoice)
    assert asked == ["manifest"]  # once


@pytest.mark.parametrize("scheme", list(ColorScheme))
def test_panel_pattern_has_a_band_per_ink_of_the_scheme(scheme: ColorScheme) -> None:
    """Every scheme, the split ones included, gets one solid band per ink of its palette."""
    from opendisplay.display_palettes import IDEAL_PALETTE_FILES, load_palette_file

    inks = load_palette_file(IDEAL_PALETTE_FILES[scheme]).entries
    image, names = runner_mod.panel_pattern(1200, 1600, int(scheme))
    assert names == tuple(e.name for e in inks)
    step = 1200 // len(inks)
    for i, ink in enumerate(inks):
        assert image.getpixel((i * step + step // 2, 800)) == ink.nominal


def test_panel_pattern_of_a_split_scheme_shows_all_six_inks() -> None:
    """BWGBRY_SPLIT once fell back to black and white (EE02, 2026-11-26)."""
    _, names = runner_mod.panel_pattern(1200, 1600, int(ColorScheme.BWGBRY_SPLIT))
    assert set(names) == {"black", "white", "yellow", "red", "blue", "green"}


def test_panel_pattern_of_an_unknown_scheme_is_black_and_white() -> None:
    _, names = runner_mod.panel_pattern(400, 300, None)
    assert names == ("black", "white")
    _, names = runner_mod.panel_pattern(400, 300, 99)
    assert names == ("black", "white")


async def test_the_drive_data_comes_from_the_release_when_the_run_can_fetch_it() -> None:
    world = _World(claim_mode=True, fresh=True)

    async def fetch(name: str) -> bytes:
        return b""

    _DBS_USED.clear()
    run = SetupRun.start(want_key=False, backup_sink=lambda b: None, manifest=MANIFEST, fetch_image=fetch)
    req = await run.run_until_input(_factory(world))
    run.answer(req, _config(displays=[_display(panel_ic_type=0x0037)]))
    await run.run_until_input(_factory(world))
    assert _DBS_USED and set(_DBS_USED) == {f"release {MANIFEST.version}"}


async def test_without_a_fetcher_the_bundled_drive_data_is_used() -> None:
    world = _World(claim_mode=True, fresh=True)
    _DBS_USED.clear()
    run = SetupRun.start(want_key=False, backup_sink=lambda b: None, manifest=MANIFEST)
    req = await run.run_until_input(_factory(world))
    run.answer(req, _config(displays=[_display(panel_ic_type=0x0037)]))
    await run.run_until_input(_factory(world))
    assert _DBS_USED and set(_DBS_USED) == {"bundled"}


async def test_a_manifest_that_cannot_be_read_leaves_the_bundled_drive_data() -> None:
    world = _World(claim_mode=True, fresh=True)

    async def manifest() -> ReleaseManifest:
        raise OSError("offline")

    async def fetch(name: str) -> bytes:
        raise AssertionError("nothing to fetch without a manifest")

    _DBS_USED.clear()
    run = SetupRun.start(want_key=False, backup_sink=lambda b: None, manifest=manifest, fetch_image=fetch)
    req = await run.run_until_input(_factory(world))
    run.answer(req, _config(displays=[_display(panel_ic_type=0x0037)]))
    await run.run_until_input(_factory(world))
    assert _DBS_USED and set(_DBS_USED) == {"bundled"}


# ── a 2.x nRF52840 over USB ──────────────────────────────────────────────────


USB_FILES = ("opendisplay-xiao_nrf52840-usb-1-sd-erase.zip", "opendisplay-xiao_nrf52840-usb-2-install.zip")
USB_PACKAGES = {USB_FILES[0]: b"sd-erase" * 8, USB_FILES[1]: b"install" * 16}
USB_PORT = "/dev/cu.usbmodem1201"


def _usb_manifest() -> ReleaseManifest:
    """The 3.0.2 manifest with the two nRF52840 USB packages standing for ``USB_PACKAGES``."""
    artefacts = tuple(
        dataclasses.replace(a, size=len(USB_PACKAGES[a.file]), sha256=hashlib.sha256(USB_PACKAGES[a.file]).hexdigest())
        if a.file in USB_PACKAGES
        else a
        for a in MANIFEST.artefacts
    )
    return dataclasses.replace(MANIFEST, artefacts=artefacts)


class _UsbPorts:
    async def list_ports(self) -> list[Any]:
        from opendisplay.firmware.usb_install import UsbPort  # pylint: disable=import-outside-toplevel

        return [
            UsbPort(device="/dev/cu.Bluetooth-Incoming-Port", vid=None, pid=None, serial_number=None),
            UsbPort(device=USB_PORT, vid=0x2886, pid=0x8045, serial_number="EE2162053AAD4FCE"),
        ]

    async def open(self, device: str, baudrate: int) -> Any:
        raise AssertionError("the runner opens no port itself")


def _nrf52840_world() -> _World:
    return _World(major=2, target=FirmwareTarget.NRF52840, config=_keyed(ic_type=ICType.NRF52840))


def _usb_run(**kw: Any) -> SetupRun:
    async def fetch(name: str) -> bytes:
        return USB_PACKAGES[name]

    return SetupRun.start(
        want_key=False,
        backup_sink=lambda b: None,
        manifest=_usb_manifest(),
        fetch_image=fetch,
        usb_ports=kw.get("usb_ports", _UsbPorts()),
    )


def _script_install(monkeypatch: pytest.MonkeyPatch, world: _World, error: Exception | None = None) -> list[Any]:
    installed: list[Any] = []

    async def install_over_usb(ports: Any, *, port: str, packages: list[bytes], **kw: Any) -> str:
        world.calls.append("usb_install")
        if error is not None:
            raise error
        installed.append((port, list(packages)))
        if kw.get("on_progress") is not None:
            for percent in (10.0, 55.0, 100.0):
                kw["on_progress"](percent)
        world.major, world.claim_mode, world.fresh, world.config = 3, True, True, None  # erased
        return port

    monkeypatch.setattr(runner_mod, "install_over_usb", install_over_usb)
    monkeypatch.setattr(runner_mod.redraw, "mark_redrawing", lambda *k, allowance: None)
    return installed


async def test_a_2x_nrf52840_is_asked_for_its_usb_port_then_installed_over_usb(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    world = _nrf52840_world()
    installed = _script_install(monkeypatch, world)
    run = _usb_run()

    req = await run.run_until_input(_factory(world))
    assert isinstance(req, rq.NeedUsbPort)
    assert req.board == "xiao_nrf52840" and req.erases_config
    assert req.candidates == (USB_PORT,)  # only ports with a USB serial number to follow
    run.answer(req, USB_PORT)

    req = await run.run_until_input(_factory(world))

    assert installed == [(USB_PORT, [USB_PACKAGES[USB_FILES[0]], USB_PACKAGES[USB_FILES[1]]])]
    usb = world.calls.index("usb_install")
    assert world.calls[usb - 1] == "disconnect"  # the Bluetooth link is closed before the board resets
    assert "use_without_key" in world.calls  # and the run went on, on 3.0
    assert not isinstance(req, rq.NeedUsbPort | rq.NeedWiredInstall)


async def test_declining_the_usb_port_asks_for_the_wired_install(monkeypatch: pytest.MonkeyPatch) -> None:
    world = _nrf52840_world()
    _script_install(monkeypatch, world)
    run = _usb_run()

    run.answer(await run.run_until_input(_factory(world)), None)
    req = await run.run_until_input(_factory(world))

    assert isinstance(req, rq.NeedWiredInstall)
    assert req.files == USB_FILES and req.protocol == "adafruit-serial-dfu"
    assert "usb_install" not in world.calls


async def test_without_usb_ports_a_2x_nrf52840_gets_the_wired_install_request(monkeypatch: pytest.MonkeyPatch) -> None:
    world = _nrf52840_world()
    _script_install(monkeypatch, world)
    run = SetupRun.start(want_key=False, backup_sink=lambda b: None, manifest=_usb_manifest())

    assert isinstance(await run.run_until_input(_factory(world)), rq.NeedWiredInstall)


async def test_a_chosen_usb_port_survives_a_restart(monkeypatch: pytest.MonkeyPatch) -> None:
    world = _nrf52840_world()
    installed = _script_install(monkeypatch, world)
    run = _usb_run()
    run.answer(await run.run_until_input(_factory(world)), USB_PORT)

    async def fetch(name: str) -> bytes:
        return USB_PACKAGES[name]

    data = run.to_json()
    run = SetupRun.from_json(
        data, backup_sink=lambda b: None, manifest=_usb_manifest(), fetch_image=fetch, usb_ports=_UsbPorts()
    )
    await run.run_until_input(_factory(world))

    assert [port for port, _ in installed] == [USB_PORT]


async def test_a_failed_usb_install_is_a_setup_error_and_asks_for_the_port_again(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from opendisplay.firmware.usb_install import UsbInstallError  # pylint: disable=import-outside-toplevel

    world = _nrf52840_world()
    _script_install(monkeypatch, world, error=UsbInstallError("Timed out after 90 s waiting for the bootloader"))
    run = _usb_run()
    run.answer(await run.run_until_input(_factory(world)), USB_PORT)

    with pytest.raises(SetupError, match="USB install did not finish: Timed out"):
        await run.run_until_input(_factory(world))
    assert isinstance(await run.run_until_input(_factory(world)), rq.NeedUsbPort)


def test_the_usb_port_request_saves_as_json() -> None:
    request = rq.NeedUsbPort(board="xiao_nrf52840", candidates=(USB_PORT,), erases_config=True)
    assert rq.from_dict(json.loads(json.dumps(rq.to_dict(request)))) == request


async def test_the_usb_install_progress_reaches_on_progress(monkeypatch: pytest.MonkeyPatch) -> None:
    world = _nrf52840_world()
    _script_install(monkeypatch, world)
    run = _usb_run()
    seen: list[float] = []
    run.on_progress = seen.append
    run.answer(await run.run_until_input(_factory(world)), USB_PORT)

    await run.run_until_input(_factory(world))

    assert seen == [10.0, 55.0, 100.0]


# ── the install-time config: the backup burned into a USB install ────────────


NRF_AREA_OFFSET, NRF_IMAGE_BASE = 0x7B000, 0x1000


def _step2_zip(image: bytes = b"\x5a" * 4096) -> bytes:
    """A step-2 package as adafruit-nrfutil makes it: dfu 0.5, one SoftDevice id."""
    import io  # pylint: disable=import-outside-toplevel
    import struct  # pylint: disable=import-outside-toplevel
    import zipfile  # pylint: disable=import-outside-toplevel

    from opendisplay.firmware.install_config import _crc16  # pylint: disable=import-outside-toplevel

    crc = _crc16(image)
    manifest = {
        "manifest": {
            "application": {"bin_file": "a.bin", "dat_file": "a.dat", "init_packet_data": {"firmware_crc16": crc}}
        }
    }
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w") as z:
        z.writestr("manifest.json", json.dumps(manifest))
        z.writestr("a.bin", image)
        z.writestr("a.dat", struct.pack("<HHIHHH", 0x52, 0xFFFF, 0xFFFFFFFF, 1, 0xFFFE, crc))
    return out.getvalue()


STEP2 = _step2_zip()


def _area_manifest(*, area: bool = True) -> ReleaseManifest:
    """The USB manifest with a real step-2 package and, if ``area``, the factory-config area."""
    from opendisplay.firmware.releases import FactoryConfigArea  # pylint: disable=import-outside-toplevel

    packages = {USB_FILES[0]: USB_PACKAGES[USB_FILES[0]], USB_FILES[1]: STEP2}
    artefacts = tuple(
        dataclasses.replace(a, size=len(packages[a.file]), sha256=hashlib.sha256(packages[a.file]).hexdigest())
        if a.file in packages
        else a
        for a in MANIFEST.artefacts
    )
    boards = tuple(
        dataclasses.replace(
            b, usb_install_factory_config=FactoryConfigArea(NRF_AREA_OFFSET, 8192, NRF_IMAGE_BASE) if area else None
        )
        if b.board == "xiao_nrf52840"
        else b
        for b in MANIFEST.boards
    )
    return dataclasses.replace(MANIFEST, artefacts=artefacts, boards=boards)


def _burned_config(package: bytes) -> GlobalConfig | None:
    """What the firmware's first boot imports from a step-2 package: the record's config, or None."""
    import io  # pylint: disable=import-outside-toplevel
    import struct  # pylint: disable=import-outside-toplevel
    import zipfile  # pylint: disable=import-outside-toplevel

    from opendisplay.firmware.install_config import FACTORY_CONFIG_MAGIC  # pylint: disable=import-outside-toplevel
    from opendisplay.protocol.config_parser import parse_config_response  # pylint: disable=import-outside-toplevel

    with zipfile.ZipFile(io.BytesIO(package)) as z:
        image = z.read("a.bin")
    record = image[NRF_AREA_OFFSET - NRF_IMAGE_BASE :]
    if len(record) < 8 or struct.unpack("<I", record[:4])[0] != FACTORY_CONFIG_MAGIC:
        return None
    length = struct.unpack("<I", record[4:8])[0]
    return parse_config_response(record[8 : 8 + length])


def _script_firmware_install(monkeypatch: pytest.MonkeyPatch, world: _World) -> list[list[bytes]]:
    """install_over_usb as the firmware behaves: a record in the last package is imported on first
    boot (configured, no claim mode); without one the display comes up empty in claim mode."""
    installed: list[list[bytes]] = []

    async def install_over_usb(ports: Any, *, port: str, packages: list[bytes], **kw: Any) -> str:
        world.calls.append("usb_install")
        installed.append(list(packages))
        burned = _burned_config(packages[-1])
        world.major = 3
        if burned is not None:
            world.config, world.claim_mode, world.fresh = burned, False, False
        else:
            world.config, world.claim_mode, world.fresh = None, True, True
        return port

    def plan_move(config: Any, db: Any, **kw: Any) -> Any:
        world.calls.append(f"plan_move:{kw['firmware']['major']}.{kw['firmware']['minor']}")
        return SimpleNamespace(
            needed=False, blocked=False, needs_confirmation=world.untested, reason="", panel_ic_type=0x37
        )

    monkeypatch.setattr(runner_mod, "install_over_usb", install_over_usb)
    monkeypatch.setattr(runner_mod, "plan_move", plan_move)
    monkeypatch.setattr(runner_mod.redraw, "mark_redrawing", lambda *k, allowance: None)
    return installed


def _area_run(*, want_key: bool | None = False, area: bool = True) -> SetupRun:
    packages = {USB_FILES[0]: USB_PACKAGES[USB_FILES[0]], USB_FILES[1]: STEP2}

    async def fetch(name: str) -> bytes:
        return packages[name]

    return SetupRun.start(
        want_key=want_key,
        backup_sink=lambda b: None,
        manifest=_area_manifest(area=area),
        fetch_image=fetch,
        usb_ports=_UsbPorts(),
    )


async def _to_install(run: SetupRun, world: _World) -> rq.Request | None:
    req = await run.run_until_input(_factory(world))
    assert isinstance(req, rq.NeedUsbPort)
    run.answer(req, USB_PORT)
    return await run.run_until_input(_factory(world))


async def test_the_backup_rides_in_the_usb_install_and_the_display_starts_configured(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    world = _nrf52840_world()
    world.untested = False
    installed = _script_firmware_install(monkeypatch, world)

    req = await _to_install(_area_run(), world)

    burned = _burned_config(installed[0][-1])
    assert burned is not None
    assert burned.security_config is None or not any(burned.security_config.encryption_key)  # no secret
    assert "plan_move:3.0" in world.calls  # planned for the release's firmware (manifest 3.0.2)
    # Configured and out of claim mode by the install itself: nothing left to write or leave.
    assert "config_write" not in world.calls and "use_without_key" not in world.calls
    assert isinstance(req, rq.NeedConfirmation) and req.reason == "panel_ok"  # the run still checks it


async def test_the_usb_install_warns_once_when_embedding_excess_flash_records(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    world = _nrf52840_world()
    assert world.config is not None
    records = [FlashConfig.from_bytes(bytes([i, 0, 0, 1, 5, 6, 7, 0xFF]) + bytes(24)) for i in range(3)]
    world.config.flash_configs = records
    installed = _script_firmware_install(monkeypatch, world)

    await _to_install(_area_run(), world)

    burned = _burned_config(installed[0][-1])
    assert burned is not None
    assert burned.flash_configs == records
    warnings = [record.message for record in caplog.records if record.name == "opendisplay.device.config_write"]
    assert len(warnings) == 1
    assert "3 flash and SD card records (maximum 2)" in warnings[0]


async def test_the_usb_install_does_not_warn_about_flash_when_embedding_fails(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    world = _nrf52840_world()
    assert world.config is not None
    world.config.flash_configs = [
        FlashConfig.from_bytes(bytes([i, 0, 0, 1, 5, 6, 7, 0xFF]) + bytes(24)) for i in range(3)
    ]
    _script_firmware_install(monkeypatch, world)

    def fail_to_embed(_config: GlobalConfig, _size: int) -> bytes:
        raise ValueError("The config does not fit the factory config area")

    monkeypatch.setattr(runner_mod, "factory_config_record", fail_to_embed)

    await _to_install(_area_run(), world)

    assert any("it is written afterwards" in message for message in caplog.messages)
    assert all(record.name != "opendisplay.device.config_write" for record in caplog.records)


async def test_a_display_to_be_claimed_is_installed_without_its_config(monkeypatch: pytest.MonkeyPatch) -> None:
    """The setup flow configures over BLE before explicit selection."""
    world = _nrf52840_world()
    world.untested = False
    installed = _script_firmware_install(monkeypatch, world)

    await _to_install(_area_run(want_key=True), world)

    assert installed[0][-1] == STEP2


async def test_untested_drive_data_is_not_burned_in_unasked(monkeypatch: pytest.MonkeyPatch) -> None:
    """The Bluetooth configure step asks first; the install does not decide for the user."""
    world = _nrf52840_world()
    world.untested = True
    installed = _script_firmware_install(monkeypatch, world)

    req = await _to_install(_area_run(), world)

    assert installed[0][-1] == STEP2
    assert isinstance(req, rq.NeedConfirmation) and req.reason == "untested_panel"


async def test_a_release_without_an_area_installs_as_before(monkeypatch: pytest.MonkeyPatch) -> None:
    world = _nrf52840_world()
    world.untested = False
    installed = _script_firmware_install(monkeypatch, world)

    await _to_install(_area_run(area=False), world)

    assert installed[0][-1] == STEP2
    assert "use_without_key" in world.calls  # came up in claim mode, as a plain install does


async def test_uncertain_claim_closes_setup_link(monkeypatch) -> None:
    world = _World(claim_mode=True, config=_keyed())
    run = SetupRun.start(want_key=True, backup_sink=lambda b: None)
    factory = _factory(world)
    run.answer(await run.run_until_input(factory), True)
    run.answer(await run.run_until_input(factory), world.code)
    from opendisplay.sec2.claim import OwnershipUnconfirmed

    async def pending(flow, code):
        assert code == world.code
        raise OwnershipUnconfirmed()

    monkeypatch.setattr(_Flow, "submit", pending)
    with pytest.raises(OwnershipUnconfirmed):
        await run.run_until_input(factory)
    assert world.calls.count("claim_begin") == 1
    assert "claim_abort" in world.calls


async def test_owner_verified_after_selection_skips_code() -> None:
    world = _World(claim_mode=True, config=_keyed())
    run = SetupRun.start(want_key=True, backup_sink=lambda b: None)
    selection = await run.run_until_input(_factory(world))
    assert isinstance(selection, rq.NeedClaimSelection)
    run.answer(selection, True)
    world.state = SecState.CLAIMED
    world.claim_mode = False
    assert await run.run_until_input(_factory(world)) is None
    assert run.finished and "claim_begin" not in world.calls
