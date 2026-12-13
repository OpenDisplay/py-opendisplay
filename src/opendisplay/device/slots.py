"""Image slot commands and the pending PRELOAD state for one connection."""

from __future__ import annotations

import asyncio
import logging
import math
from collections.abc import Callable
from contextlib import suppress
from functools import partial
from typing import TYPE_CHECKING

from epaper_dithering import DbsParams, DitherMode
from PIL import Image

from .. import redraw
from ..exceptions import (
    AuthenticationError,
    ClaimModeError,
    ConfigParseError,
    FlashNamedPreloadError,
    FrameTooLongError,
    InvalidResponseError,
    NamedStoreCommitError,
    NamedStoreStartError,
    OpenDisplayConnectionError,
    OpenDisplayError,
    OpenDisplayTimeoutError,
    ProtocolError,
    SlotStoreNotSupportedError,
)
from ..models.config import GlobalConfig
from ..models.enums import FitMode, RefreshMode, Rotation
from ..models.ident import DeviceIdent
from ..models.slots import (
    FlashInfo,
    FlashSlot,
    FlashSlotAvailability,
    FlashSlotDetail,
    FlashSlotRole,
    FlashSlotState,
    FlashStoreDiagnostic,
    FlashStoreStatus,
)
from ..protocol.commands import CommandCode, build_direct_write_end_command
from ..protocol.config_parser import iter_config_packets, parse_config_response
from ..protocol.config_serializer import calculate_config_crc
from ..protocol.slots import (
    FLASH_ERASE_ALL,
    FLASH_INFO_MIN_PROTO_MINOR,
    FLASH_LIST_HEADER_SIZE,
    FLASH_LIST_PAGE_SIZE,
    FLASH_NAMED_MIN_PROTO_MINOR,
    FLASH_SLOT_RECORD_SIZE,
    build_flash_display_command,
    build_flash_erase_command,
    build_flash_info_command,
    build_flash_list_command,
    build_flash_named_preload_command,
    build_flash_preload_command,
    build_flash_slot_detail_command,
    build_named_store_start_command,
    parse_flash_info,
    parse_flash_list,
    parse_flash_slot_detail,
    parse_flash_store_diagnostic,
    validate_flash_named_preload_response,
    validate_flash_slot_response,
    validate_named_store_completion,
    validate_named_store_end_response,
    validate_named_store_start_response,
    validate_slot_index,
)
from ..sec2.errors import Sec2Error
from ..transport import BLEConnection
from .channel import SecureChannel
from .imaging import _ImagePreparation, prepare_multipass
from .named_store import (
    NAMED_STORE_ACK_TIMEOUT,
    NAMED_STORE_COMMIT_TIMEOUT,
    NamedStoreIdentity,
    NamedStorePayload,
    NamedStorePlan,
    NamedStoreResult,
    NamedStoreUnavailableError,
    NamedStoreUnconfirmedError,
    NamedStoreVerificationError,
    check_replacement,
    diagnostic_message,
    replay_config_evidence,
    store_identity_changes,
)
from .transaction import CommandLock, serialized
from .upload import ArmedUpload, Uploader

_ATT_HEADER_SIZE = 3
_CARD_ERASE_TIMEOUT = 120.0
_LOGGER = logging.getLogger(__name__)


def slot_write_timeout(info: FlashInfo) -> float:
    """Allow one full stride erase or card file reservation before the ACK."""
    return max(10.0, info.slot_stride / 4096 * 0.4 + 20.0)


def require_slot(info: FlashInfo, slot: int | None = None) -> None:
    """Check that the store is mounted and that the index, if given, exists."""
    if not info.mounted:
        raise ProtocolError("Image slot store is not mounted")
    if slot is not None:
        validate_slot_index(slot)
        if slot >= info.slot_count:
            raise ValueError(f"Slot {slot} is outside the device's range of {info.slot_count} slots")


