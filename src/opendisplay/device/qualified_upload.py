"""Store-qualified uploads on a single pinned connection and binding."""

from __future__ import annotations

import asyncio
import math
import zlib
from dataclasses import replace
from functools import partial
from typing import TYPE_CHECKING

from epaper_dithering import DitherMode

from ..encoding import FIRMWARE_ZLIB_WINDOW_BITS, compress_image_data
from ..exceptions import InvalidResponseError, OpenDisplayConnectionError, OpenDisplayError, ProtocolError
from ..models.enums import FitMode, RefreshMode, Rotation
from ..models.slots import FlashSlotAvailability, FlashSlotRole, FlashSlotState
from ..models.stores import StoreBackend, StoreFlag, StoreGuard
from ..protocol import (
    DEFAULT_MAX_FRAME,
    PIPE_FLAG_COMPRESSED,
    CommandCode,
    build_direct_write_end_command,
    build_direct_write_start_compressed,
    build_direct_write_start_uncompressed,
)
from ..protocol.slots import (
    build_named_store_start_body,
    validate_named_store_end_response,
)
from ..protocol.stores import STORE_PAGE_MAX, build_store_write_start_command, parse_store_write_start
from .budget import upload_seconds
from .channel import SessionFit
from .imaging import prepare_multipass
from .named_store import (
    NAMED_STORE_ACK_TIMEOUT,
    NAMED_STORE_COMMIT_TIMEOUT,
    NamedStoreIdentity,
    NamedStorePayload,
    NamedStorePlan,
    NamedStoreResult,
    NamedStoreVerificationError,
    parse_named_store_config,
)
from .slots import raw_erase_timeout

if TYPE_CHECKING:
    from collections.abc import Callable
    from contextlib import AbstractAsyncContextManager

    from PIL import Image

    from ..models.slots import FlashSlot, FlashSlotDetail
    from ..models.stores import StoreInfo, StoreRef
    from ..protocol import PipeParams
    from .channel import SecureChannel, Session
    from .facade import OpenDisplayDevice
    from .upload import Uploader


class SessionRenewalNeeded(Exception):  # noqa: N818
    """Ends a pinned operation before START so that its session can be renewed. Never reaches callers."""


