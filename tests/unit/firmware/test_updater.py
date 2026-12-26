"""``update()``: the six steps around a transfer, driven with fake transfers and a scripted device."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from opendisplay import cli, cli_setup, redraw
from opendisplay.exceptions import BLEConnectionError, ClaimFirstError, ClaimModeError, OpenDisplayError, OTAError
from opendisplay.firmware import UpdateOutcome, UpdateRefusedError, smp, update, updater
from opendisplay.models.enums import ICType
from opendisplay.models.ident import FirmwareTarget
from opendisplay.models.permissions import OPEN
from opendisplay.sec2.wire import SecState

ADDRESS = "AA:BB:CC:DD:EE:FF"
ESP32_S3_IMAGE = b"\xe9" + bytes(11) + (9).to_bytes(2, "little") + bytes(200)
ESP32_C3_IMAGE = b"\xe9" + bytes(11) + (5).to_bytes(2, "little") + bytes(200)
MCUBOOT_IMAGE = bytes.fromhex("3db8f396") + bytes(200)
GBL_IMAGE = bytes.fromhex("eb17a603") + bytes(200)
OLD, NEW = b"\x0a" * 32, b"\x0b" * 32


def _fw(version: str) -> dict[str, Any]:
    """``"3.0.0"``, or ``"3.0.0+abc"`` for a build with that commit."""
    number, _, sha = version.partition("+")
    major, minor, patch = (int(p) for p in number.split("."))
    return {"major": major, "minor": minor, "patch": patch, "sha": sha}


class _Legacy:
    def __init__(self, calls: list[str]) -> None:
        self.calls = calls
        self.mac_address = ADDRESS
        self._ble_device = None
        self._device_name = None
        self.clear_error: Exception | None = None

    async def trigger_dfu_bootloader(self) -> None:
        self.calls.append("enter_dfu")

    async def clear_gatt_cache(self) -> bool:
        self.calls.append("clear_gatt_cache")
        if self.clear_error is not None:
            raise self.clear_error
        return True

    async def read_ident(self) -> None:
        self.calls.append("read_ident")

    def _redraw_keys(self) -> tuple[str, ...]:
        return (ADDRESS,)


class _Config:
    """Stands in for ``Device.config``: the cached config, and writes of it."""

    def __init__(self, calls: list[str], cached: Any) -> None:
        self.calls = calls
        self.cached = cached
        self.written: list[Any] = []
        self.write_error: Exception | None = None

    async def write(self, config: Any) -> None:
        self.calls.append("write_config")
        if self.write_error is not None:
            raise self.write_error
        self.written.append(config)
        self.cached = config


class _Device:
    """Stands in for ``Device``: a profile, a security state, and a scripted reconnect."""

    def __init__(
        self,
        *,
        target: FirmwareTarget | int = FirmwareTarget.ESP32,
        version: str = "3.0.1",
        state: SecState = SecState.UNCLAIMED,
        claim_mode: bool = False,
        ic_type: int = ICType.ESP32_S3,
        versions_after: list[str] | None = None,
        reconnect_fails: bool = False,
        needs_migration_after: bool = False,
        reconnect_error: Exception | None = None,
        claim_mode_after: bool = False,
    ) -> None:
        self.calls: list[str] = []
        self.legacy = _Legacy(self.calls)
        self.profile = SimpleNamespace(target=target, firmware=_fw(version), permissions=OPEN, needs_migration=False)
        self._needs_migration_after = needs_migration_after
        self._reconnect_error = reconnect_error
        self.security = SimpleNamespace(status=SimpleNamespace(state=state, claim_mode=claim_mode))
        self.config = _Config(self.calls, SimpleNamespace(system=SimpleNamespace(ic_type=ic_type), displays=[]))
        self._versions_after = list(versions_after or [])
        self._reconnect_fails = reconnect_fails
        self._claim_mode_after = claim_mode_after
        self.connected = True

    async def __aenter__(self) -> _Device:
        self.calls.append("connect")
        if self._reconnect_fails:
            raise BLEConnectionError("not found")
        if self._reconnect_error is not None:
            raise self._reconnect_error
        if self._versions_after:
            self.profile = SimpleNamespace(
                target=self.profile.target,
                firmware=_fw(self._versions_after.pop(0)),
                permissions=OPEN,
                needs_migration=self._needs_migration_after,
            )
        self.security.status.claim_mode |= self._claim_mode_after
        self.connected = True
        return self

    async def __aexit__(self, *exc: object) -> None:
        self.calls.append("disconnect")
        self.connected = False


def _slot(slot: int, version: str, hash_: bytes, *, active: bool, confirmed: bool) -> Any:
    return SimpleNamespace(slot=slot, version=version, hash=hash_, active=active, confirmed=confirmed, pending=False)


class _Smp:
    """Scripts the SMP functions ``update()`` calls: slot lists per session, an upload, a reset."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, device: _Device, states: list[list[Any]]) -> None:
        self.calls = device.calls
        self.states = states
        self.upload_errors: list[Exception] = []
        self.starts: list[int] = []
        self.reset_errors: list[Exception] = []
        self.session_errors: list[Exception] = []

        @asynccontextmanager
        async def session(ble_device: Any, *, burst_writes: int | None = None) -> AsyncIterator[str]:
            self.calls.append(f"smp_session:{ble_device.name}" + (f":burst{burst_writes}" if burst_writes else ""))
            if self.session_errors:
                raise self.session_errors.pop(0)
            yield "client"

        async def image_states(client: Any) -> list[Any]:
            return self.states.pop(0)

        async def upload(client: Any, image: bytes, *, start: int = 0, on_progress: Any = None) -> None:
            self.calls.append("upload")
            self.starts.append(start)
            if self.upload_errors:
                raise self.upload_errors.pop(0)
            if on_progress is not None:
                on_progress(len(image), len(image))

        async def test_and_reset(client: Any) -> bytes:
            self.calls.append("test_and_reset")
            if self.reset_errors:
                raise self.reset_errors.pop(0)
            return NEW

        monkeypatch.setattr(smp, "session", session)
        monkeypatch.setattr(smp, "image_states", image_states)
        monkeypatch.setattr(smp, "upload", upload)
        monkeypatch.setattr(smp, "test_and_reset", test_and_reset)


async def _find_app(address: str) -> Any:
    return SimpleNamespace(name="OD4064C9", address=address)


def _before() -> list[Any]:
    return [_slot(0, "3.0.1", OLD, active=True, confirmed=True)]


# ── SMP: ESP32, nRF52840, nRF54 ──────────────────────────────────────────────


