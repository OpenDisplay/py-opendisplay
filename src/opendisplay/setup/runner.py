"""``SetupRun``: perform a setup plan, pausing on requests, saved and resumed as JSON.

Every ``run_until_input`` opens the device afresh, reads where it stands and plans again
(``plan_setup``), so a saved run never repeats a step the device shows as done: a run saved while
asking for a wired install, resumed after the device was updated some other way, goes on from the
3.0 steps (Review Focus 4). Only steps the device cannot show (the backup, the panel check, the
image confirm) are remembered as done.

A claim code is confirmed on the link that asked for it: the run holds that link open across the
``NeedClaimCode`` request. A saved run does not keep it; resuming requires a new selection.

Secrets never enter the saved run: the backup goes to the caller's ``backup_sink`` as it is, and
the run keeps a copy without secrets to configure the device from if its config is lost.
"""

from __future__ import annotations

import asyncio
import dataclasses
import hashlib
import json
import logging
from collections.abc import Awaitable, Callable
from contextlib import AbstractAsyncContextManager, AsyncExitStack
from typing import Any, Final

from epaper_dithering import DitherMode
from PIL import Image, ImageDraw

from .. import redraw
from ..device.config_write import warn_flash_config_counts
from ..display_palettes import IDEAL_PALETTE_FILES, load_palette_file
from ..exceptions import OpenDisplayError
from ..firmware import smp
from ..firmware.install_config import factory_config_record, nrf_package_with_record
from ..firmware.releases import CHIP_BY_IC_TYPE, BoardRelease, ReleaseManifest
from ..firmware.updater import enter_apploader, flash_apploader
from ..firmware.usb_install import UsbInstallError, UsbPorts, install_over_usb
from ..models.config import GlobalConfig
from ..models.config_json import config_from_json, config_to_json
from ..models.enums import ColorScheme
from ..models.firmware import FirmwareVersion
from ..models.firmware_form import config_for_firmware
from ..panels import PanelDatabase, apply_migration, plan_migration, plan_move
from ..protocol.config_serializer import serialize_config
from ..sec2.claim import ClaimFlow, InvalidClaimCode, OwnershipUnconfirmed, claim_time
from ..sec2.errors import ClaimQuarantinedError
from ..sec2.wire import DFLAG_HOLD, SecState
from . import requests as rq
from .configure import strip_secrets, write_and_verify
from .planner import Step, plan_setup
from .state import device_state

_LOGGER = logging.getLogger(__name__)

INSTALL_URL: Final = "https://opendisplay.org/firmware/install/"
RELEASES_URL: Final = "https://github.com/OpenDisplay/Firmware_Unified/releases/tag/"
_REBOOT_ALLOWANCE_S: Final = 180.0
_MAX_STEPS: Final = 24
_FORMAT: Final = 1
_USB_SERIAL_DFU: Final = "adafruit-serial-dfu"
_REMEMBERED: Final = frozenset({Step.BACK_UP, Step.CONFIRM_IMAGE, Step.VERIFY_PANEL, Step.SECRETS})
DeviceFactory = Callable[[], AbstractAsyncContextManager[Any]]
ManifestSource = ReleaseManifest | Callable[[], Awaitable[ReleaseManifest]]
FetchImage = Callable[[str], Awaitable[bytes]]
FindDevice = Callable[[str], Awaitable[Any]]


def _release_firmware(version: str) -> FirmwareVersion | None:
    """The firmware a release tag names (``3.4.0``), or ``None``."""
    parts = version.lstrip("v").split(".")
    if len(parts) < 2 or not all(p.isdigit() for p in parts[:3]):
        return None
    major, minor, patch = (int(p) for p in (parts + ["0"])[:3])
    return FirmwareVersion(major=major, minor=minor, patch=patch, sha="")


class SetupError(OpenDisplayError):
    """The setup cannot go on; the message says why. A saved run can be resumed once fixed."""


