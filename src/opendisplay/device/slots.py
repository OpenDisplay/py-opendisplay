"""Image slot commands and the pending PRELOAD state for one connection."""

from __future__ import annotations

import asyncio
import logging
import math
from collections.abc import Callable
from contextlib import nullcontext
from typing import TYPE_CHECKING

from epaper_dithering import DbsParams, DitherMode
from PIL import Image

from .. import redraw
from ..exceptions import (
    InvalidResponseError,
    OpenDisplayError,
    OpenDisplayTimeoutError,
    ProtocolError,
    SlotStoreNotSupportedError,
)
from ..models.enums import FitMode, RefreshMode, Rotation
from ..models.ident import DeviceIdent
from ..models.slots import FlashInfo, FlashSlot
from ..protocol.commands import CommandCode
from ..protocol.config_parser import parse_config_response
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
    build_flash_preload_command,
    parse_flash_info,
    parse_flash_list,
    validate_flash_slot_response,
    validate_slot_index,
)
from ..transport import BLEConnection
from .channel import SecureChannel
from .imaging import _ImagePreparation
from .named_store import replay_config_evidence, store_identity_changes
from .transaction import CommandLock, serialized
from .upload import ArmedUpload, Uploader

_ATT_HEADER_SIZE = 3
_CARD_ERASE_TIMEOUT = 120.0
_LOGGER = logging.getLogger(__name__)


def raw_erase_timeout(byte_count: int, erase_bytes: int) -> float:
    """Budget 400 ms per erase unit and 20 s for other work and the reply."""
    erase_units = math.ceil(byte_count / erase_bytes) if erase_bytes else 0
    return erase_units * 0.4 + 20.0


def slot_write_timeout(info: FlashInfo) -> float:
    """Allow one full stride erase or card file reservation before the ACK."""
    return raw_erase_timeout(info.slot_stride, 4096)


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
        self._answered = False

    async def info(self, ident: DeviceIdent | None, timeout: float, redraw_keys: tuple[str, ...]) -> FlashInfo:
        """Probe the store with an admitted INFO exchange."""
        if ident is not None and ident.proto_minor < FLASH_INFO_MIN_PROTO_MINOR:
            raise SlotStoreNotSupportedError(
                f"Image slot store is not supported by protocol 2.{ident.proto_minor} (requires 2.4)"
            )
        await self._channel.write(build_flash_info_command())
        # A store display on a previous connection can still be holding replies.
        # Only treat silence as unsupported when there is no evidence of a store.
        known = self._answered or ident is not None or redraw.store_redrawing(*redraw_keys)
        try:
            with nullcontext() if known else redraw.no_wait():
                response = await self._channel.read(timeout)
        except OpenDisplayTimeoutError as err:
            if known:
                raise
            message = "Image slot store is not supported (no FLASH_INFO reply)"
            if isinstance(err.__cause__, OpenDisplayTimeoutError):
                # The channel wraps a timeout to report a refusal it discarded.
                message += f": {err}"
            raise SlotStoreNotSupportedError(message) from err
        info = parse_flash_info(response)
        self._answered = True
        return info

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

        def _redraw_keys(self) -> tuple[str, ...]: ...

    @serialized
    async def flash_info(self) -> FlashInfo:
        """Read image store geometry, including a normal response for an unmounted store.

        Raises SlotStoreNotSupportedError if the firmware does not implement the store.
        """
        return await self._slots.info(self._ident, self.TIMEOUT_ACK, self._redraw_keys())

    @serialized
    async def flash_list(self) -> list[FlashSlot]:
        """List every slot in order. Requires a mounted store and enough link MTU for each page."""
        return await self._slots.list_slots(await self.flash_info(), self.TIMEOUT_ACK)

    async def _warn_named_config_change(self, proposed: bytes | None, *, previous: bytes | None = None) -> None:
        """Warn about possible playback changes using only the installed and proposed configurations."""
        ident = self._ident
        if ident is None or ident.proto_minor < FLASH_NAMED_MIN_PROTO_MINOR:
            return
        try:
            raw = previous if previous is not None else await self._read_config_bytes(retry=False)
            if proposed == raw:
                return
            before = parse_config_response(raw, require_display=False)
            after = None if proposed is None else parse_config_response(proposed, require_display=False)
            if store_identity_changes(before, after):
                _LOGGER.warning("Changing the store selection, layout or mapping can make stored images unavailable")
            elif after is not None:
                for mode in before.display_modes:
                    if mode.passes < 2:
                        continue
                    old = replay_config_evidence(before, mode.mode_index)
                    if old is None or old != replay_config_evidence(after, mode.mode_index):
                        _LOGGER.warning("Stored multi-pass images using mode %s may become unavailable", mode.name)
        except OpenDisplayError as err:
            _LOGGER.warning(
                "Could not compare playback settings before the config edit (%s). "
                "Potentially affected images can become unavailable until the matching config returns "
                "or the images are re-uploaded.",
                err,
            )

    @serialized
    async def flash_erase(self, slot: int | None = None) -> None:
        """Erase a slot, or all slots when slot is None."""
        await self._slots.erase(await self.flash_info(), slot, self.TIMEOUT_ACK)

    @serialized
    async def flash_display(self, slot: int) -> None:
        """Queue a valid slot for display and return once the device accepts it.

        The device answers nothing while the panel refreshes, so the next command waits for that.
        """
        await self._slots.display(await self.flash_info(), slot, self.TIMEOUT_ACK)
        redraw.mark_redrawing(*self._redraw_keys(), store_display=True)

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