async def test_an_unclaimed_esp32_is_updated_confirmed_and_left_connected(monkeypatch: pytest.MonkeyPatch) -> None:
    device = _Device()
    after = [_slot(0, "3.0.2", NEW, active=True, confirmed=True), _slot(1, "3.0.1", OLD, active=False, confirmed=True)]
    _Smp(monkeypatch, device, [_before(), after])
    progress: list[tuple[int, int]] = []

    result = await update(
        device, ESP32_S3_IMAGE, find_device=_find_app, on_progress=lambda d, t: progress.append((d, t))
    )  # type: ignore[arg-type]

    assert result.outcome is UpdateOutcome.UPDATED
    assert (result.version_before, result.version_after) == ("3.0.1", "3.0.2")
    assert device.calls == [
        "disconnect",  # one central holds one link to a display: SMP gets its own
        "smp_session:OD4064C9",
        "upload",
        "test_and_reset",
        "connect",
        "read_ident",  # step 5: the first command confirms the new image
        "disconnect",
        "smp_session:OD4064C9",
        "connect",
    ]
    assert "enter_dfu" not in device.calls  # unclaimed, normal mode: nothing to unlock
    assert progress == [(len(ESP32_S3_IMAGE), len(ESP32_S3_IMAGE))]
    assert device.connected


async def test_the_reboot_is_noted_as_a_redraw_so_the_reconnect_waits(monkeypatch: pytest.MonkeyPatch) -> None:
    # The display was not seen for 1.5-2 min after the reset on the E1002 (reboot + Spectra redraw).
    device = _Device()
    after = [_slot(0, "3.0.2", NEW, active=True, confirmed=True)]
    _Smp(monkeypatch, device, [_before(), after])
    noted: list[tuple[tuple[str | None, ...], float]] = []
    monkeypatch.setattr(redraw, "mark_redrawing", lambda *k, allowance: noted.append((k, allowance)))

    await update(device, ESP32_S3_IMAGE, find_device=_find_app)  # type: ignore[arg-type]

    assert noted and noted[0][0] == (ADDRESS,) and noted[0][1] >= 180


async def test_a_claimed_device_is_unlocked_with_a_sealed_enter_dfu_first(monkeypatch: pytest.MonkeyPatch) -> None:
    device = _Device(state=SecState.CLAIMED)
    _Smp(monkeypatch, device, [_before(), [_slot(0, "3.0.2", NEW, active=True, confirmed=True)]])

    await update(device, ESP32_S3_IMAGE, find_device=_find_app)  # type: ignore[arg-type]

    assert device.calls[:2] == ["enter_dfu", "disconnect"]  # sent on the open (sealed) session


