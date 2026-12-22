"""The new entry point: ``opendisplay.connect()`` returning a ``Device`` with a profile.

``Device`` wraps today's ``OpenDisplayDevice`` and delegates to it; nothing about that class
changes. On entry it reads the firmware version, the stored config and, on firmware 3.0 and
up, the identity, and builds a ``DeviceProfile`` from them. A caller that kept the config from an
earlier connection can hand it to ``connect()`` instead of having it read again.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from contextlib import suppress
from typing import TYPE_CHECKING, Literal

from epaper_dithering import DitherMode

from .. import redraw
from ..credentials import DeviceKey
from ..encoding import compress_image_data
from ..encoding.compression import FIRMWARE_ZLIB_WINDOW_BITS
from ..encoding.hold import hold_unchanged
from ..encoding.layout import SCHEME_PLANES, scheme_geometry
from ..exceptions import (
    AuthenticationRequiredError,
    DriveEtagMismatchError,
    IdentNotSupportedError,
    InvalidResponseError,
    NoStoredConfigError,
    NotPermittedError,
    OpenDisplayTimeoutError,
)
from ..firmware import updater
from ..firmware.releases import can_roll_back
from ..models.enums import FitMode, RefreshMode, Rotation
from ..models.ident import IDENT_MIN_MAJOR
from ..models.permissions import config_for_write
from ..models.profile import DeviceProfile, build_profile, find_drive_mode
from ..panels import MigrationPlan, PanelDatabase, plan_migration
from ..partial import PartialState, _generate_etag
from ..protocol.config_parser import parse_config_response
from ..sec2.claim import claim_time
from ..sec2.keystore import KeyStore, PendingClaim
from ..sec2.wire import SecState
from ..transport.connection import disconnect_link
from .channel import FrameLimitError
from .drive_write import (
    RectWrite,
    drive_frame_key,
    drive_write,
    load_state_mode,
    mode_scheme,
    paste_region,
    plan_rect,
    region_rect,
)
from .facade import OpenDisplayDevice
from .imaging import DriveModeImage, prepare_drive_mode
from .security import SecurityView, lan_psk

if TYPE_CHECKING:
    from bleak.backends.device import BLEDevice
    from PIL import Image

    from ..encoding.rect import Rect
    from ..models.config import GlobalConfig
    from ..models.firmware import FirmwareVersion
    from ..models.ident import DeviceIdent
    from ..models.panel_drive import DisplayMode
    from ..transport.base import Transport
    from .stores import QualifiedStoreView

_LOGGER = logging.getLogger(__name__)

ONLY_WIRED_RECOVERY_WARNING = (
    "This config turns off the factory-reset pattern on a claimed display that has no reset pin: "
    "if its key is lost, only a wired reflash recovers it"
)

# Spectra and some other panels redraw for about 30 s after a config write and answer nothing
# meanwhile; the read-back retries every 10 s, 9 times. Each attempt first waits out its own
# command timeout (5 s), so it gives up after about 2.5 minutes at most.

_DRIVE_ETAG_MIN_PROTO_MINOR = 5  # protocol 2.5: 0x0085 flag ETAG, checked before any panel I/O


async def _read_config(legacy: OpenDisplayDevice) -> GlobalConfig:
    """Read the stored config leniently and hand it to ``legacy``.

    A config without a display packet parses to ``displays=[]`` with every other packet kept
    (firmware 3.0 stores a write as sent), so a repair can keep them. ``legacy`` gets the config,
    and capabilities only when display 0 can describe them: not for a config without displays,
    and not for a 0x20 colour scheme the legacy enum lacks. ``OpenDisplayDevice`` itself stays
    strict.

    Raises:
        NoStoredConfigError: The device has no config.
        ConfigParseError: The config cannot be parsed even leniently.
    """
    # Device wraps OpenDisplayDevice until piece 7 inverts the two; these are its internals.
    raw = await legacy._read_config_bytes()  # pylint: disable=protected-access
    config = parse_config_response(raw, require_display=False)
    legacy._adopt_config(config)  # pylint: disable=protected-access
    return config


def _display_records(config: GlobalConfig) -> list[tuple[int, int, int, int]]:
    return [(d.panel_ic_type, d.pixel_width, d.pixel_height, d.color_scheme) for d in config.displays]


def _known_config_matches(config: GlobalConfig, ident: DeviceIdent | None) -> bool:
    """Whether a config kept from an earlier connection can stand in for reading it again.

    READ_IDENT repeats each display's panel, size and colour scheme (opendisplay_protocol.h,
    0x0046), the fields a frame is drawn for, so a kept config that disagrees with it is stale.
    Without an identity (firmware 2.x, or no answer) there is nothing to compare it with.
    """
    if ident is None:
        return True
    return _display_records(config) == [
        (d.panel_ic_type, d.pixel_width, d.pixel_height, d.color_scheme) for d in ident.displays
    ]


class ConfigView:
    """The device's stored config: the last one read or written, and reading and writing it."""

    def __init__(self, device: Device) -> None:
        self._device = device
        self._cached: GlobalConfig | None = None

    @property
    def cached(self) -> GlobalConfig | None:
        """The last config read or written; ``None`` when the device has none."""
        return self._cached

    def _adopt(self, config: GlobalConfig) -> None:
        """Take a config the caller kept from an earlier connection, as if it had been read."""
        self._device.legacy._adopt_config(config)  # pylint: disable=protected-access
        self._cached = config

    async def read(self) -> GlobalConfig:
        """Read the stored config from the device.

        Raises:
            NoStoredConfigError: The device has no config.
        """
        try:
            config = await _read_config(self._device.legacy)
        except NoStoredConfigError:
            self._cached = None
            raise
        self._cached = config
        return config

    def plan_migration(self, db: PanelDatabase | None = None, *, experimental: bool = True) -> MigrationPlan:
        """What the cached config needs before a firmware 3.0 device can draw (no I/O).

        ``experimental=False`` leaves the preset's experimental modes out (see
        ``opendisplay.panels.plan_migration``).

        Raises:
            NotPermittedError: Presets are not offered for this display (third-party firmware, or a
                read-only config; opendisplay_protocol.h § 11.7).
        """
        if not self._device.profile.permissions.presets:
            raise NotPermittedError(
                "Presets and drive data are not offered for this display: "
                + ("it runs third-party firmware" if self._device.profile.third_party else "its config is read-only")
            )
        return plan_migration(self.cached, self._device.profile, db or PanelDatabase.load(), experimental=experimental)

    async def write(self, config: GlobalConfig) -> None:
        """Write ``config`` to the device, then refresh the profile from the device.

        The device may redraw its panel after storing a config (Spectra panels take about 30 s)
        and answers nothing meanwhile. The write notes that redraw (``opendisplay.redraw``), so the
        read-back's replies are waited for, up to ``REDRAW_ALLOWANCE_S``.

        The 0x02 ``firmware_flags`` byte follows the display (``config_for_write``): kept as read on
        third-party firmware, a copied THIRD_PARTY bit cleared on OpenDisplay firmware.

        Raises:
            OpenDisplayTimeoutError: The device stayed silent after the write. The write itself
                was acknowledged; only the read-back is missing.
            ConfigReadOnlyError: The stored config is read-only; nothing was sent.
            NotPermittedError: A third-party display and a config with presets or drive packets.
        """
        profile = self._device.profile
        config = config_for_write(config, self.cached, profile.firmware, profile.ident)
        if config.security_config is not None and config.security_config.only_wired_recovery:
            status = self._device.security.status
            if status is not None and status.state == SecState.CLAIMED:
                _LOGGER.warning(ONLY_WIRED_RECOVERY_WARNING)
        await self._device.legacy.write_config(config)
        await self._device.refresh()

    async def clear(self) -> None:
        """Erase the device's stored config (CONFIG_CLEAR), then refresh the profile from the device.

        A claimed firmware 3.0 device keeps its reset-pin settings (the 0x27 packet).

        Raises:
            ConfigClearError: The device refused; its config is unchanged.
        """
        await self._device.legacy.clear_config()
        self._cached = None
        await self._device.refresh()