class QualifiedUploadCommands:
    """Upload prepared full frames through the selected store."""

    if TYPE_CHECKING:
        # pylint: disable=unused-argument
        _device: OpenDisplayDevice
        _renewed_session: Session | None

        @property
        def _channel(self) -> SecureChannel: ...

        def _mutation(self) -> AbstractAsyncContextManager[None]: ...

        async def _require_info(self, ref: StoreRef, flag: StoreFlag) -> StoreInfo: ...

        async def _read_slot_detail(self, ref: StoreRef, slot: int) -> FlashSlotDetail: ...

        async def _read_slot_list(self, info: StoreInfo, ref: StoreRef, start: int, limit: int) -> list[FlashSlot]: ...

        async def _exchange[T](
            self, command: bytes, parse: Callable[[bytes], T], *, timeout: float | None = None
        ) -> T: ...

        async def _frame_budget(self) -> tuple[int, bool]: ...

        async def _retire(self) -> None: ...

    @property
    def _uploader(self) -> Uploader:
        return self._device._uploader  # pylint: disable=protected-access

    async def write(
        self,
        ref: StoreRef,
        slot: int,
        data: bytes,
        *,
        pipe: bool = False,
        compressed: bool = False,
        replace_digest: int | None = None,
        progress_callback: Callable[[int, int], None] | None = None,
    ) -> None:
        """Store one prepared frame, waiting for verified completion.

        Supply the expected current digest to replace a VALID ordinary image.
        The input is the complete uncompressed frame in the device's wire layout.
        """
        if not 0 < len(data) <= 0xFFFFFFFF:
            raise ValueError("Frame length must be positive and fit in four bytes")
        if replace_digest is not None and not 0 <= replace_digest <= 0xFFFFFFFF:
            raise ValueError("Replacement digest must fit in four unsigned bytes")
        async with self._mutation():
            info = await self._require_info(ref, StoreFlag.WRITE_PIPE if pipe else StoreFlag.WRITE_DIRECT)
            _require_slot(info, slot)
            if len(data) != info.frame_bytes:
                raise ValueError(f"Frame has {len(data)} bytes, expected {info.frame_bytes} for store {ref.id}")
            payload = await _compress(data) if compressed else data
            guard = await self._ordinary_guard(info, ref, slot, replace_digest)
            frame, _ = await self._frame_budget()
            if pipe:
                start = self._uploader.qualified_pipe_start(len(data), frame, compressed=compressed)
            elif compressed:
                start, _ = build_direct_write_start_compressed(len(data), payload, max_start_payload=6)
            else:
                start = build_direct_write_start_uncompressed()
            await self._send_qualified(
                ref,
                slot,
                guard,
                replace_digest or 0,
                0,
                start,
                payload,
                frame,
                progress_callback,
                start_timeout=raw_erase_timeout(info.stride_bytes, info.erase_bytes),
            )

    async def _ordinary_guard(
        self, info: StoreInfo, ref: StoreRef, slot: int, replace_digest: int | None
    ) -> StoreGuard:
        digest: int | None
        role, availability, fingerprint = FlashSlotRole.UNGROUPED, None, 0
        if info.supports(StoreFlag.SLOT_DETAIL):
            detail = await self._read_slot_detail(ref, slot)
            state, digest = detail.state, detail.digest
            role, availability, fingerprint = detail.role, detail.availability, detail.fingerprint
        elif info.supports(StoreFlag.SLOT_LIST):
            (record,) = await self._read_slot_list(info, ref, slot, 1)
            state, digest = record.state, record.digest
        else:
            raise ProtocolError("The store provides no slot metadata for a guarded write")
        if role != FlashSlotRole.UNGROUPED or fingerprint or availability == FlashSlotAvailability.SD_RESERVATION:
            raise ProtocolError(f"Slot {slot} is reserved for named storage")
        if replace_digest is not None:
            if state == FlashSlotState.VALID and digest == replace_digest:
                return StoreGuard.EXACT
            raise ProtocolError(f"Slot {slot} has no VALID ordinary image with the supplied digest")
        if _reusable(info, state):
            return StoreGuard.EMPTY
        raise ProtocolError(f"Slot {slot} is occupied. Check the current slot metadata before replacing it")

    async def write_named(
        self,
        ref: StoreRef,
        slot: int,
        frames: bytes,
        *,
        mode: int,
        passes: int,
        scheme: int,
        compressed: bool = False,
        restart_fingerprint: int | None = None,
        allow_experimental: bool = False,
        progress_callback: Callable[[int, int], None] | None = None,
    ) -> FlashSlotDetail:
        """Store prepared frames for a qualified named mode and verify the stored metadata.

        The input contains the uncompressed passes in order, including each pass's
        wire-layout padding. Supply the expected fingerprint to restart an unfinished
        reservation for the same mode, pass count and scheme on SD.
        Set allow_experimental to opt into an experimental installed mode.
        """
        if not 0 < len(frames) <= 0xFFFFFFFF:
            raise ValueError("Multi-pass image length must be positive and fit in four bytes")
        if not 0 <= scheme <= 0xFF:
            raise ValueError("Resolved color scheme must fit in one byte")
        if restart_fingerprint is not None and not 0 <= restart_fingerprint <= 0xFFFFFFFF:
            raise ValueError("Restart fingerprint must fit in four unsigned bytes")
        identity = NamedStoreIdentity(slot, mode, passes, scheme, zlib.crc32(frames), ref.id)
        body = build_named_store_start_body(
            slot, mode, passes, identity.digest, uncompressed_size=len(frames) if compressed else None
        )
        async with self._mutation():
            info = await self._require_info(ref, StoreFlag.WRITE_NAMED)
            plan = await self._named_plan(identity, compressed=compressed, allow_experimental=allow_experimental)
            if len(frames) != plan.total:
                raise ValueError(f"Multi-pass image has {len(frames)} bytes, expected {plan.total}")
            payload = await _compress(frames) if compressed else frames
            return await self._commit_named(info, ref, identity, body, payload, restart_fingerprint, progress_callback)

    async def store_drive_image(
        self,
        ref: StoreRef,
        slot: int | None,
        image: Image.Image,
        *,
        mode: str,
        allow_experimental: bool = False,
        restart_fingerprint: int | None = None,
        compress: bool = True,
        dither_mode: DitherMode = DitherMode.BURKES,
        serpentine: bool = True,
        exposure: float = 1.0,
        saturation: float = 1.0,
        fit: FitMode = FitMode.CONTAIN,
        rotate: Rotation = Rotation.ROTATE_0,
        progress_callback: Callable[[int, int], None] | None = None,
    ) -> NamedStoreResult:
        """Render and store a multi-pass image. None selects the first reusable run on this store."""
        if restart_fingerprint is not None and (slot is None or not 0 <= restart_fingerprint <= 0xFFFFFFFF):
            raise ValueError("Restart requires an explicit slot and a four-byte fingerprint")
        async with self._mutation():
            info = await self._require_info(ref, StoreFlag.WRITE_NAMED)
            ident = self._device._ident  # pylint: disable=protected-access
            if ident is None:
                raise ProtocolError("Named writes require a current device identity")
            raw = await self._device._read_config_bytes(retry=False)  # pylint: disable=protected-access
            config = parse_named_store_config(raw)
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
            channel = self._channel
            payload = await asyncio.to_thread(NamedStorePayload.render, render, image, config, plan)
            if channel is not self._channel:
                raise OpenDisplayConnectionError("The qualified store connection changed during rendering")
            if raw != await self._device._read_config_bytes(retry=False):  # pylint: disable=protected-access
                raise ProtocolError("Installed config changed during rendering. Inspect the store again")
            if slot is None:
                slot = await self._first_run(info, ref, plan.mode.passes)
            identity = NamedStoreIdentity(
                slot, plan.mode.mode_index, plan.mode.passes, plan.scheme, payload.digest, ref.id
            )
            body = build_named_store_start_body(
                slot,
                identity.mode,
                identity.passes,
                identity.digest,
                uncompressed_size=plan.total if plan.compress else None,
            )
            detail = await self._commit_named(
                info, ref, identity, body, payload.data, restart_fingerprint, progress_callback, render_plan=plan
            )
            return NamedStoreResult(detail, payload.processed)

    async def _first_run(self, info: StoreInfo, ref: StoreRef, passes: int) -> int:
        if not info.supports(StoreFlag.SLOT_LIST):
            raise ProtocolError("Automatic slot selection requires SLOT_LIST")
        count = passes if info.backend == StoreBackend.RAW else 1
        start = run = 0
        while start < info.slot_count:
            page = await self._read_slot_list(info, ref, start, STORE_PAGE_MAX)
            for record in page:
                run = run + 1 if _reusable(info, record.state) else 0
                if run == count:
                    return record.index + 1 - count
            start += len(page)
        raise ProtocolError(f"No reusable run of {count} slots on store {ref.id}")

    async def _commit_named(
        self,
        info: StoreInfo,
        ref: StoreRef,
        identity: NamedStoreIdentity,
        body: bytes,
        payload: bytes,
        restart_fingerprint: int | None,
        progress_callback: Callable[[int, int], None] | None,
        *,
        render_plan: NamedStorePlan | None = None,
    ) -> FlashSlotDetail:
        guard = await self._named_guard(info, ref, identity, restart_fingerprint, render_plan)
        frame, _ = await self._frame_budget()
        # Marked START erases one stride. Later strides are charged to DATA or END (0x0085).
        start_timeout = raw_erase_timeout(info.stride_bytes, 4096)
        chunk = self._channel.direct_chunk_size(frame)
        if render_plan is not None and chunk > 0:
            # Allow one second per DATA chunk plus START, a DATA stall, END, commit and verification.
            self._channel.require_session_budget(
                start_timeout
                + math.ceil(len(payload) / chunk)
                + 2 * NAMED_STORE_ACK_TIMEOUT
                + NAMED_STORE_COMMIT_TIMEOUT
                + self._device.TIMEOUT_ACK
            )
        try:
            await self._send_qualified(
                ref,
                identity.slot,
                guard,
                0,
                restart_fingerprint or 0,
                CommandCode.DRIVE_WRITE_START.to_bytes(2, "big") + body,
                payload,
                frame,
                progress_callback,
                start_timeout=start_timeout,
                later_erase_bytes=(identity.passes - 1) * info.stride_bytes,
            )
        except BaseException as err:
            if isinstance(err, OpenDisplayError):
                err.named_store_attempt = identity
            err.add_note(
                f"Named upload to store {ref.id} slot {identity.slot}, mode {identity.mode}, "
                f"{identity.passes} passes, scheme {identity.scheme}, digest 0x{identity.digest:08x}"
            )
            raise
        try:
            detail = await self._read_slot_detail(ref, identity.slot)
        except OpenDisplayError as err:
            raise NamedStoreVerificationError(
                "is inconclusive because indexed detail is unavailable", identity
            ) from err
        if not identity.matches(detail):
            raise NamedStoreVerificationError("failed because the indexed metadata differs", identity, detail=detail)
        return detail

    async def _named_plan(
        self, identity: NamedStoreIdentity, *, compressed: bool, allow_experimental: bool
    ) -> NamedStorePlan:
        ident = self._device._ident  # pylint: disable=protected-access
        if ident is None:
            raise ProtocolError("Named writes require a current device identity")
        raw_config = await self._device._read_config_bytes(retry=False)  # pylint: disable=protected-access
        config = parse_named_store_config(raw_config)
        if not config.displays:
            raise ProtocolError("Named writes require an installed display")
        mode = next(
            (
                mode
                for mode in config.display_modes
                if mode.mode_index == identity.mode and mode.instance_number == config.displays[0].instance_number
            ),
            None,
        )
        if mode is None:
            raise ValueError(f"Drive mode {identity.mode} is absent from the installed config")
        plan = NamedStorePlan.from_mode(config, ident, mode, compress=compressed, allow_experimental=allow_experimental)
        if (identity.passes, identity.scheme) != (mode.passes, plan.scheme):
            raise ValueError("Prepared passes and color scheme do not match the installed drive mode")
        if compressed and not plan.compress:
            raise ProtocolError("Named write compression requires advertised streaming decompression")
        return plan

    async def _named_guard(
        self,
        info: StoreInfo,
        ref: StoreRef,
        identity: NamedStoreIdentity,
        restart_fingerprint: int | None,
        render_plan: NamedStorePlan | None,
    ) -> StoreGuard:
        count = identity.passes if info.backend == StoreBackend.RAW else 1
        _require_slot(info, identity.slot + count - 1)
        if not info.supports(StoreFlag.SLOT_DETAIL):
            raise ProtocolError("Named writes require indexed slot detail")
        head = await self._read_slot_detail(ref, identity.slot)
        if render_plan is not None:
            render_plan.warn_temperature(head)
        if head.availability == FlashSlotAvailability.READ_ONLY:
            raise ProtocolError(f"Named writes are unavailable at slot {identity.slot}")
        if restart_fingerprint is not None:
            if (
                info.backend == StoreBackend.SD
                and head.role == FlashSlotRole.UNGROUPED
                and head.state == FlashSlotState.BAD
                and head.availability == FlashSlotAvailability.SD_RESERVATION
                and (head.mode, head.passes, head.scheme, head.fingerprint)
                == (identity.mode, identity.passes, identity.scheme, restart_fingerprint)
            ):
                return StoreGuard.RESTART
            raise ProtocolError(f"Slot {identity.slot} has no matching unfinished SD reservation")
        _require_reusable_detail(info, head)
        for index in range(identity.slot + 1, identity.slot + count):
            _require_reusable_detail(info, await self._read_slot_detail(ref, index))
        return StoreGuard.EMPTY

    async def _send_qualified(
        self,
        ref: StoreRef,
        slot: int,
        guard: StoreGuard,
        old_digest: int,
        old_fingerprint: int,
        start: bytes,
        payload: bytes,
        frame: int,
        progress_callback: Callable[[int, int], None] | None,
        *,
        start_timeout: float,
        later_erase_bytes: int = 0,
    ) -> None:
        family, body = CommandCode(int.from_bytes(start[:2], "big")), start[2:]
        if family != CommandCode.PIPE_WRITE_START and self._channel.direct_chunk_size(frame) < 1:
            raise ProtocolError("The connection cannot carry qualified upload DATA")
        self._require_young_session(family, len(payload), frame, start_timeout, later_erase_bytes)
        request = build_store_write_start_command(ref, slot, guard, old_digest, old_fingerprint, family, body)
        ack = await self._exchange(
            request, lambda data: parse_store_write_start(data, ref, slot, family, body), timeout=start_timeout
        )
        try:
            if family == CommandCode.PIPE_WRITE_START:
                params = self._pipe_params(ack, frame, compressed=bool(body[1] & PIPE_FLAG_COMPRESSED))
                await self._send_pipe(payload, params, progress_callback)
            else:
                await self._uploader.send_data_chunks(
                    payload, progress_callback, named_store_timeout=NAMED_STORE_ACK_TIMEOUT, max_frame=frame
                )
                await self._channel.write_stream_frame(build_direct_write_end_command(), response=True)
                validate_named_store_end_response(await self._channel.read(NAMED_STORE_ACK_TIMEOUT))
            reply = await self._channel.read(NAMED_STORE_COMMIT_TIMEOUT)
            if reply != b"\x00\x73":
                raise ProtocolError(f"Store {ref.id} slot {slot} did not confirm commit ({reply.hex(' ')})")
        except BaseException as err:
            await self._retire()
            err.add_note(f"Rediscover store {ref.id} and inspect slot {slot} before attempting another write")
            raise

    def _require_young_session(
        self, family: CommandCode, payload_bytes: int, frame: int, start_timeout: float, later_erase_bytes: int
    ) -> None:
        """Ask for a renewal if this upload, or just its START, would outlive the session but fit in a new one.

        An upload too long for any session is still attempted, because the estimate is a cautious one,
        but not when the session could end while START is waiting for its reply. If a new session has room
        for START but not for the usual setup before it, renew only once: rediscovery may take too long again.
        """
        channel = self._channel
        if family == CommandCode.PIPE_WRITE_START:
            chunk = channel.pipe_data_size(min(frame, DEFAULT_MAX_FRAME))
        else:
            chunk = channel.direct_chunk_size(frame)
        needed = upload_seconds(payload_bytes, max(chunk, 1), start_timeout, later_erase_bytes=later_erase_bytes)
        fits = [channel.session_fit(needed), channel.session_fit(start_timeout)]
        if channel.session is not self._renewed_session:
            fits.append(channel.session_fit(start_timeout, setup=0))
        if channel.can_renew and SessionFit.AGED in fits:
            raise SessionRenewalNeeded
        self._renewed_session = None

    def _pipe_params(self, ack: bytes, frame: int, *, compressed: bool) -> PipeParams:
        version, window, cadence = ack[:3]
        device_frame = int.from_bytes(ack[3:5], "little")
        flags = ack[5]
        limit = min(frame, device_frame, DEFAULT_MAX_FRAME)
        if self._channel.pipe_data_size(limit) < 1:
            raise InvalidResponseError("Qualified PIPE_WRITE START ACK cannot carry a DATA byte")
        params = self._uploader.effective_pipe_params(
            (version, window, cadence, device_frame, flags), compressed, partial=False, ack_every=1
        )
        return replace(params, max_frame=limit)

    async def _send_pipe(
        self, payload: bytes, params: PipeParams, progress_callback: Callable[[int, int], None] | None
    ) -> None:
        uploader = self._uploader
        chunk_size = self._channel.pipe_data_size(params.max_frame)
        chunks = [payload[offset : offset + chunk_size] for offset in range(0, len(payload), chunk_size)]
        completed = await uploader.send_pipe_chunks(
            chunks, params, NAMED_STORE_ACK_TIMEOUT, progress_callback, stored=True, qualified=True
        )
        if not completed:
            await uploader.await_pipe_end_ack(RefreshMode.FULL, None, params)


async def _compress(data: bytes) -> bytes:
    return await asyncio.to_thread(compress_image_data, data, window_bits=FIRMWARE_ZLIB_WINDOW_BITS)


def _require_slot(info: StoreInfo, slot: int) -> None:
    if not 0 <= slot < info.slot_count:
        raise ValueError(f"Slot {slot} is outside the selected store's range of {info.slot_count} slots")


def _reusable(info: StoreInfo, state: FlashSlotState | int) -> bool:
    return state == FlashSlotState.FREE or (info.backend == StoreBackend.RAW and state == FlashSlotState.WRITING)


def _require_reusable_detail(info: StoreInfo, detail: FlashSlotDetail) -> None:
    if (
        detail.role != FlashSlotRole.UNGROUPED
        or detail.availability == FlashSlotAvailability.READ_ONLY
        or not _reusable(info, detail.state)
    ):
        raise ProtocolError(f"Slot {detail.index} is occupied or unavailable for a named write")