class SlotStore:
    """Perform slot exchanges under the device's command lock."""

    def __init__(self, channel: SecureChannel) -> None:
        self._channel = channel
        self.needs_disarm = False

    async def info(self, ident: DeviceIdent | None, timeout: float) -> FlashInfo:
        """Probe the store with an admitted INFO exchange."""
        if ident is not None and ident.proto_minor < FLASH_INFO_MIN_PROTO_MINOR:
            raise SlotStoreNotSupportedError(
                f"Image slot store is not supported by protocol 2.{ident.proto_minor} (requires 2.4)"
            )
        await self._channel.write(build_flash_info_command())
        try:
            with redraw.no_wait():  # firmware before unknown-opcode replies can stay silent
                response = await self._channel.read(timeout)
        except OpenDisplayTimeoutError as err:
            message = "Image slot store is not supported (no FLASH_INFO reply)"
            if isinstance(err.__cause__, OpenDisplayTimeoutError):
                # The channel wraps a timeout to report a refusal it discarded.
                message += f": {err}"
            raise SlotStoreNotSupportedError(message) from err
        return parse_flash_info(response)

    async def list_slots(self, info: FlashInfo, timeout: float) -> list[FlashSlot]:
        """Read all slots in fixed-size pages, checking length and cursor."""
        require_slot(info)
        slots: list[FlashSlot] = []
        for start in range(0, info.slot_count, FLASH_LIST_PAGE_SIZE):
            expected = min(FLASH_LIST_PAGE_SIZE, info.slot_count - start)
            mtu_unknown = await self._check_page_budget(expected)
            await self._channel.write(build_flash_list_command(start if start else None))
            try:
                response = await self._channel.read(timeout)
            except OpenDisplayTimeoutError as err:
                if mtu_unknown:
                    raise type(err)(f"{err}; the connection's MTU may be too small for the FLASH_LIST reply") from err
                raise
            page = parse_flash_list(response)
            if len(page) != expected or any(record.index != start + offset for offset, record in enumerate(page)):
                raise InvalidResponseError(
                    f"FLASH_LIST read failure at slot {start}: expected {expected} consecutive records, got {len(page)}"
                )
            slots.extend(page)
        return slots

    async def _check_page_budget(self, count: int) -> bool:
        """Check the page budget and report whether the BLE MTU is unknown."""
        size = FLASH_LIST_HEADER_SIZE + count * FLASH_SLOT_RECORD_SIZE
        return await self._check_response_budget(size, "FLASH_LIST page")

    async def _check_response_budget(self, size: int, name: str) -> bool:
        """Check the available payload space including the active session envelope."""
        budget, mtu_unknown = await self.frame_budget()
        frame_size = size + self._channel.response_overhead()
        if frame_size > budget:
            raise ProtocolError(
                f"{name} requires {frame_size} bytes in one frame "
                f"(BLE ATT MTU {frame_size + _ATT_HEADER_SIZE} or greater); "
                f"the connection can carry {budget} bytes"
            )
        return mtu_unknown

    async def frame_budget(self) -> tuple[int, bool]:
        """Return the current frame budget and whether BLE did not report its MTU."""
        transport = self._channel.transport
        budget = transport.max_frame
        mtu_unknown = False
        if isinstance(transport, BLEConnection):
            mtu = await transport.get_att_mtu()
            mtu_unknown = mtu is None
            if mtu is not None:
                budget = min(budget, mtu - _ATT_HEADER_SIZE)
        return budget, mtu_unknown

    async def detail(self, slot: int, timeout: float) -> FlashSlotDetail:
        """Read one physical index without arming or scanning its payload."""
        await self._check_response_budget(20, "FLASH_SLOT_DETAIL")
        await self._channel.write(build_flash_slot_detail_command(slot))
        return parse_flash_slot_detail(await self._channel.read(timeout), slot)

    async def diagnostic(self, timeout: float) -> FlashStoreDiagnostic:
        """Read backend status, including on an unmounted store."""
        await self._check_response_budget(5, "FLASH_SLOT_DETAIL diagnostic")
        await self._channel.write(build_flash_slot_detail_command())
        return parse_flash_store_diagnostic(await self._channel.read(timeout))

    async def writable_detail(self, slot: int, timeout: float) -> FlashSlotDetail:
        """Require indexed support and leave unavailable metadata to diagnosis."""
        try:
            detail = await self.detail(slot, timeout)
        except (AuthenticationError, ClaimModeError, FrameTooLongError, Sec2Error):
            raise
        except (ProtocolError, OpenDisplayTimeoutError) as err:
            raise NamedStoreUnavailableError(f"Indexed detail at slot {slot} is unavailable ({err})") from err
        if detail.availability == FlashSlotAvailability.READ_ONLY:
            raise NamedStoreUnavailableError("The image store is mounted read-only")
        return detail

    async def find_named_destination(
        self, info: FlashInfo, plan: NamedStorePlan, slot: int | None, timeout: float, *, restart: bool
    ) -> list[FlashSlotDetail]:
        """Check the exact range against complete LIST and fresh indexed observations."""
        records = await self.list_slots(info, timeout)
        count = 1 if info.backend == 1 else plan.mode.passes
        if slot is None:
            reusable = (FlashSlotState.FREE,) if info.backend == 1 else (FlashSlotState.FREE, FlashSlotState.WRITING)
            slot = next(
                (
                    start
                    for start in range(len(records) - count + 1)
                    if all(entry.state in reusable for entry in records[start : start + count])
                ),
                None,
            )
            if slot is None:
                message = (
                    "A multi-pass image needs one free SD slot"
                    if count == 1
                    else f"A multi-pass image needs {count} adjacent slots"
                )
                raise ProtocolError(message)
        require_slot(info, slot)
        if slot + count > info.slot_count:
            raise ValueError(f"A multi-pass image needs {count} adjacent slots starting at {slot}")
        details = [await self.writable_detail(index, timeout) for index in range(slot, slot + count)]
        if any(
            detail.state != record.state or (record.digest is not None and detail.digest != record.digest)
            for detail, record in zip(details, records[slot : slot + count], strict=True)
        ):
            raise ProtocolError("FLASH_LIST and indexed detail disagree; rediscover the destination")
        check_replacement(details, info, plan, restart=restart)
        return details

    async def named_preload(self, slot: int, plan: NamedStorePlan, timeout: float, *, restart: bool) -> None:
        """A lost write or reply can leave an ordinary or multi-pass storage arm pending."""
        mode = plan.mode
        command = build_flash_named_preload_command(slot, mode.mode_index, restart=restart)
        self.needs_disarm = True
        await self._channel.write(command)
        validate_flash_named_preload_response(
            await self._channel.read(timeout), slot, mode.mode_index, mode.passes, restart=restart
        )

    async def named_start(self, info: FlashInfo, slot: int, plan: NamedStorePlan, digest: int) -> None:
        """Send one guarded START and spend the arm only after its exact ACK."""
        mode = plan.mode
        await self._channel.write(
            build_named_store_start_command(
                slot, mode.mode_index, mode.passes, digest, uncompressed_size=plan.total if plan.compress else None
            )
        )
        validate_named_store_start_response(
            await self._channel.read(slot_write_timeout(info)), mode.mode_index, mode.passes
        )
        self.mark_arm_spent()

    async def erase(self, info: FlashInfo, slot: int | None, ack_timeout: float) -> None:
        """Erase one slot or all slots."""
        require_slot(info, slot)
        timeout = slot_write_timeout(info) if slot is not None else info.slot_count * 0.4 + 20.0
        if info.backend is not None:
            timeout = max(timeout, _CARD_ERASE_TIMEOUT)
        await self._channel.write(build_flash_erase_command(slot))
        validate_flash_slot_response(
            await self._channel.read(max(timeout, ack_timeout)),
            CommandCode.FLASH_ERASE,
            FLASH_ERASE_ALL if slot is None else slot,
        )

    async def preload(self, info: FlashInfo, slot: int | None, timeout: float) -> None:
        """Arm a stored upload, or confirm that the connection is disarmed."""
        frame = build_flash_preload_command(slot)
        was_pending = self.needs_disarm
        if slot is not None:
            require_slot(info, slot)
            # A write or reply may be lost even when the device has armed the slot.
            self.needs_disarm = True
        await self._channel.write(frame)
        response = await self._channel.read(timeout)
        if response == b"\xff\x4a":
            if slot is None:
                raise SlotStoreNotSupportedError(
                    "PRELOAD disarm is not supported (FLASH_PRELOAD refused); arm clearance is unconfirmed"
                )
            # A rejected arm leaves the prior state unchanged.
            self.needs_disarm = was_pending
        validate_flash_slot_response(response, CommandCode.FLASH_PRELOAD, slot)
        if slot is None:
            self.needs_disarm = False

    def mark_arm_spent(self) -> None:
        """Record a START reply that proves the arm was taken."""
        self.needs_disarm = False

    async def display(self, info: FlashInfo, slot: int, timeout: float) -> None:
        """Queue a slot for display."""
        require_slot(info, slot)
        await self._channel.write(build_flash_display_command(slot))
        validate_flash_slot_response(await self._channel.read(timeout), CommandCode.FLASH_DISPLAY, slot)