class DisplayView:
    """Drawing on the device's display."""

    def __init__(self, device: Device) -> None:
        self._device = device

    def drive_mode(self, name: str) -> DisplayMode:
        """Display 0's drive mode called ``name`` (case-insensitive), as the config declares it. No I/O.

        Raises:
            ValueError: ``name`` is "fast" or "partial" (reached through the refresh mode or a
                PartialState), or a name the device's config does not declare.
        """
        return find_drive_mode(self._device.config.cached, name)

    def nominal_colours(self, mode: DisplayMode) -> bool:
        """Whether a multi-pass mode's palette is nominal rather than measured on this unit."""
        config = self._device.config.cached
        if mode.passes <= 1 or config is None:
            return False
        return any(
            c.mode_index == mode.mode_index and c.instance_number == mode.instance_number and not c.measured
            for c in config.display_calibrations
        )

    async def show(  # pylint: disable=too-many-arguments
        self,
        image: Image.Image,
        *,
        mode: str | None = None,
        refresh_mode: RefreshMode = RefreshMode.FULL,
        dither_mode: DitherMode = DitherMode.BURKES,
        serpentine: bool = True,
        exposure: float = 1.0,
        saturation: float = 1.0,
        fit: FitMode = FitMode.CONTAIN,
        rotate: Rotation = Rotation.ROTATE_0,
        compress: bool = True,
        use_measured_palettes: bool = True,
        state: PartialState | None = None,
        region: Literal["auto"] | tuple[int, int, int, int] | None = "auto",
        progress_callback: Callable[[int, int], None] | None = None,
    ) -> int | None:
        """Draw ``image``, in a config-declared drive mode when ``mode`` names one.

        Without ``mode`` this is ``OpenDisplayDevice.upload_image`` with the same options
        (``use_measured_palettes`` is then the device's own setting). With ``mode`` the image is
        encoded for that mode (every pass of a multi-pass mode) off the event loop and sent with
        CMD_DRIVE_WRITE_START. Options the drive-mode path cannot honour (tone, gamut) are not
        parameters; ``OpenDisplayDevice.upload_image`` still has them.

        ``state`` is the caller's record of what the display shows, one per display, shared with
        ``upload_image`` and kept across connections. After a single-pass mode write on firmware
        that checks drive-write etags (protocol minor 5) it holds the frame now shown and its
        etag. Against that frame, a mode that draws on a rectangle (``DisplayMode.ext.takes_rect``)
        sends only the rectangle around what changed, and a mode with hold codes
        (``DisplayMode.ext.hold_mask``) only the pixels that changed; either claims the etag.
        When the panel shows something else (a reboot, another host's write) the device refuses
        the claim and the whole frame is sent instead. A built-in controller that lost its record
        of the glass asks for it: the frame is sent in the config's load-state mode, then the
        rectangle.

        ``region`` (with ``mode`` only) picks what of the panel the write may change. ``"auto"``
        is the rectangle around what changed, as above. ``(x, y, w, h)``, in frame pixels (the
        panel's own orientation, after any rotation), changes only that area: the rest of the
        image is ignored and the panel keeps the frame in ``state`` there. The write itself is
        the rectangle around what changed inside the area, widened to the mode's
        ``rect_align``, or the whole frame where no rectangle can be sent. Without a frame in
        ``state`` (none drawn yet, a multi-pass mode, older firmware) the whole image is
        drawn. ``None`` never sends a rectangle.

        Returns:
            The panel temperature the device reported for a mode upload (``None`` when unknown),
            or ``None`` without ``mode``.

        Raises:
            ValueError: See ``drive_mode``; ``region`` without ``mode``, outside the panel, or
                on a display whose frame layout is not linear. Raised before any I/O.
            PriorConflictError: A changed pixel needs a colour the hold mode cannot draw; raised
                before any I/O.
            DriveModeSubstitutedError: The device runs another mode; nothing was uploaded.
            DriveModeUnavailableError: The named mode is absent from the device's active drive
                set. The stored config may have changed since it was read.
        """
        legacy = self._device.legacy
        if mode is None and region != "auto":
            raise ValueError("region applies to a drive mode write; name the mode")
        if mode is None:
            await legacy.upload_image(
                image,
                refresh_mode=refresh_mode,
                dither_mode=dither_mode,
                compress=compress,
                serpentine=serpentine,
                exposure=exposure,
                saturation=saturation,
                fit=fit,
                rotate=rotate,
                state=state,
                progress_callback=progress_callback,
            )
            return None
        config = self._device.config.cached
        self.drive_mode(mode)  # an unknown name, before the region and the (slow) encode
        if isinstance(region, tuple):
            assert config is not None and config.displays  # drive_mode() found display 0
            region_rect(region, config.displays[0])
        assert config is not None
        prepared = await asyncio.to_thread(
            prepare_drive_mode,
            image,
            config,
            mode,
            use_measured_palettes=use_measured_palettes,
            dither_mode=dither_mode,
            serpentine=serpentine,
            exposure=exposure,
            saturation=saturation,
            fit=fit,
            rotate=rotate,
        )
        return await self.show_prepared(
            prepared,
            refresh_mode=refresh_mode,
            compress=compress,
            state=state,
            region=region,
            progress_callback=progress_callback,
        )

    async def show_prepared(  # pylint: disable=too-many-arguments
        self,
        prepared: DriveModeImage,
        *,
        refresh_mode: RefreshMode = RefreshMode.FULL,
        compress: bool = True,
        state: PartialState | None = None,
        region: Literal["auto"] | tuple[int, int, int, int] | None = "auto",
        progress_callback: Callable[[int, int], None] | None = None,
    ) -> int | None:
        """Send an image ``prepare_drive_mode`` encoded, in its drive mode.

        The sending half of ``show(mode=...)``, with the same ``refresh_mode``, ``compress``,
        ``state``, ``region`` and ``progress_callback``. The frames may have been encoded from a
        config kept from an earlier connection: the mode is looked up again in the config read on
        this one, and frames for a mode it no longer declares, or declares differently, are refused.

        Returns:
            The panel temperature the device reported (``None`` when unknown).

        Raises:
            ValueError: The device has no such mode now, or defines it differently, so the frames
                must be prepared again; or ``region`` is outside the panel or on a display whose
                frame layout is not linear. Raised before any I/O.
            PriorConflictError: A changed pixel needs a colour the hold mode cannot draw; raised
                before any I/O.
            DriveModeSubstitutedError: The device runs another mode; nothing was uploaded.
            DriveModeUnavailableError: The prepared image's mode is absent from the device's
                active drive set. The stored config may have changed since it was read.
        """
        mode = self.drive_mode(prepared.mode.name)
        if mode != prepared.mode:
            raise ValueError(
                f"The frames were encoded for another definition of drive mode '{mode.name}' than the "
                "device has now; prepare them again"
            )
        config = self._device.config.cached
        assert config is not None and config.displays  # drive_mode() found display 0
        area = region_rect(region, config.displays[0]) if isinstance(region, tuple) else None
        return await self._write_mode(
            mode,
            prepared.frames,
            state,
            refresh=refresh_mode,
            compress=compress,
            progress_callback=progress_callback,
            region=area,
            rects=region is not None,
        )

    async def _write_mode(  # pylint: disable=too-many-arguments,too-many-locals
        self,
        mode: DisplayMode,
        frames: bytes,
        state: PartialState | None,
        *,
        refresh: RefreshMode,
        compress: bool,
        progress_callback: Callable[[int, int], None] | None,
        region: Rect | None = None,
        rects: bool = True,
    ) -> int | None:
        """Send encoded ``frames`` in ``mode``: a rectangle or only the changed pixels when ``state`` allows.

        ``region`` limits the change to that area of the panel; ``rects=False`` never sends a rectangle.
        """
        legacy = self._device.legacy
        config = self._device.config.cached
        assert config is not None and config.displays
        display = config.displays[0]
        # Device wraps OpenDisplayDevice until piece 7 inverts the two; these are its internals.
        uploader = legacy._uploader  # pylint: disable=protected-access
        compressed = compress and uploader.supports_compression
        ident = self._device.profile.ident
        keeps_frame = (
            state is not None
            and mode.passes == 1
            and ident is not None
            and ident.proto_minor >= _DRIVE_ETAG_MIN_PROTO_MINOR
        )
        scheme = mode_scheme(mode, display)
        key = drive_frame_key(display, scheme)
        prior = (
            state.last_image if keeps_frame and state is not None and state.etag and state.frame_key == key else None
        )
        claim = state.etag if prior is not None and state is not None else None
        if region is not None and prior is not None:
            frames = paste_region(mode, display, frames, prior, region)
        rect = await asyncio.to_thread(plan_rect, mode, display, frames, prior) if prior is not None and rects else None
        held = (
            rect is None
            and prior is not None
            and mode.ext is not None
            and bool(mode.ext.hold_mask)
            and not display.plane_invert  # an inverted plane would need inverted hold codes
            and SCHEME_PLANES.get(scheme, 1) == 1
        )
        new_etag = _generate_etag() if keeps_frame else None
        if state is not None:
            state.invalidate()  # whatever happens now, the panel no longer shows the old frame for sure

        async def send(
            write: DisplayMode, data: bytes, old: int | None, *, at: Rect | None = None, name: int | None = new_etag
        ) -> tuple[int | None, bool]:
            def zipped() -> bytes:
                return compress_image_data(data, level=6, window_bits=FIRMWARE_ZLIB_WINDOW_BITS)

            stream = await asyncio.to_thread(zipped) if compressed else None
            async with legacy._transaction():  # pylint: disable=protected-access
                await legacy._confirm_panel_upload_disarmed()  # pylint: disable=protected-access
                return await drive_write(
                    uploader,
                    legacy._channel,  # pylint: disable=protected-access
                    write,
                    data,
                    stream=stream,
                    refresh=refresh,
                    progress_callback=progress_callback,
                    old_etag=old,
                    new_etag=name,
                    rect=at,
                )

        result: tuple[int | None, bool] | None = None
        if rect is not None:
            result = await self._send_rect(send, mode, rect, prior, claim, config, display.color_scheme)
        elif held and prior is not None and mode.ext is not None:
            cells = scheme_geometry(
                display.frame_layout, display.color_scheme, display.pixel_width, display.pixel_height
            ).cells
            ext = mode.ext
            data = (await asyncio.to_thread(hold_unchanged, frames, prior, ext, cells=cells)).frame
            with suppress(DriveEtagMismatchError):
                result = await send(mode, data, claim)
        if result is None:
            if rect is not None or held:
                _LOGGER.info("The panel no longer shows the prior frame; sending '%s' in full", mode.name)
            result = await send(mode, frames, None)
        temp_c, committed = result
        if state is not None and committed and new_etag is not None:
            state.commit(new_etag, frames, display.pixel_width, display.pixel_height, frame_key=key)
        return temp_c

    @staticmethod
    async def _send_rect(  # pylint: disable=too-many-arguments
        send: Callable[..., Awaitable[tuple[int | None, bool]]],
        mode: DisplayMode,
        rect: RectWrite,
        prior: bytes | None,
        claim: int | None,
        config: GlobalConfig,
        display_scheme: int,
    ) -> tuple[int | None, bool] | None:
        """Draw ``rect`` over the claimed frame; ``None`` when the device refuses the claim.

        A built-in controller that lost its record of the glass (a power cut) refuses a FAST
        rectangle while keeping the claimed etag, asking for the prior: it is sent in the
        load-state mode, naming the same etag, and the rectangle is tried once more. A claim
        that is really stale is refused again on the load-state write.
        """
        with suppress(DriveEtagMismatchError):
            return await send(mode, rect.data, claim, at=rect.rect)
        load = load_state_mode(config.display_modes, mode, display_scheme)
        if load is None or prior is None:
            return None
        _LOGGER.info("The display asks for the frame it shows; sending it in '%s'", load.name)
        with suppress(DriveEtagMismatchError):
            await send(load, prior, claim, name=claim)
            return await send(mode, rect.data, claim, at=rect.rect)
        return None