def panel_pattern(width: int, height: int, scheme: int | None) -> tuple[Image.Image, tuple[str, ...]]:
    """Vertical bands of every ink the scheme has, and their names left to right.

    The inks are the scheme's idealised palette, so every scheme gets its own bands, the split
    ones included. An unknown scheme gets black and white.
    """
    try:
        known = ColorScheme.from_value(scheme) if scheme is not None else ColorScheme.MONO
    except ValueError:
        known = ColorScheme.MONO
    palette = load_palette_file(IDEAL_PALETTE_FILES[known])
    colours = [ink.nominal or shown for ink, shown in zip(palette.entries, palette.preview_rgb(), strict=True)]
    names = tuple(ink.name or "#" + bytes(colour).hex() for ink, colour in zip(palette.entries, colours, strict=True))
    image = Image.new("RGB", (width, height), (255, 255, 255))
    draw = ImageDraw.Draw(image)
    step = width // len(colours)
    for i, colour in enumerate(colours):
        right = width - 1 if i == len(colours) - 1 else (i + 1) * step - 1
        draw.rectangle((i * step, 0, right, height - 1), fill=colour)
    return image, names


class SetupRun:  # pylint: disable=too-many-instance-attributes
    """One setup or upgrade of one device. Make it with :meth:`start` or :meth:`from_json`."""

    def __init__(  # pylint: disable=too-many-arguments
        self,
        *,
        want_key: bool | None,
        rotate_legacy_key: bool,
        backup_sink: Callable[[bytes], None],
        manifest: ManifestSource | None,
        fetch_image: FetchImage | None,
        find_device: FindDevice | None,
        usb_ports: UsbPorts | None = None,
    ) -> None:
        self.want_key = want_key
        self.rotate_legacy_key = rotate_legacy_key
        self._sink = backup_sink
        self._manifest_source = manifest
        self._manifest: ReleaseManifest | None = manifest if isinstance(manifest, ReleaseManifest) else None
        self._fetch = fetch_image
        self._find = find_device
        self._usb_ports = usb_ports
        self._usb_port: str | None = None  # the answer to NeedUsbPort, until the install runs
        self._usb_declined = False  # NeedUsbPort answered None: ask for the wired install instead
        self._db: PanelDatabase | None = None  # per run: read once, from the release when it can
        self._done: set[Step] = set()
        self._backup: dict[str, Any] | None = None  # without secrets
        self._board: str | None = None
        self._panel: int | None = None
        self._accepted: set[str] = set()
        self._claim_code: str | None = None
        self._confirming = False
        self._selection: tuple[str, float] | None = None
        self._live: tuple[AsyncExitStack, Any] | None = None  # the claim link and its device
        self._live_flow: Any = None
        self._stop_pending = False
        self._verify_owed = False  # the run wrote a config; its panel check is still to come
        #: The request the run waits for, or ``None``.
        self.pending: rq.Request | None = None
        #: The confirmation the user declined, which stopped the run; cleared when it runs again.
        self.stopped: str | None = None
        #: Whether the device is set up.
        self.finished = False
        #: The planner's text keys for the device as last seen.
        self.notes: tuple[str, ...] = ()
        #: Called with each step just before it runs (a step that pauses runs again on resume).
        self.on_step: Callable[[Step], None] | None = None
        #: Optional live UI for selection, input and verification on this step's connection.
        self.on_claim: Callable[[ClaimFlow], Awaitable[None]] | None = None
        #: Called with the percentage (0-100) of an install over USB sent so far.
        self.on_progress: Callable[[float], None] | None = None

    # ── making, saving, answering ────────────────────────────────────────────

    @classmethod
    def start(  # pylint: disable=too-many-arguments
        cls,
        *,
        want_key: bool | None,
        backup_sink: Callable[[bytes], None],
        manifest: ManifestSource | None = None,
        fetch_image: FetchImage | None = None,
        find_device: FindDevice | None = None,
        rotate_legacy_key: bool = True,
        usb_ports: UsbPorts | None = None,
    ) -> SetupRun:
        """A new run.

        Args:
            want_key: Claim the device (``True``), use it without a key (``False``), or ask
                (``None``: an open device then pauses on ``NeedKeyChoice``).
            backup_sink: Receives the 2.x config backup, with its secrets, as JSON bytes. The
                run never writes it anywhere else.
            manifest: The release to install from a 2.x device (``ReleaseManifest.parse``), or
                an async callable returning it, called once and only for a 2.x device.
            fetch_image: Returns a release file's bytes by name, for an install over Bluetooth.
            find_device: Finds the display's ``BLEDevice`` by address (Home Assistant passes its
                own); needed for an install over Bluetooth.
            rotate_legacy_key: Replace a 2.x key on a claimed device.
            usb_ports: Where serial ports are found and opened (``SerialxPorts`` for local ones);
                with it, a board whose 3.0 install is a USB serial DFU (2.x nRF52840) asks for
                its port (``NeedUsbPort``) and is installed by the run, without the website.
        """
        return cls(
            want_key=want_key,
            rotate_legacy_key=rotate_legacy_key,
            backup_sink=backup_sink,
            manifest=manifest,
            fetch_image=fetch_image,
            find_device=find_device,
            usb_ports=usb_ports,
        )

    def to_json(self) -> str:
        """The run as JSON, without the claim link and without secrets."""
        return json.dumps(
            {
                "format": _FORMAT,
                "want_key": self.want_key,
                "rotate_legacy_key": self.rotate_legacy_key,
                "done": sorted(step.value for step in self._done),
                "backup": self._backup,
                "board": self._board,
                "panel": self._panel,
                "accepted": sorted(self._accepted),
                "pending": rq.to_dict(self.pending) if self.pending is not None else None,
                "stopped": self.stopped,
                "stop_pending": self._stop_pending,
                "verify_owed": self._verify_owed,
                "usb_port": self._usb_port,
                "usb_declined": self._usb_declined,
                "finished": self.finished,
                "notes": list(self.notes),
            }
        )

    @classmethod
    def from_json(  # pylint: disable=too-many-arguments
        cls,
        data: str,
        *,
        backup_sink: Callable[[bytes], None],
        manifest: ManifestSource | None = None,
        fetch_image: FetchImage | None = None,
        find_device: FindDevice | None = None,
        usb_ports: UsbPorts | None = None,
    ) -> SetupRun:
        """A run ``to_json`` saved; the callables are the caller's again.

        Raises:
            ValueError: Not a saved run, or another format.
        """
        doc = json.loads(data)
        if doc.get("format") != _FORMAT:
            raise ValueError(f"Unsupported saved setup run format {doc.get('format')!r}")
        run = cls.start(
            want_key=doc["want_key"],
            backup_sink=backup_sink,
            manifest=manifest,
            fetch_image=fetch_image,
            find_device=find_device,
            rotate_legacy_key=doc["rotate_legacy_key"],
            usb_ports=usb_ports,
        )
        run._done = {Step(value) for value in doc["done"]}
        run._backup = doc["backup"]
        run._board = doc["board"]
        run._panel = doc["panel"]
        run._accepted = set(doc["accepted"])
        if doc["pending"] and doc["pending"]["kind"] not in ("gesture", "claim_code", "claim_selection"):
            run.pending = rq.from_dict(doc["pending"])
        run.stopped = doc["stopped"]
        run._stop_pending = doc["stop_pending"]
        run._verify_owed = doc.get("verify_owed", False)
        run._usb_port = doc.get("usb_port")
        run._usb_declined = doc.get("usb_declined", False)
        run.finished = doc["finished"]
        run.notes = tuple(doc["notes"])
        return run

    def answer(self, request: rq.Request | None, value: Any) -> None:  # pylint: disable=too-many-branches
        """Answer the pending ``request``; the next ``run_until_input`` goes on from it.

        Raises:
            ValueError: ``request`` is not the pending one.
        """
        if isinstance(request, (rq.NeedClaimSelection, rq.NeedClaimCode)) and request is not self.pending:
            raise ValueError("Stale claim response")
        if request is None or request != self.pending:
            raise ValueError(f"{request!r} is not the pending request ({self.pending!r})")
        self.pending = None
        if isinstance(request, rq.NeedKeyChoice):
            self.want_key = bool(value)
        elif isinstance(request, rq.NeedBoardChoice):
            self._board = str(value)
        elif isinstance(request, rq.NeedPanelChoice):
            self._panel = int(value)
        elif isinstance(request, rq.NeedClaimSelection):
            if value is True:
                self._selection = (request.uid, claim_time())
            else:
                self.stopped, self._stop_pending = "claim_selection", True
        elif isinstance(request, rq.NeedClaimCode):
            self._claim_code = str(value)
        elif isinstance(request, rq.NeedUsbPort):
            if value is None:
                self._usb_declined = True
            else:
                self._usb_port = str(value)
        elif isinstance(request, rq.NeedConfig):
            if not isinstance(value, GlobalConfig):
                raise ValueError("NeedConfig takes a GlobalConfig")
            self._backup = config_to_json(strip_secrets(value))
        elif isinstance(request, rq.NeedConfirmation):
            if value:
                self._accepted.add(f"{request.reason}:{request.subject}")
                if request.reason == "panel_ok":
                    self._done.add(Step.VERIFY_PANEL)
            else:
                self.stopped, self._stop_pending = request.reason, True
        # NeedWiredInstall needs no value: the device shows what was done.

    # ── running ──────────────────────────────────────────────────────────────

    async def run_until_input(self, device_factory: DeviceFactory) -> rq.Request | None:
        """Go on until the run needs an answer (the request), finishes, or was stopped (``None``).

        Args:
            device_factory: Opens the device, connected: ``opendisplay.connect(...)`` or the
                caller's own; called again for every step.

        Raises:
            OwnershipUnconfirmed: Call again to await live verification when ``confirming_claim``
                is true, or use ``abort_claim()`` to leave the connection.
            SetupError: The setup cannot go on (see the message); the run can be saved and resumed.
        """
        if self._stop_pending:
            self._stop_pending = False
            return None
        self.stopped = None
        if self._live:
            retry = await self._finish_claim()
            if retry:
                self.pending = retry
                return retry
        last: Step | None = None
        for _ in range(_MAX_STEPS):
            async with AsyncExitStack() as stack:
                try:
                    dev = await self._open_for_step(stack, device_factory)
                    step, request = await self._next(dev, stack.aclose)
                finally:
                    self._selection = None
                if isinstance(request, rq.NeedClaimCode):
                    self._live = (stack.pop_all(), dev)
            if step is None or request is not None:
                self.pending = request
                return request
            if step is last and step not in _REMEMBERED:
                raise SetupError(f"The step '{step.value}' did not take; the device still needs it")
            last = step
        raise SetupError("The setup did not finish within its step limit")

    async def _open_for_step(self, stack: AsyncExitStack, device_factory: DeviceFactory) -> Any:
        """Allow one reconnect if the claim is still finishing when a panel check is due."""
        for attempt in range(2):
            dev = await stack.enter_async_context(device_factory())
            status = dev.security.status
            if not (
                self._verify_owed
                and Step.VERIFY_PANEL not in self._done
                and status is not None
                and status.claim_mode
                and status.state == SecState.CLAIMED
            ):
                return dev
            await stack.aclose()
            if attempt == 0:
                await asyncio.sleep(1)  # firmware keeps claim mode active for a 500 ms flush
        raise SetupError("The display is still leaving claim mode. Resume setup after it restarts to check the panel.")

    async def _next(self, dev: Any, close: Callable[[], Awaitable[None]]) -> tuple[Step | None, rq.Request | None]:
        """Plan from the device and perform the first step not done: (step, request)."""
        profile = dev.profile
        legacy = profile.firmware["major"] < 3
        status = dev.security.status
        state = device_state(firmware=profile.firmware, ident=profile.ident, sec_status=status, advertisement=None)
        plan = plan_setup(
            state=state,
            profile=None if legacy else profile,
            sec_status=status,
            want_key=self.want_key,
            rotate_legacy_key=self.rotate_legacy_key,
        )
        self.notes = plan.notes
        steps = plan.steps
        if self._verify_owed and Step.VERIFY_PANEL not in steps and Step.VERIFY_PANEL not in self._done:
            # HOLD skips the setup screen. Keep the check owed until we can draw a pattern
            # after claiming or leaving claim mode without a key.
            if not (status is not None and status.claim_mode and status.dflags & DFLAG_HOLD):
                steps = (Step.VERIFY_PANEL, *(steps or (Step.DONE,)))
        if not steps:
            if "claim_choice" in plan.notes:
                return None, rq.NeedKeyChoice()
            self.finished = True
            return None, None
        step = next((s for s in steps if s not in self._done), Step.DONE)
        if step is Step.DONE:
            self.finished = True
            return None, None
        if self.on_step is not None:
            self.on_step(step)
        request = await self._perform(step, dev, close)
        if request is None and step in _REMEMBERED:
            self._done.add(step)
        return step, request

    async def _perform(  # pylint: disable=too-many-return-statements
        self, step: Step, dev: Any, close: Callable[[], Awaitable[None]]
    ) -> rq.Request | None:
        if step is Step.BACK_UP:
            self._back_up(dev)
            return None
        if step is Step.INSTALL_3_0:
            return await self._install(dev, close)
        if step is Step.CONFIRM_IMAGE:
            await dev.legacy.read_ident()
            return None
        if step is Step.USE_WITHOUT_KEY:
            await dev.security.use_without_key()
            return None
        if step is Step.CONFIGURE_DISPLAY:
            return await self._configure(dev)
        if step is Step.VERIFY_PANEL:
            return await self._verify(dev)
        if step is Step.CLAIM:
            if self.on_claim is not None:
                await self.on_claim(await dev.security.claim())
                return None
            return await self._claim(dev)
        if step is Step.ROTATE_KEY:
            await dev.security.rotate_key()
            return None
        return None  # SECRETS: entered by the caller once claimed; nothing for the run to write

    # ── the steps ────────────────────────────────────────────────────────────

    def _back_up(self, dev: Any) -> None:
        config = dev.config.cached
        if config is not None:
            self._sink(json.dumps(config_to_json(config), indent=2).encode())
            self._backup = config_to_json(strip_secrets(config))

    async def _release(self) -> ReleaseManifest:
        if self._manifest is None:
            if self._manifest_source is None or isinstance(self._manifest_source, ReleaseManifest):
                raise SetupError("Installing 3.0 needs the release manifest (SetupRun.start(manifest=...))")
            self._manifest = await self._manifest_source()
        return self._manifest

    async def _panel_db(self) -> PanelDatabase:
        """The release's drive database when this run has a release and a fetcher, else the bundled one."""
        if self._db is None:
            manifest = self._manifest
            if manifest is None and self._fetch is not None and callable(self._manifest_source):
                try:
                    manifest = self._manifest = await self._manifest_source()
                except Exception as err:  # pylint: disable=broad-exception-caught  # offline: the bundled copy
                    _LOGGER.warning("Release manifest not read (%s); using the bundled drive presets", err)
            if manifest is not None and self._fetch is not None:
                self._db = await PanelDatabase.for_release(manifest, self._fetch)
            else:
                self._db = PanelDatabase.load()
            _LOGGER.debug("Drive presets: %s", self._db.source)
        return self._db

    async def _choose_board(self, dev: Any) -> BoardRelease | rq.NeedBoardChoice:
        await self._release()
        assert self._manifest is not None
        if self._board is not None:
            chosen = self._manifest.board(self._board)
            if chosen is None:
                raise SetupError(f"The release has no board {self._board!r}")
            return chosen
        config = dev.config.cached
        chip = CHIP_BY_IC_TYPE.get(config.system.ic_type) if config is not None else None
        boards = self._manifest.boards_for_chip(chip) if chip is not None else list(self._manifest.boards)
        if len(boards) == 1:
            return boards[0]
        return rq.NeedBoardChoice(candidates=tuple(b.board for b in boards))

    async def _install(self, dev: Any, close: Callable[[], Awaitable[None]]) -> rq.Request | None:
        board = await self._choose_board(dev)
        if isinstance(board, rq.NeedBoardChoice):
            return board
        assert self._manifest is not None
        if not board.from_2x_files:
            if self._usb_ports is not None and board.usb_install_protocol == _USB_SERIAL_DFU and not self._usb_declined:
                return await self._install_over_usb(self._usb_ports, board, dev, close)
            return rq.NeedWiredInstall(
                board=board.board,
                files=board.usb_install_files,
                protocol=board.usb_install_protocol,
                erases_config=board.usb_install_erases_config,
                url=INSTALL_URL,
                release_url=RELEASES_URL + self._manifest.version,
            )
        if board.from_2x_protocol == "silabs-apploader" and f"no_rollback:{board.board}" not in self._accepted:
            return rq.NeedConfirmation(
                reason="no_rollback",
                subject=board.board,
                detail="A BG22 has no old image to return to: if the new image does not start, it waits in "
                "its AppLoader (advertising as 'OTA') for a .gbl, and without USB only a debugger recovers it.",
            )
        image = await self._image(board.from_2x_files[0])
        address = dev.legacy.mac_address
        keys = dev.legacy._redraw_keys()  # pylint: disable=protected-access
        if self._find is None:
            raise SetupError("Installing over Bluetooth needs find_device (SetupRun.start(find_device=...))")
        if board.from_2x_protocol == "silabs-apploader":
            await enter_apploader(dev.legacy)  # 2.x: reboots into the AppLoader
            await close()
            await flash_apploader(address, image, find_device=self._find)
        else:  # mcumgr-smp: Firmware_NRF54 1.1.x serves SMP in its app
            await close()
            async with smp.session(await self._find(address)) as client:
                await smp.upload(client, image)
                await smp.test_and_reset(client)
        redraw.mark_redrawing(*keys, allowance=_REBOOT_ALLOWANCE_S)
        return None

    async def _install_over_usb(
        self, ports: UsbPorts, board: BoardRelease, dev: Any, close: Callable[[], Awaitable[None]]
    ) -> rq.Request | None:
        """Ask for the board's USB port, then install 3.0 through its bootloader (2.x app: touch first)."""
        if self._usb_port is None:
            found = await ports.list_ports()
            return rq.NeedUsbPort(
                board=board.board,
                candidates=tuple(p.device for p in found if p.serial_number),
                erases_config=board.usb_install_erases_config,
            )
        packages = [await self._image(name) for name in board.usb_install_files]
        packages, burned = await self._with_install_config(board, packages)
        keys = dev.legacy._redraw_keys()  # pylint: disable=protected-access
        port, self._usb_port = self._usb_port, None  # a failed install asks for the port again
        await close()  # the board resets: no Bluetooth link to it is left open
        try:
            await install_over_usb(ports, port=port, packages=packages, on_progress=self.on_progress)
        except UsbInstallError as err:
            raise SetupError(f"The USB install did not finish: {err}") from err
        self._verify_owed = self._verify_owed or burned  # the run wrote a config: check it on the panel
        redraw.mark_redrawing(*keys, allowance=_REBOOT_ALLOWANCE_S)
        return None

    async def _with_install_config(self, board: BoardRelease, packages: list[bytes]) -> tuple[list[bytes], bool]:
        """The packages with the backup burned into the last one, where it can be; and whether it is.

        The first boot stores an install-time config and skips claim mode (Firmware_Unified 3.4,
        ``factory_config``), so the display comes back configured. Only for a run that uses it
        without a key, from the backup planned for the release's
        firmware, and never with drive data the user has not accepted yet: then the install goes
        without it and the 3.0 steps configure it over Bluetooth, as before.
        """
        area = board.usb_install_factory_config
        firmware = _release_firmware(self._manifest.version) if self._manifest is not None else None
        if area is None or area.image_base is None or self.want_key is not False or self._backup is None:
            return packages, False
        if firmware is None:
            return packages, False
        config = config_from_json(self._backup)
        plan = plan_move(config, await self._panel_db(), panel_ic_type=self._panel, firmware=firmware)
        subject = f"{plan.panel_ic_type:#06x}" if plan.panel_ic_type is not None else ""
        if plan.blocked or (plan.needs_confirmation and f"untested_panel:{subject}" not in self._accepted):
            return packages, False
        config = config_for_firmware(apply_migration(config, plan) if plan.needed else config, firmware)
        try:
            last = nrf_package_with_record(packages[-1], area, factory_config_record(config, area.size))
        except ValueError as err:
            _LOGGER.warning("The config is not installed with the firmware (%s); it is written afterwards", err)
            return packages, False
        warn_flash_config_counts(config)
        return [*packages[:-1], last], True

    async def _image(self, name: str) -> bytes:
        if self._fetch is None:
            raise SetupError("Installing 3.0 needs fetch_image (SetupRun.start(fetch_image=...))")
        image = await self._fetch(name)
        artefact = self._manifest.artefact(name) if self._manifest is not None else None
        if artefact is not None and hashlib.sha256(image).hexdigest() != artefact.sha256:
            raise SetupError(f"{name} does not match the release manifest's SHA-256; not sent")
        return image

    @staticmethod
    def _for_device(dev: Any, config: GlobalConfig) -> GlobalConfig:
        """The saved backup (already without secrets) as this device stores it.

        A claimed device keeps its own key: the backup goes without its 0x27. An unclaimed one
        stores the 0x27 in its unclaimed form (show-key flag cleared), which ``strip_secrets``
        gave it already.
        """
        if dev.security.sec2_session_open:
            return dataclasses.replace(config, security_config=None)
        return config

    async def _configure(self, dev: Any) -> rq.Request | None:
        profile = dev.profile
        start: GlobalConfig | None = dev.config.cached if profile.configured else None
        from_backup = start is None and self._backup is not None
        if from_backup:
            assert self._backup is not None
            start = self._for_device(dev, config_from_json(self._backup))
        if start is None:
            return rq.NeedConfig()
        plan = plan_migration(start, profile, await self._panel_db(), panel_ic_type=self._panel)
        if plan.blocked:
            return rq.NeedPanelChoice(reason=plan.reason)
        subject = f"{plan.panel_ic_type:#06x}" if plan.panel_ic_type is not None else ""
        if plan.needs_confirmation and f"untested_panel:{subject}" not in self._accepted:
            return rq.NeedConfirmation(reason="untested_panel", detail=plan.reason, subject=subject)
        config = config_for_firmware(apply_migration(start, plan) if plan.needed else start, dev.profile.firmware)
        stored = dev.config.cached
        if stored is not None and serialize_config(stored) == serialize_config(config):
            self._done.add(Step.CONFIGURE_DISPLAY)  # nothing to write; the device says otherwise
            return None
        await write_and_verify(dev, config)
        self._verify_owed = True
        return None

    async def _verify(self, dev: Any) -> rq.Request:
        status = dev.security.status
        if status is not None and status.claim_mode:
            # Claim mode refuses every command that draws (SECURITY_V2 section 7): the panel
            # check is the device's own setup screen, which shows SETUP MODE and its ID.
            name = dev.legacy.device_name
            return rq.NeedConfirmation(
                reason="panel_ok",
                detail="Does the display show SETUP MODE" + (f" and the ID {name}?" if name else "?"),
            )
        profile = dev.profile
        image, names = panel_pattern(profile.width or 400, profile.height or 300, profile.color_scheme)
        try:
            await dev.display.show(image, dither_mode=DitherMode.NONE)
        except ClaimQuarantinedError as exc:
            return rq.NeedConfirmation(reason="quarantine", detail=str(exc))
        return rq.NeedConfirmation(
            reason="panel_ok",
            detail="The display shows bands, left to right: " + ", ".join(names) + ". Do they look right?",
        )

    async def _claim(self, dev: Any) -> rq.Request:
        status = dev.security.status
        if not status:
            raise SetupError("Compatible SEC2 firmware required")
        if self._selection is None:
            return rq.NeedClaimSelection(status.uid.hex())
        uid, selected = self._selection
        if uid != status.uid.hex():
            raise SetupError("Selected display changed")
        flow = await dev.security.claim(selected_at=selected)
        if uid != flow.uid.hex():
            raise SetupError("Selected display changed")
        refusal = await flow.start()
        if refusal:
            raise SetupError(f"Claim unavailable ({refusal.reason.name}, wait {refusal.wait_s}s)")
        self._live_flow = flow
        return rq.NeedClaimCode(remaining_s=flow.remaining)

    @property
    def confirming_claim(self) -> bool:
        """The previous submission is awaiting its final result on the live setup link."""
        return self._confirming

    async def abort_claim(self) -> None:
        """Close the live setup link when the input UI is dismissed."""
        if self._live:
            stack, _ = self._live
            self._live = None
            self._claim_code = None
            self._confirming = False
            self.pending = None
            try:
                await self._live_flow.abort()
            finally:
                self._live_flow = None
                await stack.aclose()

    async def _finish_claim(self) -> rq.NeedClaimCode | None:
        """Keep the same connection and transaction open through corrections."""
        assert self._live
        stack, _ = self._live
        flow = self._live_flow
        code, self._claim_code = self._claim_code, None
        if code is None and not self._confirming:
            return rq.NeedClaimCode(remaining_s=flow.remaining, retry=bool(flow.attempts))
        try:
            try:
                verified = await flow.wait_for_verification() if self._confirming else await flow.submit(code)
            except InvalidClaimCode:
                return rq.NeedClaimCode(remaining_s=flow.remaining, retry=True)
            if not verified:
                return rq.NeedClaimCode(remaining_s=flow.remaining, retry=True)
        except OwnershipUnconfirmed:
            if flow.reconciling:
                self._confirming = True
            else:
                await self.abort_claim()
            raise
        except BaseException:
            await self.abort_claim()
            raise
        self._confirming = False
        self._live = self._live_flow = None
        await stack.aclose()
        return None