class SlotStoreCommands(CommandLock, _ImagePreparation):  # pylint: disable=too-many-public-methods
    """Slot operations on the device facade's shared channel and command lock."""

    if TYPE_CHECKING:
        TIMEOUT_ACK: float
        _ident: DeviceIdent | None

        @property
        def _slots(self) -> SlotStore: ...

        @property
        def _uploader(self) -> Uploader: ...

        @property
        def _channel(self) -> SecureChannel: ...

        @serialized
        async def _read_config_bytes(self, *, retry: bool = True) -> bytes:  # pylint: disable=unused-argument
            """Read the current stored config bytes."""

        @serialized
        async def read_ident(self) -> DeviceIdent:
            """Read the current device identity."""

        async def _learn_frame_layout_support(self) -> None: ...

    @serialized
    async def flash_info(self) -> FlashInfo:
        """Read image store geometry, including a normal response for an unmounted store.

        Raises SlotStoreNotSupportedError if the firmware does not implement the store.
        """
        return await self._slots.info(self._ident, self.TIMEOUT_ACK)

    @serialized
    async def flash_list(self) -> list[FlashSlot]:
        """List every slot in order. Requires a mounted store and enough link MTU for each page."""
        return await self._slots.list_slots(await self.flash_info(), self.TIMEOUT_ACK)

    @serialized
    async def flash_slot_detail(self, slot: int) -> FlashSlotDetail:
        """Read indexed role, identity and playback availability on a supported backend."""
        ident = await self.read_ident()
        self._require_named_minor(ident)
        info = await self._slots.info(ident, self.TIMEOUT_ACK)
        require_slot(info, slot)
        return await self._slots.detail(slot, self.TIMEOUT_ACK)

    @serialized
    async def flash_store_diagnostic(self) -> FlashStoreDiagnostic:
        """Read backend status for multi-pass image storage."""
        self._require_named_minor(await self.read_ident())
        return await self._slots.diagnostic(self.TIMEOUT_ACK)

    @staticmethod
    def _require_named_minor(ident: DeviceIdent) -> None:
        if ident.proto_minor < FLASH_NAMED_MIN_PROTO_MINOR:
            raise NamedStoreUnavailableError(
                f"Multi-pass image storage requires protocol 2.{FLASH_NAMED_MIN_PROTO_MINOR} or later"
            )

    async def _diagnose_named_store(self, slots: SlotStore, cause: OpenDisplayError) -> NamedStoreUnavailableError:
        try:
            diagnostic = await slots.diagnostic(self.TIMEOUT_ACK)
        except (AuthenticationError, ClaimModeError, FrameTooLongError, OpenDisplayConnectionError, Sec2Error):
            raise
        except OpenDisplayError:
            return NamedStoreUnavailableError(f"{cause}. Store diagnostic unavailable")
        config = None
        if diagnostic.status == FlashStoreStatus.MAP_ONLY_CHANGE:
            with suppress(ProtocolError, OpenDisplayTimeoutError):
                config = parse_config_response(await self._read_config_bytes(retry=False))
        return NamedStoreUnavailableError(f"{cause}. {diagnostic_message(diagnostic, config)}", diagnostic)

    async def _discover_named_store(self, slots: SlotStore, ident: DeviceIdent) -> FlashInfo:
        info = await slots.info(ident, self.TIMEOUT_ACK)
        if info.backend not in (None, 1):
            raise NamedStoreUnavailableError(f"Unknown image store backend {info.backend}")
        try:
            if not info.mounted or not info.slot_count or not info.slot_stride or not info.capacity:
                raise NamedStoreUnavailableError("Image store is not mounted with usable geometry")
            await slots.writable_detail(0, self.TIMEOUT_ACK)
        except (AuthenticationError, ClaimModeError, FrameTooLongError, OpenDisplayConnectionError, Sec2Error):
            raise
        except OpenDisplayError as err:
            raise (await self._diagnose_named_store(slots, err)) from err
        return info

    async def _warn_named_config_change(self, proposed: bytes | None, *, previous: bytes | None = None) -> None:
        """Report store-wide and per-image consequences before committing a config edit."""
        ident = self._ident
        if ident is None or ident.proto_minor < FLASH_NAMED_MIN_PROTO_MINOR:
            return
        try:
            raw = previous if previous is not None else await self._read_config_bytes(retry=False)
            if proposed == raw:
                return
            before = parse_config_response(raw, require_display=False)
            after = None if proposed is None else parse_config_response(proposed, require_display=False)
            await self._warn_named_config_effects(ident, before, after)
        except OpenDisplayError as err:
            _LOGGER.warning(
                "Could not check stored multi-pass images before the config edit (%s). "
                "Potentially affected images can become unavailable until the matching config returns "
                "or the images are re-uploaded.",
                err,
            )

    async def _warn_named_config_effects(
        self, ident: DeviceIdent, before: GlobalConfig, after: GlobalConfig | None
    ) -> None:
        slots = self._slots
        info = await slots.info(ident, self.TIMEOUT_ACK)
        diagnostic = await slots.diagnostic(self.TIMEOUT_ACK)
        identity_changed = store_identity_changes(before, after)
        if diagnostic.status in (FlashStoreStatus.LEGACY_READ_ONLY, FlashStoreStatus.MAP_ONLY_CHANGE):
            _LOGGER.warning("Changing the legacy store map or layout can take stored images offline")
        elif identity_changed:
            _LOGGER.warning("Changing the store selection, layout or mapping can make stored images unavailable")
        if diagnostic.status == FlashStoreStatus.NAMED_UNSUPPORTED:
            return
        if not info.mounted or info.backend not in (None, 1) or diagnostic.status != FlashStoreStatus.NORMAL:
            raise NamedStoreUnavailableError(diagnostic_message(diagnostic, before), diagnostic)
        affected = []
        for record in await slots.list_slots(info, self.TIMEOUT_ACK):
            if record.state not in (FlashSlotState.VALID, FlashSlotState.BAD):
                continue
            detail = await slots.writable_detail(record.index, self.TIMEOUT_ACK)
            if detail.state != record.state or (record.digest is not None and detail.digest != record.digest):
                raise InvalidResponseError("Stored slot changed during config impact inspection")
            if detail.role != FlashSlotRole.HEAD:
                continue
            old_replay = replay_config_evidence(before, detail.mode)
            new_replay = None if after is None else replay_config_evidence(after, detail.mode)
            if identity_changed or old_replay is None or old_replay != new_replay:
                affected.append(detail.index)
        if affected:
            _LOGGER.warning(
                "The config edit can make multi-pass images at slots %s BAD. "
                "They remain allocated until erased and can replay again with matching config or re-upload.",
                ", ".join(map(str, affected)),
            )

    @serialized
    async def store_drive_image(  # pylint: disable=too-many-arguments,too-many-locals
        self,
        slot: int | None,
        image: Image.Image,
        *,
        mode: str,
        allow_experimental: bool = False,
        restart_sd: bool = False,
        compress: bool = True,
        dither_mode: DitherMode = DitherMode.BURKES,
        serpentine: bool = True,
        exposure: float = 1.0,
        saturation: float = 1.0,
        fit: FitMode = FitMode.CONTAIN,
        rotate: Rotation = Rotation.ROTATE_0,
        progress_callback: Callable[[int, int], None] | None = None,
    ) -> NamedStoreResult:
        """Store a multi-pass image for playback and verify its metadata after commit.

        With slot=None, choose the lowest suitable free or reusable run. An explicit raw
        index can replace a complete group with the same pass count. An explicit SD index
        can restart a matching unfinished reservation with restart_sd=True.
        """
        if restart_sd and slot is None:
            raise ValueError("An SD restart requires an explicit slot index")
        channel, slots, uploader = self._channel, self._slots, self._uploader
        link = channel.link_identity

        def require_owner() -> None:
            if self._channel is not channel:
                raise OpenDisplayConnectionError(
                    "The device attachment changed during multi-pass image storage. Start a fresh attempt"
                )
            channel.require_link(link)

        require_owner()
        await channel.prepare_session()
        legacy_timeout: int | None = None
        with channel.pin_session(require_owner, lambda: legacy_timeout), redraw.no_wait():
            ident = await self.read_ident()
            self._require_named_minor(ident)
            require_owner()
            info = await self._discover_named_store(slots, ident)
            if restart_sd and info.backend != 1:
                raise ValueError("Only an SD backend supports restarting an unfinished reservation")
            raw_config = await self._read_config_bytes(retry=False)
            config = parse_config_response(raw_config)
            packets = raw_config[3:-2]
            if (
                calculate_config_crc(raw_config[:-2]) != int.from_bytes(raw_config[-2:], "little")
                or config.unparsed_tail
                or sum(len(packet) for _, packet in iter_config_packets(packets)) != len(packets)
            ):
                raise ConfigParseError("Multi-pass image storage requires a complete stored config with valid CRC")
            legacy_timeout = config.security_config.session_timeout_seconds if config.security_config is not None else 0
            plan = NamedStorePlan.from_config(
                config, ident, info, mode, compress=compress, allow_experimental=allow_experimental
            )
            render = partial(
                prepare_multipass,
                dither_mode=dither_mode,
                serpentine=serpentine,
                exposure=exposure,
                saturation=saturation,
                fit=fit,
                rotate=rotate,
            )
            payload = await asyncio.to_thread(NamedStorePayload.render, render, image, config, plan)
            require_owner()
            try:
                current_info = await slots.info(ident, self.TIMEOUT_ACK)
                if current_info != info:
                    raise NamedStoreUnavailableError("Image store geometry or backend changed during rendering")
                destination = await slots.find_named_destination(info, plan, slot, self.TIMEOUT_ACK, restart=restart_sd)
            except NamedStoreUnavailableError as err:
                raise (await self._diagnose_named_store(slots, err)) from err
            head = destination[0]
            plan.warn_temperature(head)
            max_frame, _ = await slots.frame_budget()
            self._require_store_budget(channel, info, legacy_timeout, len(payload.data), max_frame)
            expected = NamedStoreIdentity(
                head.index, plan.mode.mode_index, plan.mode.passes, plan.scheme, payload.digest
            )
            await self._run_named_store(
                slots,
                uploader,
                channel,
                link,
                info,
                expected,
                plan,
                payload,
                raw_config,
                restart=restart_sd,
                progress_callback=progress_callback,
                legacy_timeout=legacy_timeout,
                max_frame=max_frame,
            )
            return await self._verify_named_store(slots, expected, payload.processed)

    def _require_store_budget(
        self, channel: SecureChannel, info: FlashInfo, legacy_timeout: int, payload_size: int, max_frame: int
    ) -> None:
        # Budget a second per stop-and-wait DATA chunk, on top of the START,
        # DATA stall, END, commit and config/detail read allowances.
        chunks = math.ceil(payload_size / channel.direct_chunk_size(max_frame))
        needed = (
            slot_write_timeout(info)
            + chunks
            + 2 * NAMED_STORE_ACK_TIMEOUT
            + NAMED_STORE_COMMIT_TIMEOUT
            + 2 * self.TIMEOUT_ACK
        )
        channel.require_session_budget(needed, legacy_timeout=legacy_timeout)

    async def _run_named_store(  # pylint: disable=too-many-arguments
        self,
        slots: SlotStore,
        uploader: Uploader,
        channel: SecureChannel,
        link: tuple[int, object],
        info: FlashInfo,
        expected: NamedStoreIdentity,
        plan: NamedStorePlan,
        payload: NamedStorePayload,
        raw_config: bytes,
        *,
        restart: bool,
        progress_callback: Callable[[int, int], None] | None,
        legacy_timeout: int,
        max_frame: int,
    ) -> None:
        try:
            await slots.named_preload(expected.slot, plan, self.TIMEOUT_ACK, restart=restart)
        except FlashNamedPreloadError:
            await self._recover_named_arm(slots, channel, link, info)
            raise
        except BaseException:
            await self._recover_named_arm(slots, channel, link, info, retire=True)
            raise
        try:
            if raw_config != await self._read_config_bytes(retry=False):
                raise ProtocolError("Installed config changed after PRELOAD; retry with a fresh render")
            self._require_store_budget(channel, info, legacy_timeout, len(payload.data), max_frame)
        except BaseException:
            await self._recover_named_arm(slots, channel, link, info)
            raise
        try:
            await slots.named_start(info, expected.slot, plan, expected.digest)
        except NamedStoreStartError:
            await self._recover_named_arm(slots, channel, link, info)
            raise
        except BaseException:
            await self._recover_named_arm(slots, channel, link, info, retire=True)
            raise
        end_outcome_unknown = False
        try:
            await uploader.send_data_chunks(
                payload.data, progress_callback, named_store_timeout=NAMED_STORE_ACK_TIMEOUT, max_frame=max_frame
            )
            end_outcome_unknown = True
            await channel.write(build_direct_write_end_command())
            end_reply = await channel.read(NAMED_STORE_ACK_TIMEOUT)
            if end_reply == b"\xff\x72":
                end_outcome_unknown = False
            validate_named_store_end_response(end_reply)
            validate_named_store_completion(await channel.read(NAMED_STORE_COMMIT_TIMEOUT))
        except BaseException as err:
            if self._channel is channel:
                await channel.retire(link)
            if end_outcome_unknown and isinstance(err, OpenDisplayError):
                if isinstance(
                    err, (AuthenticationError, ClaimModeError, FrameTooLongError, NamedStoreCommitError, Sec2Error)
                ):
                    err.add_note(f"Inspect fresh indexed detail before retrying. Expected {expected}")
                else:
                    raise NamedStoreUnconfirmedError(expected) from err
            raise

    async def _recover_named_arm(
        self,
        slots: SlotStore,
        channel: SecureChannel,
        link: tuple[int, object],
        info: FlashInfo,
        *,
        retire: bool = False,
    ) -> None:
        try:
            channel.require_link(link)
            await slots.preload(info, None, self.TIMEOUT_ACK)
        except BaseException as err:
            retire = True
            if not isinstance(err, OpenDisplayError):
                raise
            _LOGGER.warning(
                "Could not confirm PRELOAD clearance for multi-pass image storage. Retiring the connection (%s)", err
            )
        finally:
            if retire and self._channel is channel:
                await channel.retire(link)

    async def _verify_named_store(
        self, slots: SlotStore, expected: NamedStoreIdentity, processed: Image.Image
    ) -> NamedStoreResult:
        try:
            detail = await slots.detail(expected.slot, self.TIMEOUT_ACK)
        except OpenDisplayError as err:
            raise NamedStoreVerificationError(
                "is inconclusive because indexed detail is unavailable", expected
            ) from err
        if not expected.matches(detail):
            raise NamedStoreVerificationError("failed because the indexed metadata differs", expected, detail=detail)
        return NamedStoreResult(detail, processed)

    @serialized
    async def flash_erase(self, slot: int | None = None) -> None:
        """Erase a slot, or all slots when slot is None."""
        await self._slots.erase(await self.flash_info(), slot, self.TIMEOUT_ACK)

    @serialized
    async def flash_display(self, slot: int) -> None:
        """Queue a valid slot for display and return once the device accepts it."""
        await self._slots.display(await self.flash_info(), slot, self.TIMEOUT_ACK)

    @serialized
    async def flash_preload(self, slot: int | None) -> None:
        """Arm a slot for a low-level full-frame START, or disarm with None.

        Use store_image for an atomic arm and upload. Regular image upload methods
        confirm disarm before uploading to the panel after a PRELOAD.
        """
        await self._slots.preload(await self.flash_info(), slot, self.TIMEOUT_ACK)

    async def _confirm_panel_upload_disarmed(self) -> None:
        """Keep a possibly armed connection from redirecting a panel upload."""
        if self._slots.needs_disarm:
            await self.flash_preload(None)

    @serialized
    async def store_image(
        self,
        slot: int,
        image: Image.Image,
        *,
        dither_mode: DitherMode = DitherMode.BURKES,
        compress: bool = True,
        serpentine: bool = True,
        exposure: float = 1.0,
        saturation: float = 1.0,
        shadows: float = 0.0,
        highlights: float = 0.0,
        tone: float = 0.0,
        gamut: float = 0.0,
        fit: FitMode = FitMode.CONTAIN,
        rotate: Rotation = Rotation.ROTATE_0,
        progress_callback: Callable[[int, int], None] | None = None,
        dbs: DbsParams | bool | None = None,
    ) -> Image.Image:
        """Store a full frame in a slot and return the processed image after commit.

        Encoding options match upload_image. A retry starts with a fresh PRELOAD.
        """
        info = await self.flash_info()
        require_slot(info, slot)
        await self._learn_frame_layout_support()
        self._uploader.refuse_config_in_other_form()
        self._uploader.refuse_layout_not_honoured()
        image_data, compressed_data, processed = await asyncio.to_thread(
            self._prepare_image,
            image,
            dither_mode,
            compress and self._uploader.supports_compression,
            serpentine=serpentine,
            exposure=exposure,
            saturation=saturation,
            shadows=shadows,
            highlights=highlights,
            tone=tone,
            gamut=gamut,
            fit=fit,
            rotate=rotate,
            dbs=dbs,
        )
        slots = self._slots
        await slots.preload(info, slot, self.TIMEOUT_ACK)
        await self._uploader.dispatch_upload(
            image_data,
            RefreshMode.FULL,
            compress,
            compressed_data,
            progress_callback,
            armed=ArmedUpload(slot_write_timeout(info), slots.mark_arm_spent),
        )
        return processed