class FirmwareView:
    """Updating the device's firmware over Bluetooth (firmware 3.x; ``opendisplay.firmware``)."""

    def __init__(self, device: Device) -> None:
        self._device = device

    @property
    def can_roll_back(self) -> bool:
        """Whether this device returns to its old image by itself when a new one never starts.

        ESP32, nRF52840 and nRF54 keep the old image in a second slot; a BG22 has none and falls
        back into its AppLoader instead. Tell the user before an update on a device without it.
        """
        return can_roll_back(self._device.profile.target)

    async def enable_ota(self) -> None:
        """Unlock updates where the firmware needs it (a claimed device; a BG22 reboots into its AppLoader)."""
        await updater.enable_ota(self._device)

    async def update(
        self,
        image: bytes,
        *,
        method: str | None = None,
        on_progress: Callable[[int, int], None] | None = None,
        find_device: updater.FindDevice | None = None,
    ) -> updater.UpdateResult:
        """Update to ``image``; see :func:`opendisplay.firmware.update`."""
        return await updater.update(
            self._device, image, method=method, on_progress=on_progress, find_device=find_device
        )


class Device:
    """A connected OpenDisplay device. Use as ``async with opendisplay.connect(...) as dev``.

    Attributes:
        config: The stored config.
        firmware: Firmware updates over Bluetooth (``update()``, ``can_roll_back``).
        legacy: The wrapped ``OpenDisplayDevice``, for everything not yet on the new surface.
            Its config is the one read on entry. When that config has no display, or its
            display has a colour scheme the legacy API does not know, ``legacy`` has no
            capabilities:
            ``legacy.width`` raises "capabilities unknown", and ``legacy.upload_image()`` raises
            ``ImageEncodingError`` naming the scheme (no display at all: ``RuntimeError``).
            Use ``profile`` for what the device is. After a ``refresh()`` that finds the
            device changed, ``legacy`` can still hold the previous config (when the device now
            has none) or the previous capabilities; ``config.cached`` and ``profile`` are current.
    """

    def __init__(
        self,
        legacy: OpenDisplayDevice,
        security: SecurityView | None = None,
        *,
        known_config: GlobalConfig | None = None,
        claim_selected_at: float | None = None,
    ) -> None:
        self._claim_selected_at = claim_selected_at
        self._claim_uid: bytes | None = None
        self._recovery: Literal["restart", "next"] | None = None
        self.legacy = legacy
        self._known_config = known_config
        self.security = security if security is not None else SecurityView(legacy)
        self.config = ConfigView(self)
        self.display = DisplayView(self)
        self.firmware = FirmwareView(self)
        self.security.config_view = self.config  # whether the key is shown on the panel
        self._profile: DeviceProfile | None = None
        self.legacy._on_action_config = self._adopt_action_config  # pylint: disable=protected-access

    def _adopt_action_config(self, config: GlobalConfig | None) -> None:
        """Keep the views current when an action edit commits through the facade."""
        self.config._cached = config  # pylint: disable=protected-access
        if (profile := self._profile) is not None:
            self._profile = build_profile(profile.firmware, config, profile.ident, ident_missing=profile.ident_missing)

    @property
    def stores(self) -> QualifiedStoreView:
        """Qualified image stores, available after explicit discovery."""
        return self.legacy.stores

    @property
    def profile(self) -> DeviceProfile:
        """What the device is, as read on entry or by the last ``refresh()``."""
        if self._profile is None:
            raise RuntimeError("Device is not connected; use it as `async with opendisplay.connect(...)`")
        return self._profile

    async def refresh(self, firmware: FirmwareVersion | None = None) -> DeviceProfile:
        """Re-read the firmware version, config and identity, and rebuild the profile.

        The three reads are separate commands, each holding the device's command lock, not one
        transaction. Two concurrent refreshes interleave harmlessly; the last to finish wins.
        A malformed identity reply is logged and the profile is built without the identity
        (``ident_missing=True``), as ``opendisplay info`` does; link errors propagate.
        """
        if firmware is None:
            firmware = await self.legacy.read_firmware_version()
        config = await self._read_config()
        ident, ident_missing = await self._read_ident(firmware)
        self._profile = build_profile(firmware, config, ident, ident_missing=ident_missing)
        return self._profile

    async def _read_config(self) -> GlobalConfig | None:
        try:
            return await self.config.read()
        except NoStoredConfigError:
            return None

    async def _config_on_entry(self, ident: DeviceIdent | None) -> GlobalConfig | None:
        """The config handed to ``connect()``, on the first entry only and if it still fits; else read.

        Used once: any later entry (``update()`` reconnecting after the reboot, a caller entering
        again) reads the config, since the library may have changed it in between.
        """
        known, self._known_config = self._known_config, None
        if known is not None:
            if _known_config_matches(known, ident):
                self.config._adopt(known)  # pylint: disable=protected-access
                return known
            _LOGGER.debug("%s: the kept config no longer fits READ_IDENT; reading it", self.legacy.mac_address)
        return await self._read_config()

    async def _read_ident(self, firmware: FirmwareVersion) -> tuple[DeviceIdent | None, bool]:
        """The identity, and whether a device that should answer READ_IDENT did not."""
        if firmware["major"] < IDENT_MIN_MAJOR:
            return None, False
        try:
            return await self.legacy.read_ident(), False
        except IdentNotSupportedError:
            return None, True
        except (InvalidResponseError, FrameLimitError) as err:
            _LOGGER.warning("Ignoring an unusable identity reply from %s: %s", self.legacy.mac_address, err)
            return None, True

    async def _first_read(self) -> FirmwareVersion:
        """The firmware version; a silence with no redraw noted says the display may be redrawing."""
        try:
            return await self.legacy.read_firmware_version()
        except OpenDisplayTimeoutError as err:
            if redraw.remaining(*self.legacy._redraw_keys()):  # pylint: disable=protected-access
                raise
            raise type(err)(f"{err} {redraw.REDRAW_HINT}") from err

    def select_claim(
        self, selected_at: float, uid: bytes, *, recovery: Literal["restart", "next"] | None = None
    ) -> None:
        """Pin a known target before entering this direct BLE connection."""
        if len(uid) != 8 or self._claim_selected_at is not None:
            raise ValueError("Select one full eight-byte UID before connecting")
        self._claim_selected_at = selected_at
        self._claim_uid = uid
        self._recovery = recovery

    async def _enter_claim_selection(self, selected_at: float) -> None:
        """Open the link and prepare the selection; leave no link behind on failure."""
        try:
            await self.legacy.__aenter__()  # pylint: disable=unnecessary-dunder-call
        except asyncio.CancelledError:
            # A cancellation during notification setup can leave a live client.
            transport = self.legacy._connection  # pylint: disable=protected-access
            if transport is not None:
                await disconnect_link(transport, 0)
            raise
        try:
            await self.security.prepare_selection(selected_at, self._claim_uid, self._recovery)
        except BaseException:
            await self.__aexit__(None, None, None)
            raise

    async def __aenter__(self) -> Device:
        if self._claim_selected_at is not None:
            remaining = self._claim_selected_at + 180 - claim_time()
            if not 0 < remaining <= 180:
                raise OpenDisplayTimeoutError("Invalid or expired claim selection")
            deadline = asyncio.timeout(remaining)
            try:
                async with deadline:
                    await self._enter_claim_selection(self._claim_selected_at)
            except TimeoutError as err:
                # Only this deadline: a caller's own timeout arrives as a cancellation and passes through.
                if not deadline.expired():
                    raise
                raise OpenDisplayTimeoutError("Claim timed out") from err
            return self
        await self.legacy.__aenter__()
        try:
            try:
                firmware = await self._first_read()
            except AuthenticationRequiredError:
                # Firmware_Silabs 2.x with encryption on answers even the version only in a session.
                if not await self.security.open_legacy_session():
                    raise
                firmware = await self._first_read()
            ident, ident_missing = await self._read_ident(firmware)
            await self.security.establish(firmware["major"], ident)
            config = await self._config_on_entry(ident)
            self._profile = build_profile(firmware, config, ident, ident_missing=ident_missing)
        except BaseException:
            with suppress(Exception):
                await self.legacy.__aexit__(None, None, None)
            raise
        return self

    async def __aexit__(self, *exc: object) -> None:
        if not await self.security.close_claim():
            await self.legacy.__aexit__(None, None, None)