async def test_a_claimed_device_is_unlocked_again_after_the_reboot_to_read_its_slots(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The reboot ends the unlock: a claimed ESP32 then answers SMP with rc 11 (denied), a claimed
    # nRF hides the SMP service (od_smp.cpp s_unlocked, od_smp_lock.h).
    device = _Device(state=SecState.CLAIMED)
    _Smp(monkeypatch, device, [_before(), [_slot(0, "3.0.2", NEW, active=True, confirmed=True)]])

    result = await update(device, ESP32_S3_IMAGE, find_device=_find_app)  # type: ignore[arg-type]

    assert result.outcome is UpdateOutcome.UPDATED
    after_reboot = device.calls[device.calls.index("read_ident") :]
    assert after_reboot[:3] == ["read_ident", "enter_dfu", "disconnect"]  # confirm, then unlock


async def test_a_claimed_nrf_clears_the_gatt_cache_before_each_unlock(monkeypatch: pytest.MonkeyPatch) -> None:
    # A claimed nRF hides SMP on every link but the one after ENTER_DFU (od_smp_lock.h), so a
    # cached service table has no SMP. Cleared on the unlock link, the next link discovers the
    # table while SMP is shown (Home_Assistant_Integration#196).
    device = _Device(target=FirmwareTarget.NRF52840, version="3.3.1", state=SecState.CLAIMED, ic_type=0)
    _Smp(monkeypatch, device, [_before(), [_slot(0, "3.3.2", NEW, active=True, confirmed=True)]])

    result = await update(device, MCUBOOT_IMAGE, find_device=_find_app)  # type: ignore[arg-type]

    assert result.outcome is UpdateOutcome.UPDATED
    unlocks = [i for i, call in enumerate(device.calls) if call == "enter_dfu"]
    assert len(unlocks) == 2  # the transfer, then the slot check after the reboot
    assert all(device.calls[i - 1] == "clear_gatt_cache" for i in unlocks)


async def test_a_failing_cache_clear_does_not_stop_the_nrf_unlock(monkeypatch: pytest.MonkeyPatch) -> None:
    from opendisplay.device.api import FirmwareView

    device = _Device(target=FirmwareTarget.NRF52840, version="3.3.1", state=SecState.CLAIMED, ic_type=0)
    device.legacy.clear_error = OpenDisplayError("not connected")

    await FirmwareView(device).enable_ota()  # type: ignore[arg-type]

    assert device.calls == ["clear_gatt_cache", "enter_dfu"]


async def test_a_claimed_nrf_is_unlocked_again_before_resuming_a_stalled_upload(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    device = _Device(target=FirmwareTarget.NRF52840, version="3.3.1", state=SecState.CLAIMED, ic_type=0)
    fake = _Smp(monkeypatch, device, [_before(), [_slot(0, "3.3.2", NEW, active=True, confirmed=True)]])
    fake.upload_errors = [smp.SmpStallError("Upload stopped at 1000 of 2000 bytes: link lost", 1000)]

    result = await update(device, MCUBOOT_IMAGE, find_device=_find_app)  # type: ignore[arg-type]

    assert result.outcome is UpdateOutcome.UPDATED
    first_upload = device.calls.index("upload")
    assert device.calls[first_upload : first_upload + 6] == [
        "upload",
        "connect",
        "clear_gatt_cache",
        "enter_dfu",
        "disconnect",
        "smp_session:OD4064C9:burst8",
    ]


@pytest.mark.parametrize(
    ("target", "state", "image", "ic_type"),
    [
        (FirmwareTarget.ESP32, SecState.CLAIMED, ESP32_S3_IMAGE, ICType.ESP32_S3),  # unlocked until it reboots
        (FirmwareTarget.NRF52840, SecState.UNCLAIMED, MCUBOOT_IMAGE, 0),  # SMP always shown
    ],
)
async def test_only_a_claimed_nrf_needs_an_unlock_per_link(
    monkeypatch: pytest.MonkeyPatch, target: FirmwareTarget, state: SecState, image: bytes, ic_type: int
) -> None:
    device = _Device(target=target, state=state, ic_type=ic_type)
    fake = _Smp(monkeypatch, device, [_before(), [_slot(0, "3.0.2", NEW, active=True, confirmed=True)]])
    fake.upload_errors = [smp.SmpStallError("Upload stopped at 1000 of 2000 bytes: link lost", 1000)]

    await update(device, image, find_device=_find_app)  # type: ignore[arg-type]

    first_upload = device.calls.index("upload")
    assert device.calls[first_upload : first_upload + 2] == ["upload", "smp_session:OD4064C9:burst8"]
    assert "clear_gatt_cache" not in device.calls


async def test_a_failure_marking_the_image_is_not_updated_and_the_device_is_reconnected(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    device = _Device()
    fake = _Smp(monkeypatch, device, [_before()])
    fake.reset_errors = [smp.SmpRefusedError("group 1 command 0", 6)]

    result = await update(device, ESP32_S3_IMAGE, find_device=_find_app)  # type: ignore[arg-type]

    assert result.outcome is UpdateOutcome.NOT_UPDATED
    assert "rc 6" in result.detail and "3.0.1" in result.detail
    assert device.calls.count("upload") == 1  # a refusal is not a stall: no second upload
    assert device.calls[-1] == "connect" and device.connected


async def test_an_nrf_image_stamped_0_0_0_reports_the_version_read_ident_gives(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The 3.0.2 nRF release was signed 0.0.0+0 (fixed upstream in build.sh since); READ_IDENT is right.
    device = _Device(target=FirmwareTarget.NRF52840, version="3.0.2", versions_after=["3.0.3"])
    before = [_slot(0, "0.0.0", OLD, active=True, confirmed=True)]
    after = [_slot(0, "0.0.0", NEW, active=True, confirmed=True)]
    _Smp(monkeypatch, device, [before, after])

    result = await update(device, MCUBOOT_IMAGE, find_device=_find_app)  # type: ignore[arg-type]

    assert result.outcome is UpdateOutcome.UPDATED
    assert (result.version_before, result.version_after) == ("3.0.2", "3.0.3")


async def test_the_running_image_sent_again_is_not_updated_and_says_so(monkeypatch: pytest.MonkeyPatch) -> None:
    device = _Device(target=FirmwareTarget.NRF52840, version="3.0.2")
    fake = _Smp(monkeypatch, device, [[_slot(0, "3.0.2", OLD, active=True, confirmed=True)]])
    fake.reset_errors = [smp.SmpAlreadyRunningError("The display already runs this image")]

    result = await update(device, MCUBOOT_IMAGE, find_device=_find_app)  # type: ignore[arg-type]

    assert result.outcome is UpdateOutcome.NOT_UPDATED
    assert result.detail.startswith("The display already runs this image")
    assert device.calls.count("upload") == 1 and device.connected


async def test_a_display_without_an_smp_link_is_not_updated_and_the_device_is_reconnected(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    device = _Device()
    fake = _Smp(monkeypatch, device, [])
    fake.session_errors = [smp.SmpError("The display offers no SMP service")]

    result = await update(device, ESP32_S3_IMAGE, find_device=_find_app)  # type: ignore[arg-type]

    assert result.outcome is UpdateOutcome.NOT_UPDATED
    assert (result.version_before, result.version_after) == ("3.0.1", "3.0.1")
    assert "no SMP service" in result.detail
    assert "upload" not in device.calls
    assert device.calls[-1] == "connect" and device.connected


async def test_an_interrupted_transfer_is_not_updated_and_the_device_is_reconnected(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    device = _Device()
    fake = _Smp(monkeypatch, device, [_before()])
    fake.upload_errors = [
        smp.SmpStallError("Upload stopped at 375593 of 1229968 bytes: link lost", 375593),
        smp.SmpStallError("Upload stopped at 375593 of 1229968 bytes: link lost", 375593),
    ]

    result = await update(device, ESP32_S3_IMAGE, find_device=_find_app)  # type: ignore[arg-type]

    assert result.outcome is UpdateOutcome.NOT_UPDATED
    assert (result.version_before, result.version_after) == ("3.0.1", "3.0.1")
    assert "375593" in result.detail  # the last attempt's
    assert fake.starts == [0, 375593]  # the resume gained nothing, so no third link
    assert "test_and_reset" not in device.calls  # no reset: the old image keeps running
    assert device.calls[-1] == "connect" and device.connected


async def test_a_stalled_upload_resumes_on_a_new_link_with_shorter_bursts(monkeypatch: pytest.MonkeyPatch) -> None:
    # Through the Bedroom proxy, 8 KB requests (33 unacknowledged writes) stalled; 8 writes did not.
    # Firmware_Unified #116 keeps the upload across the drop, so the new link resumes at the offset
    # the device last confirmed (older firmware refuses that, and smp.upload starts over from 0).
    device = _Device()
    fake = _Smp(monkeypatch, device, [_before(), [_slot(0, "3.0.2", NEW, active=True, confirmed=True)]])
    fake.upload_errors = [smp.SmpStallError("Upload stopped at 375593 of 1229968 bytes: no reply", 375593)]

    result = await update(device, ESP32_S3_IMAGE, find_device=_find_app)  # type: ignore[arg-type]

    assert result.outcome is UpdateOutcome.UPDATED
    assert device.calls[:6] == [
        "disconnect",
        "smp_session:OD4064C9",
        "upload",
        "smp_session:OD4064C9:burst8",
        "upload",
        "test_and_reset",
    ]
    assert fake.starts == [0, 375593]


async def test_each_new_link_resumes_while_it_gains_ground(monkeypatch: pytest.MonkeyPatch) -> None:
    device = _Device()
    fake = _Smp(monkeypatch, device, [_before(), [_slot(0, "3.0.2", NEW, active=True, confirmed=True)]])
    fake.upload_errors = [
        smp.SmpStallError("Upload stopped at 300000 of 1229968 bytes: link lost", 300000),
        smp.SmpStallError("Upload stopped at 700000 of 1229968 bytes: link lost", 700000),
    ]

    result = await update(device, ESP32_S3_IMAGE, find_device=_find_app)  # type: ignore[arg-type]

    assert result.outcome is UpdateOutcome.UPDATED
    assert fake.starts == [0, 300000, 700000]


async def test_resuming_stops_after_three_new_links(monkeypatch: pytest.MonkeyPatch) -> None:
    device = _Device()
    fake = _Smp(monkeypatch, device, [_before()])
    fake.upload_errors = [
        smp.SmpStallError(f"Upload stopped at {n} of 1229968 bytes: link lost", n)
        for n in (100000, 200000, 300000, 400000, 500000)
    ]

    result = await update(device, ESP32_S3_IMAGE, find_device=_find_app)  # type: ignore[arg-type]

    assert result.outcome is UpdateOutcome.NOT_UPDATED
    assert fake.starts == [0, 100000, 200000, 300000]
    assert "400000" in result.detail


async def test_an_image_the_device_refuses_is_not_sent_again(monkeypatch: pytest.MonkeyPatch) -> None:
    device = _Device()
    fake = _Smp(monkeypatch, device, [_before()])
    fake.upload_errors = [smp.SmpTransferError("The device refused the image: rc 9 (corrupt)")]

    result = await update(device, ESP32_S3_IMAGE, find_device=_find_app)  # type: ignore[arg-type]

    assert result.outcome is UpdateOutcome.NOT_UPDATED and "corrupt" in result.detail
    assert device.calls.count("upload") == 1


async def test_a_device_back_on_its_old_image_is_rolled_back(monkeypatch: pytest.MonkeyPatch) -> None:
    device = _Device()
    after = [_slot(0, "3.0.1", OLD, active=True, confirmed=True), _slot(1, "3.0.2", NEW, active=False, confirmed=False)]
    _Smp(monkeypatch, device, [_before(), after])

    result = await update(device, ESP32_S3_IMAGE, find_device=_find_app)  # type: ignore[arg-type]

    assert result.outcome is UpdateOutcome.ROLLED_BACK
    assert (result.version_before, result.version_after) == ("3.0.1", "3.0.1")


async def test_a_device_that_does_not_come_back_says_what_is_unknown(monkeypatch: pytest.MonkeyPatch) -> None:
    device = _Device(reconnect_fails=True)
    _Smp(monkeypatch, device, [_before()])

    result = await update(device, ESP32_S3_IMAGE, find_device=_find_app)  # type: ignore[arg-type]

    assert result.outcome is UpdateOutcome.NOT_UPDATED
    assert result.version_after is None
    assert "confirm" in result.detail  # its first command will still confirm the new image


async def test_the_update_can_be_run_twice_with_the_same_image(monkeypatch: pytest.MonkeyPatch) -> None:
    # The E1002 test: the image it already runs. Old and new hash are the same; that is success.
    device = _Device(version="3.0.2")
    same = [_slot(0, "3.0.2", NEW, active=True, confirmed=True)]
    _Smp(monkeypatch, device, [same, list(same)])

    result = await update(device, ESP32_S3_IMAGE, find_device=_find_app)  # type: ignore[arg-type]

    assert result.outcome is UpdateOutcome.UPDATED


# ── Refusals (step 1) ────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("kwargs", "image", "message"),
    [
        ({"claim_mode": True}, ESP32_S3_IMAGE, "claim mode"),
        ({"version": "3.5.0"}, ESP32_S3_IMAGE, "not claimed"),
        (
            {"version": "3.5.0", "target": FirmwareTarget.EFR32BG22, "ic_type": ICType.EFR32BG22},
            GBL_IMAGE,
            "not claimed",
        ),
        ({"version": "2.24.0"}, ESP32_S3_IMAGE, "first move to 3.0"),
        (
            {"version": "2.3.0", "target": FirmwareTarget.NRF52840, "ic_type": ICType.NRF52840},
            MCUBOOT_IMAGE,
            "first move to 3.0",
        ),
        ({}, MCUBOOT_IMAGE, "not an ESP32 image"),
        ({}, ESP32_C3_IMAGE, "ESP32-C3"),
        ({"target": FirmwareTarget.NRF52840, "ic_type": ICType.NRF52840}, ESP32_S3_IMAGE, "MCUboot"),
        ({"target": FirmwareTarget.EFR32BG22, "ic_type": ICType.EFR32BG22}, ESP32_S3_IMAGE, ".gbl"),
        ({"target": FirmwareTarget.NRF52811, "ic_type": ICType.NRF52811}, MCUBOOT_IMAGE, "not supported"),
        ({"target": FirmwareTarget.TELINK}, MCUBOOT_IMAGE, "not supported"),
    ],
)
async def test_an_update_the_device_cannot_take_is_refused_before_anything_is_sent(
    kwargs: dict[str, Any], image: bytes, message: str
) -> None:
    device = _Device(**kwargs)

    with pytest.raises(UpdateRefusedError, match=message):
        await update(device, image, find_device=_find_app)  # type: ignore[arg-type]

    assert device.calls == []


async def test_an_nrf_device_takes_an_mcuboot_image_over_smp(monkeypatch: pytest.MonkeyPatch) -> None:
    device = _Device(target=FirmwareTarget.NRF54, ic_type=0)
    _Smp(monkeypatch, device, [_before(), [_slot(0, "3.0.2", NEW, active=True, confirmed=True)]])

    result = await update(device, MCUBOOT_IMAGE, find_device=_find_app)  # type: ignore[arg-type]

    assert result.outcome is UpdateOutcome.UPDATED and "upload" in device.calls


# ── BG22: the AppLoader ──────────────────────────────────────────────────────


def _bg22(**kwargs: Any) -> _Device:
    return _Device(target=FirmwareTarget.EFR32BG22, ic_type=ICType.EFR32BG22, **kwargs)


def _silabs(monkeypatch: pytest.MonkeyPatch, device: _Device, error: Exception | None = None) -> list[Any]:
    sent: list[Any] = []

    async def perform_silabs_ota(gbl: bytes, ble_device: Any, on_progress: Any = None, **_: Any) -> None:
        device.calls.append(f"silabs_ota:{ble_device.name}")
        sent.append(gbl)
        if error is not None:
            raise error
        if on_progress is not None:
            on_progress(50.0)
            on_progress(100.0)

    monkeypatch.setattr(updater, "perform_silabs_ota", perform_silabs_ota)
    return sent


async def _find_apploader(address: str) -> Any:
    return SimpleNamespace(name="OTA", address=address)


async def test_an_unclaimed_bg22_still_needs_enter_dfu_to_reach_its_apploader(monkeypatch: pytest.MonkeyPatch) -> None:
    device = _bg22(versions_after=["3.0.2"])
    sent = _silabs(monkeypatch, device)
    progress: list[tuple[int, int]] = []

    result = await update(
        device, GBL_IMAGE, find_device=_find_apploader, on_progress=lambda d, t: progress.append((d, t))
    )  # type: ignore[arg-type]

    assert result.outcome is UpdateOutcome.UPDATED
    assert (result.version_before, result.version_after) == ("3.0.1", "3.0.2")
    assert device.calls == ["clear_gatt_cache", "enter_dfu", "disconnect", "silabs_ota:OTA", "connect", "read_ident"]
    assert sent == [GBL_IMAGE]
    assert progress == [(len(GBL_IMAGE) // 2, len(GBL_IMAGE)), (len(GBL_IMAGE), len(GBL_IMAGE))]


async def test_a_bg22_that_reappears_as_its_apploader_is_waiting_for_an_image(monkeypatch: pytest.MonkeyPatch) -> None:
    device = _bg22(reconnect_fails=True)
    _silabs(monkeypatch, device)

    result = await update(device, GBL_IMAGE, find_device=_find_apploader)  # type: ignore[arg-type]

    assert result.outcome is UpdateOutcome.WAITING_IN_BOOTLOADER
    assert ".gbl" in result.detail  # the next action: send an image again


async def test_a_failed_bg22_transfer_leaves_it_waiting_in_the_apploader(monkeypatch: pytest.MonkeyPatch) -> None:
    device = _bg22()
    _silabs(monkeypatch, device, error=OTAError("link lost at 40%"))

    result = await update(device, GBL_IMAGE, find_device=_find_apploader)  # type: ignore[arg-type]

    assert result.outcome is UpdateOutcome.WAITING_IN_BOOTLOADER
    assert "link lost" in result.detail and result.version_after is None


# ── BG22 on firmware 2.x: patches and the move to 3.x ───────────────────────


async def test_a_2x_bg22_takes_a_2x_image_without_read_ident(monkeypatch: pytest.MonkeyPatch) -> None:
    """2.x never answers READ_IDENT, so a display that comes back on 2.x is not asked."""
    device = _bg22(version="2.2.1", versions_after=["2.3.0"])
    _silabs(monkeypatch, device)

    result = await update(device, GBL_IMAGE, find_device=_find_apploader)  # type: ignore[arg-type]

    assert result.outcome is UpdateOutcome.UPDATED
    assert (result.version_before, result.version_after) == ("2.2.1", "2.3.0")
    assert device.calls == ["clear_gatt_cache", "enter_dfu", "disconnect", "silabs_ota:OTA", "connect"]


async def test_a_2x_bg22_moves_to_3x_and_is_told_it_needs_drive_data(monkeypatch: pytest.MonkeyPatch) -> None:
    device = _bg22(version="2.3.0", versions_after=["3.3.2"], needs_migration_after=True)
    _silabs(monkeypatch, device)

    result = await update(device, GBL_IMAGE, find_device=_find_apploader)  # type: ignore[arg-type]

    assert result.outcome is UpdateOutcome.UPDATED
    assert result.version_after == "3.3.2"
    assert "drive data" in result.detail
    assert device.calls[-1] == "read_ident"
    assert "write_config" not in device.calls


async def test_a_failing_cache_clear_does_not_stop_the_update(monkeypatch: pytest.MonkeyPatch) -> None:
    """On a direct link there is no proxy cache to clear; the update goes on."""
    device = _bg22(versions_after=["3.0.2"])
    device.legacy.clear_error = BLEConnectionError("no proxy here")
    _silabs(monkeypatch, device)

    result = await update(device, GBL_IMAGE, find_device=_find_apploader)  # type: ignore[arg-type]

    assert result.outcome is UpdateOutcome.UPDATED


async def test_an_encrypted_2x_bg22_that_moved_is_updated_and_told_which_key_to_use(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """3.x keeps the 2.x key as a SEC2 key; a LegacyKey no longer opens a session after the move."""
    from opendisplay.sec2.errors import Sec2KeyRequiredError  # pylint: disable=import-outside-toplevel

    device = _bg22(version="2.3.0", reconnect_error=Sec2KeyRequiredError(0))
    _silabs(monkeypatch, device)

    result = await update(device, GBL_IMAGE, find_device=_find_app)  # type: ignore[arg-type]

    assert result.outcome is UpdateOutcome.UPDATED
    assert "firmware 3" in result.detail and "key" in result.detail


async def test_flash_apploader_finds_and_flashes(monkeypatch: pytest.MonkeyPatch) -> None:
    device = _bg22()
    sent = _silabs(monkeypatch, device)
    progress: list[tuple[int, int]] = []

    await updater.flash_apploader(
        ADDRESS, GBL_IMAGE, find_device=_find_apploader, on_progress=lambda d, t: progress.append((d, t))
    )

    assert sent == [GBL_IMAGE]
    assert progress == [(len(GBL_IMAGE) // 2, len(GBL_IMAGE)), (len(GBL_IMAGE), len(GBL_IMAGE))]


async def test_flash_apploader_raises_when_the_display_is_not_found(monkeypatch: pytest.MonkeyPatch) -> None:
    _silabs(monkeypatch, _bg22())

    async def nowhere(address: str) -> Any:
        return None

    with pytest.raises(BLEConnectionError):
        await updater.flash_apploader(ADDRESS, GBL_IMAGE, find_device=nowhere)


# ── Device.firmware ──────────────────────────────────────────────────────────


def test_can_roll_back_is_read_from_the_target() -> None:
    from opendisplay.device.api import FirmwareView

    assert FirmwareView(_Device()).can_roll_back is True  # type: ignore[arg-type]
    assert FirmwareView(_bg22()).can_roll_back is False  # type: ignore[arg-type]


async def test_enable_ota_unlocks_only_where_the_firmware_needs_it() -> None:
    from opendisplay.device.api import FirmwareView

    unclaimed, claimed, bg22 = _Device(), _Device(state=SecState.CLAIMED), _bg22()
    for device in (unclaimed, claimed, bg22):
        await FirmwareView(device).enable_ota()  # type: ignore[arg-type]

    assert (unclaimed.calls, claimed.calls, bg22.calls) == ([], ["enter_dfu"], ["clear_gatt_cache", "enter_dfu"])


class _Link:
    """Stands in for the BLE link: the display drops it after ``drop_after`` polls of ``is_connected``."""

    def __init__(self, calls: list[str], drop_after: int | None) -> None:
        self.calls = calls
        self._left = drop_after

    @property
    def is_connected(self) -> bool:
        if self._left is None:
            return True
        if self._left == 0:
            if "dropped" not in self.calls:
                self.calls.append("dropped")
            return False
        self._left -= 1
        return True


async def test_a_claimed_nrf_keeps_the_link_until_the_display_drops_it_after_enter_dfu(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # SMP is registered 500 ms after ENTER_DFU and the display then drops the link. A link opened
    # before that has no SMP: through a proxy with a cached table, "Invalid handle" (issue #196).
    from opendisplay.device.api import FirmwareView

    monkeypatch.setattr(updater, "_UNLOCK_DROP_POLL_S", 0)
    device = _Device(target=FirmwareTarget.NRF52840, version="3.3.1", state=SecState.CLAIMED, ic_type=0)
    device.legacy._connection = _Link(device.calls, drop_after=3)

    await FirmwareView(device).enable_ota()  # type: ignore[arg-type]

    assert device.calls == ["clear_gatt_cache", "enter_dfu", "dropped"]


async def test_a_claimed_nrf_that_keeps_the_link_is_given_up_on_after_the_timeout(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from opendisplay.device.api import FirmwareView

    monkeypatch.setattr(updater, "_UNLOCK_DROP_POLL_S", 0.001)
    monkeypatch.setattr(updater, "_UNLOCK_DROP_TIMEOUT_S", 0.02)
    device = _Device(target=FirmwareTarget.NRF52840, version="3.3.1", state=SecState.CLAIMED, ic_type=0)
    device.legacy._connection = _Link(device.calls, drop_after=None)

    await FirmwareView(device).enable_ota()  # type: ignore[arg-type]

    assert device.calls == ["clear_gatt_cache", "enter_dfu"]


async def test_a_claimed_esp32_does_not_wait_for_a_drop(monkeypatch: pytest.MonkeyPatch) -> None:
    # A claimed ESP32 stays unlocked until it reboots and keeps the link: nothing to wait for.
    from opendisplay.device.api import FirmwareView

    monkeypatch.setattr(updater, "_UNLOCK_DROP_TIMEOUT_S", 60)
    device = _Device(state=SecState.CLAIMED)
    link = _Link(device.calls, drop_after=None)
    device.legacy._connection = link

    await asyncio.wait_for(FirmwareView(device).enable_ota(), 1)  # type: ignore[arg-type]

    assert device.calls == ["enter_dfu"]


async def test_the_unlock_for_a_further_smp_link_waits_for_the_drop_before_closing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(updater, "_UNLOCK_DROP_POLL_S", 0)
    device = _Device(target=FirmwareTarget.NRF52840, version="3.3.1", state=SecState.CLAIMED, ic_type=0)
    device.legacy._connection = _Link(device.calls, drop_after=2)
    unlock = updater._unlocker(device)  # type: ignore[arg-type]
    assert unlock is not None

    await unlock()

    assert device.calls[-3:] == ["enter_dfu", "dropped", "disconnect"]


async def test_enable_ota_refuses_an_unclaimed_display_on_3_5() -> None:
    from opendisplay.device.api import FirmwareView

    device = _Device(version="3.5.0")
    with pytest.raises(UpdateRefusedError, match="not claimed"):
        await FirmwareView(device).enable_ota()  # type: ignore[arg-type]
    assert device.calls == []


async def test_enable_ota_turns_the_claim_first_refusal_into_a_refused_update() -> None:
    """A build that reports an older version still answers [FF][51][FC] when unclaimed."""
    from opendisplay.device.api import FirmwareView

    device = _Device(target=FirmwareTarget.EFR32BG22, ic_type=ICType.EFR32BG22)

    async def refuse() -> None:
        raise ClaimFirstError()

    device.legacy.trigger_dfu_bootloader = refuse  # type: ignore[method-assign]
    with pytest.raises(UpdateRefusedError, match="not claimed"):
        await FirmwareView(device).enable_ota()  # type: ignore[arg-type]


async def test_enable_ota_refuses_in_claim_mode() -> None:
    from opendisplay.device.api import FirmwareView

    with pytest.raises(UpdateRefusedError, match="claim mode"):
        await FirmwareView(_Device(claim_mode=True)).enable_ota()  # type: ignore[arg-type]


# ── after the update: the config in the form the new firmware takes ──────────


def _forms(monkeypatch: pytest.MonkeyPatch) -> Any:
    """From 3.2 on, the stored config has another form (as scheme 8 does); before, it is kept."""
    other = SimpleNamespace(form="3.2")

    def config_for_firmware(config: Any, firmware: dict[str, Any]) -> Any:
        return other if (firmware["major"], firmware["minor"]) >= (3, 2) else config

    monkeypatch.setattr(updater, "config_for_firmware", config_for_firmware)
    return other


async def test_a_config_the_new_firmware_takes_in_another_form_is_written_again(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    other = _forms(monkeypatch)
    device = _bg22(versions_after=["3.2.0"])
    _silabs(monkeypatch, device)

    result = await update(device, GBL_IMAGE, find_device=_find_apploader)  # type: ignore[arg-type]

    assert result.outcome is UpdateOutcome.UPDATED
    assert device.config.written == [other]
    assert device.calls[-1] == "write_config"
    assert result.detail == "The display runs 3.2.0. Its config was stored again in the form this firmware takes."


async def test_a_config_already_in_the_new_firmwares_form_is_not_written(monkeypatch: pytest.MonkeyPatch) -> None:
    _forms(monkeypatch)
    device = _bg22(versions_after=["3.1.1"])
    _silabs(monkeypatch, device)

    result = await update(device, GBL_IMAGE, find_device=_find_apploader)  # type: ignore[arg-type]

    assert "write_config" not in device.calls
    assert result.detail == "The display runs 3.1.1."


async def test_a_failed_config_write_leaves_the_update_standing_and_says_what_to_do(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _forms(monkeypatch)
    device = _bg22(versions_after=["3.2.0"])
    device.config.write_error = BLEConnectionError("link lost")
    _silabs(monkeypatch, device)

    result = await update(device, GBL_IMAGE, find_device=_find_apploader)  # type: ignore[arg-type]

    assert result.outcome is UpdateOutcome.UPDATED
    assert "could not be written again (link lost)" in result.detail
    assert "opendisplay migrate" in result.detail


async def test_nothing_is_written_when_the_update_did_not_happen(monkeypatch: pytest.MonkeyPatch) -> None:
    _forms(monkeypatch)
    device = _bg22(reconnect_fails=True, versions_after=["3.2.0"])
    _silabs(monkeypatch, device)

    result = await update(device, GBL_IMAGE, find_device=_find_apploader)  # type: ignore[arg-type]

    assert result.outcome is not UpdateOutcome.UPDATED
    assert "write_config" not in device.calls


async def test_a_device_without_a_config_is_left_without_one(monkeypatch: pytest.MonkeyPatch) -> None:
    _forms(monkeypatch)
    device = _bg22(versions_after=["3.2.0"])
    device.config.cached = None
    _silabs(monkeypatch, device)

    await update(device, GBL_IMAGE, find_device=_find_apploader)  # type: ignore[arg-type]

    assert "write_config" not in device.calls


# ── an unclaimed display updated to 3.5, which takes updates only from its owner ─────────────


def _before_35() -> list[Any]:
    return [_slot(0, "3.4.0", OLD, active=True, confirmed=True)]


_NO_SLOTS = [
    smp.SmpNoServiceError("The display offers no SMP service"),
    smp.SmpRefusedError("group 1 command 0", 11),
]


@pytest.mark.parametrize(
    ("target", "image", "ic_type"),
    [
        (FirmwareTarget.ESP32, ESP32_S3_IMAGE, ICType.ESP32_S3),
        (FirmwareTarget.NRF52840, MCUBOOT_IMAGE, 0),
        (FirmwareTarget.NRF54, MCUBOOT_IMAGE, 0),
    ],
)
@pytest.mark.parametrize("confirmed", [True, False])
async def test_an_unclaimed_display_updated_to_3_5_is_judged_by_its_slots_where_it_lists_them(
    monkeypatch: pytest.MonkeyPatch, target: FirmwareTarget, image: bytes, ic_type: int, confirmed: bool
) -> None:
    other = _forms(monkeypatch)
    device = _Device(target=target, ic_type=ic_type, version="3.4.0", versions_after=["3.5.0"])
    _Smp(monkeypatch, device, [_before_35(), [_slot(0, "3.5.0", NEW, active=True, confirmed=confirmed)]])

    result = await update(device, image, find_device=_find_app)  # type: ignore[arg-type]

    assert result.outcome is UpdateOutcome.UPDATED
    assert (result.version_before, result.version_after) == ("3.4.0", "3.5.0")
    assert result.detail.startswith("The display runs 3.5.0. Its config was stored again")
    assert device.config.written == [other]
    assert "enter_dfu" not in device.calls
    assert device.connected


@pytest.mark.parametrize("error", _NO_SLOTS)
async def test_an_unclaimed_display_updated_to_3_5_that_hides_its_slots_is_judged_by_its_version(
    monkeypatch: pytest.MonkeyPatch, error: Exception
) -> None:
    other = _forms(monkeypatch)
    device = _Device(version="3.4.0", versions_after=["3.5.0"])
    fake = _Smp(monkeypatch, device, [_before_35()])
    _fail_the_slot_check(monkeypatch, fake, error)

    result = await update(device, ESP32_S3_IMAGE, find_device=_find_app)  # type: ignore[arg-type]

    assert result.outcome is UpdateOutcome.UPDATED
    assert (result.version_before, result.version_after) == ("3.4.0", "3.5.0")
    assert "image slots could not be read" in result.detail
    assert "claim it before the next one" in result.detail
    assert device.config.written == [other]
    assert device.connected


@pytest.mark.parametrize("target", [FirmwareTarget.NRF52840, FirmwareTarget.NRF54])
@pytest.mark.parametrize("clear_error", [None, BLEConnectionError("not connected")])
async def test_an_unclaimed_nrf_updated_to_3_5_is_not_checked_through_a_cached_service_table(
    monkeypatch: pytest.MonkeyPatch, target: FirmwareTarget, clear_error: Exception | None
) -> None:
    """A proxy with the old table finds SMP on a display that now hides it, and gets no answer from it."""
    _forms(monkeypatch)
    device = _Device(target=target, ic_type=0, version="3.4.0", versions_after=["3.5.0"])
    device.legacy.clear_error = clear_error
    fake = _Smp(monkeypatch, device, [_before_35()])
    _fail_the_slot_check(monkeypatch, fake, smp.SmpNoServiceError("The display offers no SMP service"))

    result = await update(device, MCUBOOT_IMAGE, find_device=_find_app)  # type: ignore[arg-type]

    assert result.outcome is UpdateOutcome.UPDATED
    # Once, on the link after the reboot, so that the slot check discovers the table again.
    assert device.calls.count("clear_gatt_cache") == 1
    cleared = device.calls.index("clear_gatt_cache")
    assert "connect" in device.calls[:cleared]
    assert device.calls[cleared + 1] == "disconnect"


def _fail_the_slot_check(monkeypatch: pytest.MonkeyPatch, fake: _Smp, error: Exception) -> None:
    """The transfer's link works; the one after the reboot fails with ``error``."""
    reset = smp.test_and_reset

    async def test_and_reset(client: Any) -> bytes:
        fake.session_errors.append(error)
        return await reset(client)

    monkeypatch.setattr(smp, "test_and_reset", test_and_reset)


@pytest.mark.parametrize("error", _NO_SLOTS)
@pytest.mark.parametrize(
    ("versions_after", "outcome", "detail"),
    [
        (["3.0.0+bbb", "3.0.0+bbb"], UpdateOutcome.UPDATED, "The display runs 3.0.0 (commit bbb)"),
        (["3.0.0+bbb", "3.0.0+aaa"], UpdateOutcome.ROLLED_BACK, "returned to 3.0.1"),
        (["3.0.0+bbb", "3.0.0+ccc"], UpdateOutcome.NOT_UPDATED, "The outcome is unclear"),
    ],
)
async def test_a_development_build_that_hides_its_slots_is_judged_by_its_commit(
    monkeypatch: pytest.MonkeyPatch, error: Exception, versions_after: list[str], outcome: UpdateOutcome, detail: str
) -> None:
    """Development builds of 3.5 report 3.0.0, so only the commit tells them apart."""
    device = _Device(version="3.0.0+aaa", versions_after=versions_after)
    fake = _Smp(monkeypatch, device, [_before()])
    _fail_the_slot_check(monkeypatch, fake, error)

    result = await update(device, ESP32_S3_IMAGE, find_device=_find_app)  # type: ignore[arg-type]

    assert result.outcome is outcome
    assert detail in result.detail
    assert device.connected


@pytest.mark.parametrize("error", _NO_SLOTS)
@pytest.mark.parametrize(
    ("state", "after"), [(SecState.UNCLAIMED, "3.0.0+aaa"), (SecState.CLAIMED, "3.0.0+bbb")], ids=["same", "claimed"]
)
async def test_refused_smp_proves_nothing_when_the_build_is_the_same_or_the_display_claimed(
    monkeypatch: pytest.MonkeyPatch, state: SecState, after: str, error: Exception
) -> None:
    device = _Device(version="3.0.0+aaa", state=state, versions_after=[after, after])
    fake = _Smp(monkeypatch, device, [_before()])
    _fail_the_slot_check(monkeypatch, fake, error)

    with pytest.raises(type(error)):
        await update(device, ESP32_S3_IMAGE, find_device=_find_app)  # type: ignore[arg-type]
    assert device.connected


@pytest.mark.parametrize(("before", "after"), [("3.4.0", "3.5.0"), ("3.0.0+aaa", "3.0.0+bbb")])
@pytest.mark.parametrize(
    "error",
    [
        smp.SmpError("Malformed SMP reply: []"),
        smp.SmpRefusedError("group 1 command 0", 9),
        smp.SmpStallError("No reply within 10 s"),
        RuntimeError("Invalid handle"),
    ],
)
async def test_an_unexpected_slot_check_failure_is_not_taken_for_hidden_slots(
    monkeypatch: pytest.MonkeyPatch, error: Exception, before: str, after: str
) -> None:
    device = _Device(version=before, versions_after=[after])
    fake = _Smp(monkeypatch, device, [_before_35()])
    _fail_the_slot_check(monkeypatch, fake, error)

    with pytest.raises(type(error), match=str(error).split(":", maxsplit=1)[0]):
        await update(device, ESP32_S3_IMAGE, find_device=_find_app)  # type: ignore[arg-type]


@pytest.mark.parametrize("versions_after", [["3.5.0", "3.3.0"], ["3.4.0", "3.5.0"]])
async def test_versions_that_disagree_after_the_reboot_are_not_an_update(
    monkeypatch: pytest.MonkeyPatch, versions_after: list[str]
) -> None:
    _forms(monkeypatch)
    device = _Device(version="3.4.0", versions_after=versions_after, claim_mode_after=True)
    fake = _Smp(monkeypatch, device, [_before_35()])
    _fail_the_slot_check(monkeypatch, fake, _NO_SLOTS[0])

    result = await update(device, ESP32_S3_IMAGE, find_device=_find_app)  # type: ignore[arg-type]

    assert result.outcome is UpdateOutcome.NOT_UPDATED
    assert result.version_after == versions_after[-1]
    assert "outcome is unclear" in result.detail
    assert "write_config" not in device.calls


async def test_an_unclaimed_display_whose_slots_show_the_old_image_after_3_5_booted_is_rolled_back(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    device = _Device(version="3.4.0", versions_after=["3.5.0", "3.4.0"])
    _Smp(monkeypatch, device, [_before_35(), _before_35()])

    result = await update(device, ESP32_S3_IMAGE, find_device=_find_app)  # type: ignore[arg-type]

    assert result.outcome is UpdateOutcome.ROLLED_BACK
    assert (result.version_before, result.version_after) == ("3.4.0", "3.4.0")


async def test_a_display_back_on_its_old_version_without_readable_slots_is_rolled_back(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # An ESP32 before 3.1.0 reports 3.0.0 whatever it runs (Firmware_Unified#103); SMP said 3.0.1.
    _forms(monkeypatch)
    device = _Device(version="3.0.0", versions_after=["3.5.0", "3.0.0"])
    fake = _Smp(monkeypatch, device, [_before()])
    _fail_the_slot_check(monkeypatch, fake, _NO_SLOTS[0])

    result = await update(device, ESP32_S3_IMAGE, find_device=_find_app)  # type: ignore[arg-type]

    assert result.outcome is UpdateOutcome.ROLLED_BACK
    assert (result.version_before, result.version_after) == ("3.0.1", "3.0.1")
    assert "write_config" not in device.calls


@pytest.mark.parametrize("refusal", [ClaimFirstError(), ClaimModeError(0x51)])
@pytest.mark.parametrize(
    ("version_after", "outcome"),
    [("3.5.1", UpdateOutcome.UPDATED), ("3.5.0", UpdateOutcome.NOT_UPDATED)],  # 3.5.0: rolled back, or sent again
)
async def test_an_unlock_refused_after_the_reboot_does_not_refuse_the_update(
    monkeypatch: pytest.MonkeyPatch, refusal: Exception, version_after: str, outcome: UpdateOutcome
) -> None:
    device = _Device(version="3.5.0", state=SecState.CLAIMED, versions_after=[version_after])
    fake = _Smp(monkeypatch, device, [[_slot(0, "3.5.0", OLD, active=True, confirmed=True)]])
    _fail_the_slot_check(monkeypatch, fake, _NO_SLOTS[1])
    unlock = device.legacy.trigger_dfu_bootloader

    async def refuse_after_the_reboot() -> None:
        if "read_ident" in device.calls:
            raise refusal
        await unlock()

    device.legacy.trigger_dfu_bootloader = refuse_after_the_reboot  # type: ignore[method-assign]

    result = await update(device, ESP32_S3_IMAGE, find_device=_find_app)  # type: ignore[arg-type]

    assert result.outcome is outcome
    assert result.version_after == version_after
    assert "image slots could not be read" in result.detail


async def test_claim_mode_after_the_reboot_does_not_refuse_the_update(monkeypatch: pytest.MonkeyPatch) -> None:
    device = _Device(version="3.3.0", versions_after=["3.4.0"], claim_mode_after=True)
    fake = _Smp(monkeypatch, device, [[_slot(0, "3.3.0", OLD, active=True, confirmed=True)]])
    _fail_the_slot_check(monkeypatch, fake, _NO_SLOTS[1])

    result = await update(device, ESP32_S3_IMAGE, find_device=_find_app)  # type: ignore[arg-type]

    assert result.outcome is UpdateOutcome.UPDATED
    assert result.version_after == "3.4.0"


async def test_the_cli_reports_an_unclaimed_display_updated_to_3_5_as_updated(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    from opendisplay.device.api import FirmwareView

    device = _Device(version="3.4.0", versions_after=["3.5.0"])
    _Smp(monkeypatch, device, [_before_35(), [_slot(0, "3.5.0", NEW, active=True, confirmed=True)]])
    monkeypatch.setattr(updater, "_scan", _find_app)
    image = tmp_path / "app.bin"
    image.write_bytes(ESP32_S3_IMAGE)

    @asynccontextmanager
    async def connect(**_: Any) -> AsyncIterator[Any]:
        yield SimpleNamespace(firmware=FirmwareView(device))  # type: ignore[arg-type]

    monkeypatch.setattr(cli_setup, "connect", connect)

    await cli_setup._update(cli._build_parser().parse_args(["update", "--device", "OD1", "--file", str(image)]))

    assert "updated: The display runs 3.5.0." in capsys.readouterr().err
