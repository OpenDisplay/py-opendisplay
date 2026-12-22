"""``update()``: a firmware 3.x update over Bluetooth, the same six steps whatever the method.

1. Refuse what the device cannot take: claim mode, an unclaimed display on firmware 3.5 or later
   (only its owner updates it), firmware 2.x (the first move to 3.0 is the setup flow), a target
   without a Bluetooth update, an image for another target.
2. Enable the update by security state (SECURITY_V2 § 6.1): a claimed device needs a sealed
   ENTER_DFU (ESP32 then unlocks SMP until it reboots; Nordic for the next link only, so every
   further SMP link gets its own ENTER_DFU); an unclaimed one before 3.5 needs nothing, except a
   BG22, whose ENTER_DFU is what reboots it into the AppLoader.
3. Transfer: mcumgr SMP (ESP32, nRF52840, nRF54) or the Silicon Labs AppLoader (BG22).
4. Wait for the reboot and reconnect. The reset is noted as a redraw (``opendisplay.redraw``), so
   the reconnect waits by itself: the E1002 was not seen for 1.5 to 2 minutes after its reset.
5. Send READ_IDENT. On ESP32 and nRF the first command is what confirms the new image.
6. Decide the outcome. SMP devices are judged by the running slot's hash, read over SMP after the
   confirm: an ESP32 release reports 3.0.0 in CMD_FIRMWARE_VERSION whatever it is
   (Firmware_Unified#103), and SMP reports the image's own version. Where the updated display keeps
   its slots to its owner (unclaimed, now on 3.5 or later), the version and commit it reports decide.

After an update the config is stored again when the new firmware takes it in another form
(``config_for_firmware``: colour scheme 8 becomes BWGBRY + frame_split HALVES on 3.2), so the
display draws without a separate step. A failed write leaves the update standing and says so.

SMP and the device's own link are separate connections, one after the other: a central holds one
link to a peripheral. The device is left connected when ``update()`` returns, where it can be.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from enum import Enum
from typing import TYPE_CHECKING, Any, Final

from .. import redraw
from ..exceptions import BLEConnectionError, ClaimFirstError, ClaimModeError, OpenDisplayError, OTAError
from ..models.enums import ICType
from ..models.firmware_form import config_for_firmware
from ..models.ident import FirmwareTarget
from ..ota import perform_silabs_ota
from ..sec2.errors import Sec2KeyRequiredError
from ..sec2.wire import SecState
from . import smp

if TYPE_CHECKING:
    from bleak.backends.device import BLEDevice

    from ..device.api import Device
    from ..models.firmware import FirmwareVersion

_LOGGER = logging.getLogger(__name__)

REBOOT_ALLOWANCE_S: Final = 180.0  # reboot + a Spectra redraw: not seen for 1.5-2 min on the E1002
_SCAN_TIMEOUT_S: Final = 30.0
_SCAN_ATTEMPTS: Final = 3  # macOS sometimes misses a display that has just been disconnected
_APPLOADER_NAME: Final = "OTA"
_CLAIM_FIRST_FIRMWARE: Final = (3, 5)  # ENTER_DFU on an unclaimed display answers FC (SECURITY_V2 § 6.1)
# A claimed nRF unlocks SMP 500 ms after ENTER_DFU, then drops the link itself (opendisplay_ble.c,
# dfu_work_handler). Wait that long for the drop before going on without it.
_UNLOCK_DROP_TIMEOUT_S: Final = 3.0
_UNLOCK_DROP_POLL_S: Final = 0.05
STALL_BURST_WRITES: Final = 8  # writes per request after a stall; the Bedroom proxy failed at 20+
STALL_RETRIES: Final = 3  # new links after a stall; each resumes, and one that gains nothing ends it

SMP: Final = "smp"
APPLOADER: Final = "silabs-apploader"
_METHODS: Final[dict[int, str]] = {
    FirmwareTarget.ESP32: SMP,
    FirmwareTarget.NRF52840: SMP,
    FirmwareTarget.NRF54: SMP,
    FirmwareTarget.EFR32BG22: APPLOADER,
}

# esp_image_header_t: magic 0xE9 at 0, chip_id (uint16 LE) at 12.
_ESP_MAGIC: Final = 0xE9
_ESP_CHIP_NAMES: Final[dict[int, str]] = {
    0: "ESP32",
    2: "ESP32-S2",
    5: "ESP32-C3",
    9: "ESP32-S3",
    12: "ESP32-C2",
    13: "ESP32-C6",
    16: "ESP32-H2",
}
_ESP_CHIP_BY_IC: Final[dict[int, int]] = {ICType.ESP32_S3: 9, ICType.ESP32_C3: 5, ICType.ESP32_C6: 13}
_MCUBOOT_MAGIC: Final = bytes.fromhex("3db8f396")  # IMAGE_MAGIC 0x96f3b83d, little-endian
_GBL_MAGIC: Final = bytes.fromhex("eb17a603")  # GBL header tag 0x03A617EB, little-endian

FindDevice = Callable[[str], Awaitable["BLEDevice | None"]]


class UpdateOutcome(Enum):
    """What an update left the device running."""

    UPDATED = "updated"
    ROLLED_BACK = "rolled_back"  # it came back on its old image
    WAITING_IN_BOOTLOADER = "waiting_in_bootloader"  # BG22: the AppLoader waits for a .gbl
    NOT_UPDATED = "not_updated"


@dataclass(frozen=True)
class UpdateResult:
    """The outcome, the versions before and after (``None`` when unknown), and what to do next."""

    outcome: UpdateOutcome
    version_before: str
    version_after: str | None
    detail: str


class UpdateRefusedError(OpenDisplayError):
    """The device cannot take this update; nothing was sent."""


def _version(firmware: FirmwareVersion) -> str:
    return f"{firmware['major']}.{firmware['minor']}.{firmware['patch']}"


def _build(firmware: FirmwareVersion) -> str:
    """The version with its commit, which is all that differs between development builds."""
    sha = firmware["sha"]
    return f"{_version(firmware)} (commit {sha[:8]})" if sha else _version(firmware)


def _target(device: Device) -> FirmwareTarget | int | None:
    return device.profile.target


def _check_image(target: FirmwareTarget | int, image: bytes, ic_type: int | None) -> None:
    if target == FirmwareTarget.ESP32:
        if image[:1] != bytes([_ESP_MAGIC]) or len(image) < 14:
            raise UpdateRefusedError("This is not an ESP32 image: an ESP32 takes the board's -app.bin")
        chip = int.from_bytes(image[12:14], "little")
        expected = _ESP_CHIP_BY_IC.get(ic_type) if ic_type is not None else None
        if expected is not None and chip != expected:
            raise UpdateRefusedError(
                f"This image is for the {_ESP_CHIP_NAMES.get(chip, f'chip {chip}')}; "
                f"the display is an {_ESP_CHIP_NAMES[expected]}"
            )
    elif target in (FirmwareTarget.NRF52840, FirmwareTarget.NRF54):
        if image[:4] != _MCUBOOT_MAGIC:
            raise UpdateRefusedError("This is not an MCUboot image: nRF52840 and nRF54 take the board's -ota.bin")
    elif target == FirmwareTarget.EFR32BG22 and image[:4] != _GBL_MAGIC:
        raise UpdateRefusedError("This is not a .gbl image: a BG22 takes opendisplay-bg22-ota.gbl")


def _check(device: Device, image: bytes) -> FirmwareTarget | int:
    """Step 1. Returns the target; raises :class:`UpdateRefusedError` with the reason."""
    if not device.profile.permissions.firmware_update:  # third-party firmware (§ 11.7)
        raise UpdateRefusedError(
            "The display runs third-party firmware: OpenDisplay firmware updates are not offered for it"
        )
    target = _target(device)
    if device.profile.firmware["major"] < 3 and _METHODS.get(target or -1) != APPLOADER:
        raise UpdateRefusedError(
            "The display runs firmware 2.x: only a BG22 is updated over Bluetooth from 2.x; for this display "
            "the first move to 3.0 is the setup flow, not update()"
        )
    if target not in _METHODS:
        raise UpdateRefusedError(f"Updating this target ({target!r}) over Bluetooth is not supported yet")
    assert target is not None  # in _METHODS
    config = device.config.cached
    _check_image(target, image, config.system.ic_type if config is not None else None)
    _refuse_claim_mode(device)
    _refuse_unclaimed(device)
    return target


def _refuse_claim_mode(device: Device) -> None:
    status = device.security.status
    if status is not None and status.claim_mode:
        raise UpdateRefusedError(
            "The display is in claim mode, which refuses updates: claim it, or leave claim mode "
            "with dev.security.use_without_key(), then update"
        )


_CLAIM_FIRST: Final = (
    "The display is not claimed: firmware 3.5 and later take updates only from their owner. Claim it, then update"
)


def _refuse_unclaimed(device: Device) -> None:
    """Firmware 3.5 takes updates only from its owner: an unclaimed one answers ENTER_DFU with FC."""
    status = device.security.status
    if status is None or status.state != SecState.UNCLAIMED:
        return
    firmware = device.profile.firmware
    if (firmware["major"], firmware["minor"]) >= _CLAIM_FIRST_FIRMWARE:
        raise UpdateRefusedError(_CLAIM_FIRST)


async def enter_apploader(legacy: Any) -> None:
    """Reboot a BG22 into its AppLoader (ENTER_DFU), its GATT cache cleared first.

    Through a Bluetooth proxy the AppLoader would otherwise be read from the app's cached GATT
    table and its OTA service never found. A direct link has no such cache; a failed clear is
    ignored. ``legacy`` is a connected ``OpenDisplayDevice``.
    """
    try:
        await legacy.clear_gatt_cache()
    except OpenDisplayError as err:
        _LOGGER.debug("No GATT cache cleared for %s: %s", legacy.mac_address, err)
    await legacy.trigger_dfu_bootloader()


async def enable_ota(device: Device) -> None:
    """Step 2: unlock the update where the firmware needs it (SECURITY_V2 § 6.1).

    A claimed device gets ENTER_DFU on its open, sealed session; a BG22 gets it in any state,
    since it is what reboots it into the AppLoader. An unclaimed ESP32 or nRF before 3.5 needs nothing.

    Raises:
        UpdateRefusedError: The display is in claim mode, or unclaimed on firmware 3.5 or later.
    """
    _refuse_claim_mode(device)
    _refuse_unclaimed(device)
    status = device.security.status
    claimed = status is not None and status.state == SecState.CLAIMED
    try:
        if _METHODS.get(_target(device) or -1) == APPLOADER:
            await enter_apploader(device.legacy)
        elif claimed:
            await _send_unlock(device)
    except ClaimFirstError as err:  # the display said so, whatever version it reports
        raise UpdateRefusedError(_CLAIM_FIRST) from err


def _is_nordic(device: Device) -> bool:
    return _target(device) in (FirmwareTarget.NRF52840, FirmwareTarget.NRF54)


async def _clear_gatt_cache(device: Device) -> None:
    """Make the next link discover the service table again; a failed clear is ignored."""
    try:
        await device.legacy.clear_gatt_cache()
    except OpenDisplayError as err:
        _LOGGER.debug("No GATT cache cleared for %s: %s", device.legacy.mac_address, err)


async def _send_unlock(device: Device) -> None:
    """Send the sealed ENTER_DFU; on an nRF, also make sure the next link finds SMP.

    A claimed nRF shows SMP only for the link after ENTER_DFU (od_smp_lock.h), so any service
    table read on another link has no SMP. Home Assistant and ESPHome proxies cache that table,
    and the next link would read it and find no SMP (Home_Assistant_Integration#196). Clearing the
    cache here makes the next link discover the table again while SMP is shown.

    The display registers SMP 500 ms after ENTER_DFU and then drops the link itself. A link
    opened before that finds no SMP either: with a cached table the first SMP write fails with
    "Invalid handle". So keep this link until the display drops it.
    """
    nordic = _is_nordic(device)
    if nordic:
        await _clear_gatt_cache(device)
    await device.legacy.trigger_dfu_bootloader()
    if not nordic:
        return
    connection = getattr(device.legacy, "_connection", None)
    if connection is None:
        return
    loop = asyncio.get_running_loop()
    deadline = loop.time() + _UNLOCK_DROP_TIMEOUT_S
    while connection.is_connected and loop.time() < deadline:
        await asyncio.sleep(_UNLOCK_DROP_POLL_S)
    if connection.is_connected:
        _LOGGER.debug(
            "%s kept the link %.0f s after ENTER_DFU; going on", device.legacy.mac_address, _UNLOCK_DROP_TIMEOUT_S
        )


def _unlocker(device: Device) -> Callable[[], Awaitable[None]] | None:
    """Unlocks SMP for one more link on a claimed nRF, whose unlock covers a single link.

    Firmware_Unified (od_smp_lock.h, from 3.1.0) shows SMP on a claimed nRF only for the link
    after a sealed ENTER_DFU, and hides it again when that link closes. Every further SMP link
    needs its own unlock, such as a resume after a stall. A claimed ESP32 stays unlocked until
    it reboots, and an unclaimed device needs none.
    """
    status = device.security.status
    if status is None or status.state != SecState.CLAIMED:
        return None
    if _target(device) not in (FirmwareTarget.NRF52840, FirmwareTarget.NRF54):
        return None

    async def unlock() -> None:
        await _connect(device)
        await _send_unlock(device)
        await device.__aexit__(None, None, None)

    return unlock


async def _scan(address: str) -> BLEDevice | None:
    from bleak import BleakScanner  # pylint: disable=import-outside-toplevel

    return await BleakScanner.find_device_by_address(address, timeout=_SCAN_TIMEOUT_S)


async def _find(find: FindDevice, address: str) -> BLEDevice:
    for _ in range(_SCAN_ATTEMPTS):
        found = await find(address)
        if found is not None:
            return found
    raise BLEConnectionError(f"The display {address} was not found")


def _note_reboot(device: Device) -> None:
    # Device wraps OpenDisplayDevice until piece 7 inverts the two; these are its internals.
    keys = device.legacy._redraw_keys()  # pylint: disable=protected-access
    redraw.mark_redrawing(*keys, allowance=REBOOT_ALLOWANCE_S)


async def _connect(device: Device) -> None:
    """Reconnect the caller's ``Device``: ``update()`` closes and reopens the link it was handed."""
    await device.__aenter__()  # pylint: disable=unnecessary-dunder-call


async def _reconnect_quietly(device: Device) -> None:
    try:
        await _connect(device)
    except OpenDisplayError as err:
        _LOGGER.warning("Could not reconnect to %s after a failed update: %s", device.legacy.mac_address, err)


async def _store_for_new_firmware(device: Device, result: UpdateResult) -> UpdateResult:
    """Write the config again when the updated firmware takes it in another form."""
    stored = device.config.cached
    if result.outcome is not UpdateOutcome.UPDATED or stored is None:
        return result
    wanted = config_for_firmware(stored, device.profile.firmware)
    if wanted is stored:
        return result
    try:
        await device.config.write(wanted)
    except OpenDisplayError as err:
        _LOGGER.warning("Could not store the config in the form %s takes: %s", result.version_after, err)
        note = (
            f" Its config is in a form this firmware cannot draw and could not be written again ({err}): "
            "write the config again, for example with `opendisplay migrate`."
        )
    else:
        note = " Its config was stored again in the form this firmware takes."
    return UpdateResult(result.outcome, result.version_before, result.version_after, result.detail + note)


def _slot_version(slot: Any, device: Device) -> str:
    """The slot's version, or READ_IDENT's where the image header says 0.0.0.

    The 3.0.2 nRF release was signed 0.0.0+0 (Firmware_Unified build.sh stamps the version since).
    """
    version = str(slot.version)
    return _version(device.profile.firmware) if version in ("", "0.0.0") else version


def _running(states: list[Any]) -> Any:
    return next((s for s in states if s.active), states[0])


async def _attempt(
    find: FindDevice,
    address: str,
    image: bytes,
    on_progress: Callable[[int, int], None] | None,
    *,
    burst_writes: int | None,
    start: int = 0,
) -> tuple[Any, bytes | None, smp.SmpError | None]:
    """One upload on its own link: (running slot before, hash marked for the test boot, failure).

    ``start`` resumes at that offset. Any SMP failure before the reset is returned, not raised:
    the device keeps its old image.
    """
    async with smp.session(await _find(find, address), burst_writes=burst_writes) as client:
        before = _running(await smp.image_states(client)) if burst_writes is None else None
        try:
            await smp.upload(client, image, start=start, on_progress=on_progress)
            return before, await smp.test_and_reset(client), None
        except smp.SmpError as err:
            return before, None, err


_SMP_DENIED: Final = 11  # MGMT_ERR_EACCESSDENIED


async def _running_after_reboot(device: Device, find: FindDevice, replaced: FirmwareVersion) -> Any:
    """The slot the display runs after the reboot, or ``None`` where it keeps its slots to its owner.

    The image has been sent, so nothing here may refuse the update as ``enable_ota`` does. The
    firmware before the update (``replaced``) gave an unclaimed display SMP, or the image could not
    have been sent; from 3.5 on only the owner gets it. So where an unclaimed display now runs another
    build, a missing SMP service or a denied request is a no. Its version does not tell: development
    builds of 3.5 report 3.0.0. The same goes for a display in claim mode, or one that refuses the
    unlock. Any other failure is raised.
    """
    status = device.security.status
    withheld = status is not None and (
        status.claim_mode or (status.state == SecState.UNCLAIMED and device.profile.firmware != replaced)
    )
    if status is not None and status.state == SecState.CLAIMED:
        # The reboot ended the unlock: a claimed ESP32 refuses SMP (rc 11), a claimed nRF hides it.
        try:
            await _send_unlock(device)
        except (ClaimFirstError, ClaimModeError) as err:
            _LOGGER.debug("%s refused the unlock after its update: %s", device.legacy.mac_address, err)
            withheld = True
    elif withheld and _is_nordic(device):
        # The new image may hide SMP where the old one showed it. A proxy that still has the old table
        # would report "Invalid handle" or nothing at all, not a missing service.
        await _clear_gatt_cache(device)
    await device.__aexit__(None, None, None)
    running: Any = None
    try:
        async with smp.session(await _find(find, device.legacy.mac_address)) as client:
            running = _running(await smp.image_states(client))
    except smp.SmpError as err:
        denied = isinstance(err, smp.SmpNoServiceError) or (
            isinstance(err, smp.SmpRefusedError) and err.rc == _SMP_DENIED
        )
        if not (withheld and denied):
            await _reconnect_quietly(device)
            raise
        _LOGGER.debug("%s did not list its slots after its update: %s", device.legacy.mac_address, err)
    await _connect(device)
    return running


def _judge_by_firmware(device: Device, old: str, replaced: FirmwareVersion, booted: FirmwareVersion) -> UpdateResult:
    """The outcome where the slots cannot be read, from the version and commit the display reported.

    ``replaced`` is from before the update, ``booted`` from the first link after the reboot. ``old``
    is the SMP version, which an ESP32 before 3.1.0 does not report itself (Firmware_Unified#103), so
    only the reported ones are compared. Only a new build that both links after the reboot saw counts
    as an update.
    """
    firmware, status = device.profile.firmware, device.security.status
    now = _version(firmware)
    if booted != replaced and firmware == booted:
        detail = f"The display runs {_build(firmware)} (as it reports itself: its image slots could not be read)."
        if status is not None and status.state == SecState.UNCLAIMED:
            detail += " It may take further updates only from its owner: claim it before the next one."
        return UpdateResult(UpdateOutcome.UPDATED, old, now, detail)
    if booted != replaced and firmware == replaced:  # it ran the new image, then went back
        return UpdateResult(
            UpdateOutcome.ROLLED_BACK, old, old, f"The new image did not stay and the display returned to {old}."
        )
    if firmware != booted:
        return UpdateResult(
            UpdateOutcome.NOT_UPDATED,
            old,
            now,
            f"The outcome is unclear: the display reported {_build(replaced)} before the update, {_build(booted)} "
            f"after the reboot and {_build(firmware)} now, and its image slots could not be read. Check its version "
            "before trying again.",
        )
    return UpdateResult(
        UpdateOutcome.NOT_UPDATED,
        old,
        now,
        f"The image was sent, but the display still reports {_build(firmware)} and its image slots could not be "
        "read: it returned to its old image, or the new one is the same build.",
    )


async def _update_smp(
    device: Device, image: bytes, find: FindDevice, on_progress: Callable[[int, int], None] | None
) -> UpdateResult:
    address = device.legacy.mac_address
    replaced = device.profile.firmware
    unlock = _unlocker(device)
    before: Any = None
    new_hash: bytes | None = None
    failed: smp.SmpError | None
    try:
        before, new_hash, failed = await _attempt(find, address, image, on_progress, burst_writes=None)
    except (smp.SmpError, OpenDisplayError) as err:  # no link, or no SMP service on it
        failed = err if isinstance(err, smp.SmpError) else smp.SmpError(str(err))
    old = _slot_version(before, device) if before is not None else _version(device.profile.firmware)
    # After a stall, go on over a new link in bursts short enough for an ESPHome proxy's queue
    # (reliable up to 16 there, failing at 20+). Firmware with Firmware_Unified #116 (ESP32, 3.1.1 on)
    # keeps the upload across the drop, so each new link resumes where the last one stopped; older
    # firmware refuses the resume and smp.upload() starts over from 0.
    retries = 0
    while isinstance(failed, smp.SmpStallError) and retries < STALL_RETRIES:
        retries += 1
        reached = failed.offset
        _LOGGER.info(
            "The upload to %s stalled (%s); resuming at %d on a new link, %d writes per request",
            address,
            failed,
            reached,
            STALL_BURST_WRITES,
        )
        try:
            if unlock is not None:  # the link that stalled used up the unlock
                await unlock()
            _, new_hash, failed = await _attempt(
                find, address, image, on_progress, burst_writes=STALL_BURST_WRITES, start=reached
            )
        except Exception as err:  # pylint: disable=broad-exception-caught  # bleak and asyncio alike
            failed = smp.SmpStallError(f"Could not open a link for another attempt: {err}", reached)
        if isinstance(failed, smp.SmpStallError) and failed.offset <= reached:
            break  # this link gained nothing: another would not either
    if failed is not None:
        _LOGGER.debug("SMP upload to %s failed", address, exc_info=failed)
        await _reconnect_quietly(device)
        reason = str(failed).rstrip(".")
        return UpdateResult(UpdateOutcome.NOT_UPDATED, old, old, f"{reason}. The display keeps running {old}.")

    _note_reboot(device)
    try:
        await _connect(device)
    except OpenDisplayError as err:
        return UpdateResult(
            UpdateOutcome.NOT_UPDATED,
            old,
            None,
            f"The display did not come back after the reset ({err}). It may still be rebooting: the "
            f"first command it serves will confirm the new image; a reset before that returns it to {old}.",
        )
    await device.legacy.read_ident()  # step 5: confirms the new image
    booted = device.profile.firmware
    running = await _running_after_reboot(device, find, replaced)
    if running is None:
        return _judge_by_firmware(device, old, replaced, booted)

    after = _slot_version(running, device)
    if bytes(running.hash) == new_hash:
        return UpdateResult(UpdateOutcome.UPDATED, old, after, f"The display runs {after}.")
    return UpdateResult(
        UpdateOutcome.ROLLED_BACK,
        old,
        after,
        f"The new image did not start and the display returned to {after}. Its old image is intact.",
    )


async def flash_apploader(
    address: str,
    image: bytes,
    *,
    find_device: FindDevice | None = None,
    on_progress: Callable[[int, int], None] | None = None,
) -> None:
    """Send a ``.gbl`` to a BG22 waiting in its Silicon Labs AppLoader (advertising as ``OTA``).

    ``update()`` calls this after ENTER_DFU. Call it directly for a display already in its
    AppLoader, for example after an interrupted update, where no app connection exists.

    Args:
        address: The display's address (the AppLoader advertises at the same one).
        image: The ``.gbl`` file.
        find_device: Finds the display's ``BLEDevice`` by address; the default scans with bleak.
        on_progress: Called with (bytes sent, total).

    Raises:
        BLEConnectionError: The display was not found.
        OTAError: The transfer failed; the display keeps waiting in its AppLoader.
    """
    total = len(image)

    def percent(pct: float) -> None:
        if on_progress is not None:
            on_progress(int(total * pct / 100), total)

    await perform_silabs_ota(image, await _find(find_device or _scan, address), percent)


async def _update_apploader(
    device: Device, image: bytes, find: FindDevice, on_progress: Callable[[int, int], None] | None
) -> UpdateResult:
    address = device.legacy.mac_address
    old = _version(device.profile.firmware)
    moving = device.profile.firmware["major"] < 3
    try:
        await flash_apploader(address, image, find_device=find, on_progress=on_progress)
    except OTAError as err:
        return UpdateResult(
            UpdateOutcome.WAITING_IN_BOOTLOADER,
            old,
            None,
            f"The transfer failed ({err}). The display waits in its AppLoader (advertising as "
            f"'{_APPLOADER_NAME}'): send the .gbl again.",
        )

    _note_reboot(device)
    try:
        await _connect(device)
    except OpenDisplayError as err:
        if moving and isinstance(err, Sec2KeyRequiredError):
            # A move from 2.x: firmware 3 keeps the 2.x key as its SEC2 key (Firmware_Unified
            # BG22_NVM3_OTA_LAYOUT.md), which a LegacyKey credential does not open.
            return UpdateResult(
                UpdateOutcome.UPDATED,
                old,
                None,
                "The display runs firmware 3 and kept its 2.x key as its 3.x key: connect with the same 16 "
                "bytes as a DeviceKey (or through a key store that has it), then add drive data for its panel "
                "(opendisplay migrate).",
            )
        seen = await find(address)
        if seen is not None and seen.name == _APPLOADER_NAME:
            return UpdateResult(
                UpdateOutcome.WAITING_IN_BOOTLOADER,
                old,
                None,
                f"The new image did not start: the display is back in its AppLoader (advertising as "
                f"'{_APPLOADER_NAME}'). Send a known good .gbl.",
            )
        return UpdateResult(
            UpdateOutcome.NOT_UPDATED, old, None, f"The display did not come back after the transfer ({err})."
        )
    if device.profile.firmware["major"] >= 3:  # 2.x never answers READ_IDENT
        await device.legacy.read_ident()
    after = _version(device.profile.firmware)
    if device.profile.needs_migration:  # a move from 2.x: the config has no drive data yet
        return UpdateResult(
            UpdateOutcome.UPDATED,
            old,
            after,
            f"The display runs {after}. It needs drive data for its panel before it draws "
            "(plan_migration / opendisplay migrate).",
        )
    return UpdateResult(UpdateOutcome.UPDATED, old, after, f"The display runs {after}.")


async def update(
    device: Device,
    image: bytes,
    *,
    method: str | None = None,
    on_progress: Callable[[int, int], None] | None = None,
    find_device: FindDevice | None = None,
) -> UpdateResult:
    """Update a firmware 3.x device over Bluetooth with ``image`` (see the module docstring).

    When the new firmware takes the stored config in another form, the config is written again
    after the update; ``UpdateResult.detail`` says so, or why that write failed.

    Args:
        device: A connected ``Device``; connected again on return where it can be.
        image: The release file for this board's ``ble-ota`` flow (``ReleaseManifest``).
        method: ``"smp"`` or ``"silabs-apploader"``; by default, from the firmware target.
        on_progress: Called with (bytes sent, total).
        find_device: Finds the display's ``BLEDevice`` by address, for the transfer and after the
            reboot. Home Assistant passes its own (``async_ble_device_from_address``); the default
            scans with bleak.

    Raises:
        UpdateRefusedError: The device cannot take this update; nothing was sent.
    """
    target = _check(device, image)
    chosen = method or _METHODS[target]
    if chosen not in (SMP, APPLOADER):
        raise ValueError(f"Unknown update method {chosen!r}")
    await enable_ota(device)
    await device.__aexit__(None, None, None)
    find = find_device or _scan
    if chosen == SMP:
        result = await _update_smp(device, image, find, on_progress)
    else:
        result = await _update_apploader(device, image, find, on_progress)
    return await _store_for_new_firmware(device, result)