def connect(  # pylint: disable=too-many-arguments
    address: str | None = None,
    *,
    name: str | None = None,
    ble_device: BLEDevice | None = None,
    transport: Transport | None = None,
    host: str | None = None,
    port: int | None = None,
    tls: bool = False,
    psk: bytes | None = None,
    encryption_key: bytes | None = None,
    uid: bytes | None = None,
    mac: str | None = None,
    timeout: float = 10.0,
    key_store: KeyStore | None = None,
    pending_claim: PendingClaim | None = None,
    claim_selected_at: float | None = None,
    rotate_legacy_key: bool = True,
    config: GlobalConfig | None = None,
) -> Device:
    """Describe a device to connect to. Use as ``async with opendisplay.connect(...) as dev``.

    Nothing is sent until the ``async with`` is entered. A device without a stored config
    connects; its profile says ``configured=False``.

    Args:
        address: BLE MAC address.
        name: BLE device name, resolved by a scan (instead of ``address``).
        ble_device: BLEDevice from the caller's scanner (e.g. Home Assistant).
        transport: A transport built by the caller.
        host: IP address or hostname for a LAN connection.
        port: TCP port for a LAN connection.
        tls: Use TLS-PSK on the LAN connection.
        psk: TLS pre-shared key, used as given. Without it, it is derived from the display's key.
        encryption_key: The device's key: a ``LegacyKey`` (firmware 2.x), a ``DeviceKey``
            (firmware 3.0, SEC2), or plain bytes, tried with whichever scheme the device speaks.
        uid: The 8-byte UID (SEC_STATUS) of a claimed firmware 3.0 display, for ``tls=True``. Needed
            unless ``mac`` finds it in ``key_store``. A plain ``encryption_key`` is taken as a 2.x
            key when the UID is unknown.
        mac: The display's Bluetooth address, for ``tls=True``: the index of its record in
            ``key_store``, if the store keeps it under the address.
        timeout: Link operation timeout in seconds.
        key_store: Where firmware 3.0 device keys live: tried on connect (at most three), and
            where a claim or a rotation keeps its new key. See ``opendisplay.sec2.keystore``.
        claim_selected_at: Original claim_time() before opening the direct BLE link. Skip normal profile reads.
        pending_claim: Recover only this stored transaction on its original UID over BLE.
        rotate_legacy_key: Rotate a key that a 3.0 device migrated from 2.x to a
            device-generated one after the first session (needs ``key_store``; default True).
        config: The device's config as ``config.cached`` gave it on an earlier connection, to
            use instead of reading it again: a config read is a long burst of notifications, of
            which a Bluetooth proxy can lose some. Used on entering only if the displays
            READ_IDENT reports still match it, and only on the first entry. The caller decides
            when it is stale: drop it when the device advertises its reboot flag, which firmware
            raises after a reboot and, on most targets, after a config change.

    Raises:
        ValueError: If not exactly one addressing mode is given, as for ``OpenDisplayDevice``.
        Sec2Error: The UID or the device key for ``tls=True`` is missing, or ``uid`` contradicts the
            stored record.
    """
    if host is not None and tls and psk is None:
        psk = lan_psk(encryption_key, key_store, uid, mac)
    legacy = OpenDisplayDevice(
        mac_address=address,
        device_name=name,
        ble_device=ble_device,
        transport=transport,
        host=host,
        port=port,
        tls=tls,
        psk=psk,
        # A SEC2 key never goes to the 2.x layer (its renewal and its own TLS-PSK derivation are 2.x).
        encryption_key=None if isinstance(encryption_key, DeviceKey) else encryption_key,
        timeout=timeout,
        auto_interrogate=False,
        auto_authenticate=False,
    )
    security = SecurityView(
        legacy,
        credential=encryption_key,
        key_store=key_store,
        pending_claim=pending_claim,
        rotate_legacy_key=rotate_legacy_key,
    )
    return Device(legacy, security, known_config=config, claim_selected_at=claim_selected_at)
