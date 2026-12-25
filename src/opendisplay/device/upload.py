"""Sending an encoded frame to the device: partial, pipe/streaming and direct write."""

from __future__ import annotations

import asyncio
import logging
import math
from collections.abc import Callable
from dataclasses import dataclass
from typing import Protocol, cast

from PIL import (
    Image,
)

from .. import redraw
from ..encoding import (
    FIRMWARE_ZLIB_WINDOW_BITS,
    compress_image_data,
    zlib_window_bits,
)
from ..exceptions import (
    AuthenticationError,
    FrameLayoutError,
    IntegrityCheckError,
    InvalidResponseError,
    OpenDisplayTimeoutError,
    PanelBusyError,
    ProtocolError,
    RefreshTimeoutError,
)
from ..models.config import (
    DisplayConfig,
    GlobalConfig,
)
from ..models.enums import (
    ColorScheme,
    PlaneInvert,
    RefreshMode,
)
from ..models.firmware import FirmwareVersion
from ..models.firmware_form import config_for_firmware, honours_frame_layout
from ..models.frame_layout import FrameLayout
from ..models.ident import DeviceIdent
from ..partial import (
    ERR_PARTIAL_UNSUPPORTED,
    PARTIAL_FLAG_COMPRESSED,
    PartialRegion,
    PartialState,
    _generate_etag,
    build_partial_logical_stream,
    compute_partial_region,
    encode_segment_wire,
    parse_nack,
)
from ..protocol import (
    DEFAULT_MAX_FRAME,
    MAX_COMPRESSED_SIZE,
    MAX_PTO,
    PIPE_FLAG_PARTIAL,
    PIPE_MAX_RETX_FRACTION,
    PIPE_RETX_ACK_SPACING,
    PIPE_VERSION,
    TIMEOUT_PIPE_START,
    CommandCode,
    PipeParams,
    PipePartialRequest,
    build_direct_write_data_command,
    build_direct_write_end_command,
    build_direct_write_end_with_etag,
    build_direct_write_partial_start,
    build_direct_write_start_compressed,
    build_direct_write_start_uncompressed,
    build_pipe_write_data_command,
    build_pipe_write_end_command,
    build_pipe_write_start_command,
    classify_pipe_frame,
    parse_pipe_data_ack,
    parse_pipe_data_nack,
    parse_pipe_start_response,
    unpack_ack_ranges,
    validate_ack_response,
)
from ..protocol.responses import (
    PIPE_FRAME_ACK,
    PIPE_FRAME_END_ACK,
    PIPE_FRAME_END_NACK,
    PIPE_FRAME_NACK,
    PIPE_START_NACK_COMPRESSION,
    PIPE_START_NACK_ETAG_MISMATCH,
    PIPE_START_NACK_PARTIAL_UNSUPPORTED,
    PIPE_START_NACK_RECT_INVALID,
    PIPE_START_NACK_SIZE,
    UPLOAD_START_NACK_NEEDS_MIGRATION,
    UPLOAD_START_NACK_PANEL_BUSY,
    UPLOAD_START_NACK_STORE_FAILED,
    check_response_type,
    is_compressed_failure_frame,
    raise_for_upload_start_refusal,
)
from ..protocol.slots import validate_named_store_data_response
from .channel import SecureChannel

_LOGGER = logging.getLogger(__name__)

#: Wait before the one retry of a START the panel refused as busy (§ 11.2(12): at least 5 s).
PANEL_BUSY_RETRY_S = 5.0


class _PipePartialEtagMismatch(Exception):
    """Internal: the device NACKed a pipe-partial START with 0x05 (etag mismatch).

    The device has already cleared its displayed_etag, so a 0x76 retry would
    mismatch again — the caller clears PartialState and goes straight to full.
    """


class _PipePartialRejected(Exception):
    """Internal: the device NACKed a pipe-partial START with 0x06/0x07.

    0x06 = partial unsupported (bpp/driver), 0x07 = rect invalid. The 0x76
    fallback runs identical checks and would fail identically, so the caller
    clears PartialState and goes straight to full.
    """


@dataclass(frozen=True)
class UploadTarget:
    """What the uploader needs to know about the device it is sending to, read at upload time."""

    config: GlobalConfig | None
    color_scheme: ColorScheme | None
    """``None`` when the device's capabilities are not known."""
    name: str
    """The device address, for log lines."""
    firmware: FirmwareVersion | None = None
    """``None`` when the firmware version was not read."""
    ident: DeviceIdent | None = None
    """The READ_IDENT answer; ``None`` when it was not asked or not answered."""
    frame_layout: FrameLayout | None = None
    """The layout frames are packed in (display 0's); ``None`` when the capabilities are not known."""


@dataclass(frozen=True)
class ArmedUpload:
    """START timeout and arm bookkeeping for a stored upload."""

    start_timeout: float
    mark_arm_spent: Callable[[], None]


class UploadTimeouts(Protocol):  # pylint: disable=too-few-public-methods
    """The timeouts an upload reads (seconds). ``Uploader`` and ``OpenDisplayDevice`` both carry them."""

    TIMEOUT_FIRST_CHUNK: float
    TIMEOUT_ACK: float
    TIMEOUT_DIRECT_WRITE_DATA_ACK: float
    TIMEOUT_UNCOMPRESSED_END_ACK: float
    TIMEOUT_COMPRESSED_END_ACK: float
    TIMEOUT_REFRESH: float
    TIMEOUT_PIPE_DATA_COMPRESSED: float
    TIMEOUT_PIPE_DATA_UNCOMPRESSED: float
    TIMEOUT_PIPE_TAIL_FLUSH: float


class Uploader:
    """Sends encoded frames over a :class:`SecureChannel`.

    Holds the per-connection PIPE_WRITE probe state. It takes no lock: its methods run
    inside the device's serialized upload commands.

    Args:
        channel: The connection's secure channel.
        target: Returns the current :class:`UploadTarget`; called when a decision needs it,
            because the device config can arrive after the uploader is built.
        blocks_per_ack: Requested PIPE_WRITE ACK cadence.
        max_queue_size: Requested PIPE_WRITE window; 1 or less disables PIPE_WRITE.
        timeouts: Where the ``TIMEOUT_*`` values are read from, at the moment each is needed.
            The device passes itself, so a timeout changed on the device object applies to
            its uploads. Defaults to the values defined on this class.
    """

    # Operation timeouts (seconds)
    TIMEOUT_FIRST_CHUNK = 10.0  # First chunk may take longer
    TIMEOUT_ACK = 5.0  # Command acknowledgments
    # DIRECT_WRITE DATA (0x0071), both protocols. The ACK follows the firmware's
    # bbepWriteData() call, which blocks SPI for up to ~60s on Spectra/ACeP. The
    # compressed path does that same blocking write plus an inflate — one 4KB frame
    # expands to ~90KB of panel data — so it needs the budget at least as much as
    # the uncompressed one. It previously fell through to TIMEOUT_ACK (5s), which
    # made a healthy-but-slow transfer look dead mid-stream.
    TIMEOUT_DIRECT_WRITE_DATA_ACK = 90.0
    TIMEOUT_UNCOMPRESSED_END_ACK = 90.0  # Uncompressed END: some firmware variants refresh before replying (~60s max)
    TIMEOUT_COMPRESSED_END_ACK = 90.0  # Compressed END: decompression + full SPI write to IC (~60s on Spectra/ACeP)
    # 0x73 / 0x74 after END: at least 130 s (opendisplay_protocol.h § 11.2(3)). A display answers
    # within 120 s of the END, and the old ESP32 refresh loop can run about 126 s.
    TIMEOUT_REFRESH = 130.0

    # PIPE_WRITE per-path progress timeouts (Part 1 §1.4): a compressed chunk lands
    # fast; an uncompressed chunk can block bbepWriteData on SPI for the Spectra/ACeP
    # ~60s SPI-block budget, so 90s preserves it.
    TIMEOUT_PIPE_DATA_COMPRESSED = 5.0
    TIMEOUT_PIPE_DATA_UNCOMPRESSED = 90.0
    # Compressed tail-flush: firmware ACKs only every N_eff accepted frames, so a
    # tail of < N_eff unacked frames never earns a cadence ACK on its own. Rather
    # than stalling chunk_timeout (5 s) waiting for one, block briefly and then
    # dup-probe (resend the oldest unacked chunk) — the duplicate elicits an
    # immediate ACK from firmware. Never applied to the uncompressed path, whose
    # 90 s budget covers legitimate SPI stalls.
    TIMEOUT_PIPE_TAIL_FLUSH = 0.5

    def __init__(
        self,
        channel: SecureChannel,
        *,
        target: Callable[[], UploadTarget],
        blocks_per_ack: int,
        max_queue_size: int,
        timeouts: UploadTimeouts | None = None,
    ) -> None:
        self._channel = channel
        self._target = target
        self._timeouts: UploadTimeouts = timeouts if timeouts is not None else self
        self._blocks_per_ack = blocks_per_ack
        self._max_queue_size = max_queue_size
        self.pipe_probed: bool = False  # capability determined this connection
        self.pipe_supported: bool = False  # probe result (valid iff pipe_probed)
        # Pipe-partial support is inferred, then confirmed by the 0x0080 ACK flags
        # bit1: None = unknown, True = confirmed, False = rejected this connection
        # (older pipe-capable firmware NACKs the partial flag with 0x02).
        self.pipe_partial_supported: bool | None = None
        self._partial_unavailable_config: GlobalConfig | None = None

    def reset_pipe_state(self) -> None:
        """Forget what this connection learned about PIPE_WRITE and partial updates."""
        self.pipe_probed = False
        self.pipe_supported = False
        self.pipe_partial_supported = None
        self._partial_unavailable_config = None

    def _remember_partial_unavailable(self, display: DisplayConfig) -> None:
        config = self._target().config
        # Firmware also reports partial as unsupported outside a required temperature window.
        if config is not None and not any(
            mode.instance_number == display.instance_number
            and mode.name.lower() == "partial"
            and mode.temp_policy != 0
            and (mode.temp_min_c, mode.temp_max_c) != (0, 0)
            for mode in config.display_modes
        ):
            self._partial_unavailable_config = config

    @staticmethod
    def _raise_for_start_refusal(response: bytes, *, stored: bool = False) -> None:
        """Raise the typed error if ``response`` is a START NACK that names its reason.

        Checked before the generic handling so that "needs migration" or "panel busy" on a
        compressed START is reported as such instead of triggering the uncompressed retry.
        """
        nack = parse_nack(response)
        if nack is not None:
            raise_for_upload_start_refusal(*nack, stored=stored)

    def _color_scheme(self) -> ColorScheme:
        """The device's color scheme, raising RuntimeError when capabilities are unknown."""
        color_scheme = self._target().color_scheme
        if color_scheme is None:
            raise RuntimeError("Device capabilities unknown - interrogate first or provide config/capabilities")
        return color_scheme

    @property
    def _display_config(self) -> DisplayConfig | None:
        """The first display's config, or None when no config (or no display) is known."""
        return config.displays[0] if (config := self._target().config) and config.displays else None

    @property
    def supports_compression(self) -> bool:
        """Whether a compressed upload is worth attempting.

        Post-2.0 configs may advertise only streaming decompression (bit 0x01,
        historically ZIPXL) without the plain ZIP bit; firmware 2.0 accepts
        compressed uploads either way (<=1.81 NACKs without the ZIP bit and the
        upload falls back to uncompressed). Without a config, assume yes: the
        compressed START falls back to uncompressed when the device rejects it.
        """
        display = self._display_config
        return display is None or display.supports_zip or display.supports_streaming_decompression

    def pipe_write_allowed(self, display: DisplayConfig | None) -> bool:
        """Whether a PIPE_WRITE (0x0080) attempt may be made on this connection.

        Gated on the device config advertising pipe support (transmission_modes
        bit 0x10) — a device whose config lacks the bit never sees a 0x0080 probe.
        Also off when disabled by the caller (max_queue_size <= 1), when this
        connection already probed negative, and on LAN: PIPE_WRITE (0x0080-0x82)
        is forbidden there (SECTION 9 rule 2), so a large-frame transport streams
        via plain DIRECT_WRITE instead.
        """
        return (
            display is not None
            and display.supports_pipe_write
            and self._max_queue_size > 1
            and not (self.pipe_probed and not self.pipe_supported)
            and self._channel.transport.max_frame <= DEFAULT_MAX_FRAME
        )

    def refuse_config_in_other_form(self) -> None:
        """Refuse an upload the firmware cannot draw because of the form its config is stored in.

        A config stored as colour scheme 8 on firmware 3.2 (or as scheme 4 + frame_split HALVES
        before 3.2) keeps the device reachable but not drawing, and the firmware's NACK is a
        generic panel error. Any config write fixes it (``config_for_firmware``).

        Raises:
            ProtocolError: Saying so, before anything is sent.
        """
        target = self._target()
        if target.firmware is None or target.config is None:
            return
        if config_for_firmware(target.config, target.firmware, target.ident) is not target.config:
            raise ProtocolError(
                "The display's config is stored in a form this firmware cannot draw (colour scheme 8 and "
                "firmware 3.2 or later, or scheme 4 with frame_split HALVES before 3.2). Write the config "
                "again, for example with `opendisplay migrate`, and the library stores the right form."
            )

    def refuse_layout_not_honoured(self) -> None:
        """Refuse a frame laid out in an order the display does not apply (opendisplay_protocol.h § 11.3).

        A layout that reorders pixels is honoured by a display that reports the standard, or by
        OpenDisplay firmware 3.2 and later (``honours_frame_layout``). Other firmware takes the
        bytes as a linear frame and draws them scrambled, so nothing is sent. The caller reads the
        firmware version and READ_IDENT first; a display that did not answer READ_IDENT is refused.

        Raises:
            FrameLayoutError: Saying so, before anything is sent.
        """
        target = self._target()
        if target.frame_layout is None or not target.frame_layout.reorders:
            return
        if honours_frame_layout(target.firmware, target.ident):
            return
        if target.ident is None:
            why = "the display did not identify itself (READ_IDENT), so it cannot be shown to apply it"
        elif target.ident.third_party:
            # 0x80 means "implements the standard on other firmware", so it should report 9 or more;
            # one that does not gives no evidence that it applies the layout.
            why = (
                f"the display identifies as third-party firmware but reports proto_minor "
                f"{target.ident.proto_minor}, not the OpenDisplay standard's 9"
            )
        else:
            version = "unknown" if target.firmware is None else f"{target.firmware['major']}.{target.firmware['minor']}"
            why = f"OpenDisplay firmware applies it from 3.2, and this display runs {version}"
        raise FrameLayoutError(
            f"The display's frame layout reorders pixels, and {why}; refusing to send a frame it would draw "
            "scrambled. Update the firmware, or write a config whose 0x20 frame layout is linear."
        )

    async def upload_prepared(
        self,
        image_data: bytes,
        compressed_data: bytes | None,
        processed_image: Image.Image,
        refresh_mode: RefreshMode,
        compress: bool,
        progress_callback: Callable[[int, int], None] | None,
        state: PartialState | None,
    ) -> None:
        """Send an encoded frame: partial when ``state`` allows it, otherwise full.

        With a ``state`` a full upload commits a new etag, so the next upload can
        be a partial one against this frame. It refreshes in the requested mode;
        PARTIAL is not a mode for a whole new frame, so that request refreshes FULL.

        ``state`` is invalidated just before the first frame is sent and holds a frame again only
        after a success. From that first frame on, a lost reply or a cancelled call says nothing
        about what the panel shows, and a state that still named the old frame would let its next
        upload be skipped as unchanged. A refused START is not told apart: that costs one full
        update. An upload that fails before anything is sent leaves ``state`` as it was.

        Raises:
            ProtocolError: The stored config is in a form this firmware cannot draw
                (``refuse_config_in_other_form``).
            FrameLayoutError: The layout reorders pixels and the display does not apply it
                (``refuse_layout_not_honoured``).
        """
        self.refuse_config_in_other_form()
        self.refuse_layout_not_honoured()
        if state is None:
            await self.dispatch_upload(image_data, refresh_mode, compress, compressed_data, progress_callback)
            _LOGGER.info("Image upload complete")
            return

        with self._channel.before_next_write(state.invalidate):
            partial_outcome = await self.maybe_upload_partial(processed_image, state, progress_callback)
            if partial_outcome == "success":
                _LOGGER.info("Image upload complete (partial path)")
                return
            if partial_outcome == "no_change":
                _LOGGER.info("No pixels changed; skipping upload")
                return
            _LOGGER.info("Partial path unavailable or etag mismatch; continuing with full upload")

            full_refresh_mode = RefreshMode.FULL if refresh_mode is RefreshMode.PARTIAL else refresh_mode
            new_etag = _generate_etag()
            etag_committed = await self.dispatch_upload(
                image_data, full_refresh_mode, compress, compressed_data, progress_callback, new_etag=new_etag
            )
            _LOGGER.info("Image upload complete")
            self.update_partial_state(state, processed_image, new_etag if etag_committed else None)

    async def dispatch_upload(
        self,
        image_data: bytes,
        refresh_mode: RefreshMode,
        compress: bool,
        compressed_data: bytes | None,
        progress_callback: Callable[[int, int], None] | None,
        new_etag: int | None = None,
        *,
        armed: ArmedUpload | None = None,
    ) -> bool:
        """Choose compressed or uncompressed upload protocol and execute it.

        Returns True if the device committed ``new_etag`` (END-with-etag was
        sent), False if the firmware auto-completed the upload.
        """
        display_cfg = self._display_config
        supports_compression = self.supports_compression
        streaming_decompression = bool(display_cfg and display_cfg.supports_streaming_decompression)
        if (
            compress
            and supports_compression
            and (
                compressed_data is None
                or (streaming_decompression and zlib_window_bits(compressed_data) != FIRMWARE_ZLIB_WINDOW_BITS)
            )
        ):
            # Firmware only accepts zlib streams with a <=9-bit window (see
            # prepare_image), so the lazy deferred/partial-fallback compression
            # must use it too.
            compressed_data = compress_image_data(image_data, level=6, window_bits=FIRMWARE_ZLIB_WINDOW_BITS)

        within_compressed_limit = compressed_data is not None and (
            # The 50 KB cap protects the old buffered decompressor; streaming
            # decompression (bit 0x01) has no whole-blob buffer.
            streaming_decompression or len(compressed_data) < MAX_COMPRESSED_SIZE
        )
        if compress and supports_compression and compressed_data and within_compressed_limit:
            _LOGGER.info(
                "Using compressed upload protocol (size: %d bytes, zlib window: %d bits)",
                len(compressed_data),
                zlib_window_bits(compressed_data) or 0,
            )
            return await self.execute_upload(
                image_data,
                refresh_mode,
                use_compression=True,
                compressed_data=compressed_data,
                uncompressed_size=len(image_data),
                progress_callback=progress_callback,
                new_etag=new_etag,
                armed=armed,
            )

        # 4-gray ships the same two split planes (plane0 ++ plane1) over either
        # transport; the firmware streams them to PLANE_0/PLANE_1 whether they
        # arrive compressed or as raw 0x71 chunks, so no special-casing here.
        if compress and not supports_compression:
            _LOGGER.info("Device does not support compressed uploads, using uncompressed protocol")
        elif compress and compressed_data:
            _LOGGER.info("Compressed size exceeds %d bytes, using uncompressed protocol", MAX_COMPRESSED_SIZE)
        else:
            _LOGGER.info("Compression disabled or no compressed data, using uncompressed protocol")
        return await self.execute_upload(
            image_data,
            refresh_mode,
            use_compression=False,
            progress_callback=progress_callback,
            new_etag=new_etag,
            armed=armed,
        )

    @staticmethod
    def update_partial_state(state: PartialState, processed_image: Image.Image, etag: int | None) -> None:
        """After a full upload, refresh state to reflect what's now on the panel.

        ``etag`` is the etag committed to the device via END-with-etag, or None
        if the upload auto-completed (no etag was committed). When None, the
        device's displayed_etag was never set, so populating state.etag would
        make the next partial attempt fail ERR_ETAG_MISMATCH (or match a stale
        device etag and render against the wrong old plane). In that case
        invalidate the partial state so the next upload goes full.
        """
        if etag is None:
            state.invalidate()
            return
        palette_image = processed_image.convert("P") if processed_image.mode != "P" else processed_image
        state.commit(etag, palette_image.tobytes(), *processed_image.size)

    async def send_partial_chunks(
        self,
        remaining: bytes,
        stream_bytes: bytes,
        state: PartialState,
        progress_callback: Callable[[int, int], None] | None = None,
    ) -> str:
        """Send remaining 0x71 chunks and update upload progress.

        Returns "success", or "fallback_full" if the device NACKed a chunk
        before the refresh started (firmware aborts the partial on such a NACK,
        so a subsequent full upload is safe).
        """
        chunk_size = self._channel.direct_chunk_size()
        total_stream_bytes = len(stream_bytes)
        bytes_sent = total_stream_bytes - len(remaining)
        offset = 0
        while offset < len(remaining):
            chunk = remaining[offset : offset + chunk_size]
            # Write Without Response; the per-chunk ACK read below keeps flow control.
            await self._channel.write(build_direct_write_data_command(chunk, max_data_len=chunk_size), response=False)
            ack = await self._channel.read(self._timeouts.TIMEOUT_ACK)
            nack = parse_nack(ack)
            if nack is not None:
                opcode, err = nack
                _LOGGER.info(
                    "Partial upload rejected mid-stream (opcode=0x%02x err=0x%02x); falling back to full upload",
                    opcode,
                    err,
                )
                state.invalidate()
                return "fallback_full"
            validate_ack_response(ack, CommandCode.DIRECT_WRITE_DATA)
            offset += len(chunk)
            bytes_sent += len(chunk)
            if progress_callback is not None:
                progress_callback(bytes_sent, total_stream_bytes)
        return "success"

    async def maybe_upload_partial(
        self,
        processed_image: Image.Image,
        state: PartialState,
        progress_callback: Callable[[int, int], None] | None = None,
    ) -> str:
        """Try a partial upload using the 0x76 single-rectangle protocol."""
        # Resolve all partial-update preconditions in one pass (support checks,
        # state validation, diff computation, and region alignment).
        config = self._target().config
        region = compute_partial_region(processed_image, state, config, self._color_scheme())
        if not isinstance(region, str) and config is self._partial_unavailable_config:
            _LOGGER.info("Partial updates were refused on this connection; falling back to full upload")
            region = "fallback_full"
        if isinstance(region, str):
            return region

        display = region.display
        old_etag = state.etag  # sending the first START clears it from the state
        _LOGGER.debug(
            "Partial path diff: old_etag=0x%08x, image=%dx%d, rect=(%d,%d,%d,%d)",
            old_etag,
            region.width,
            region.height,
            region.rx,
            region.ry,
            region.rw,
            region.rh,
        )

        # Build logical stream from the changed rectangle only, then compress
        # when it reduces the transfer size.
        old_palette_image = region.palette_image.copy()
        old_palette_image.frombytes(region.old_palette)
        old_rect_bytes = encode_segment_wire(
            old_palette_image,
            region.rx,
            region.ry,
            region.rw,
            region.rh,
            region.color_scheme,
        )
        new_rect_bytes = encode_segment_wire(
            region.palette_image,
            region.rx,
            region.ry,
            region.rw,
            region.rh,
            region.color_scheme,
        )

        if display.plane_invert & PlaneInvert.PLANE_0:
            # The panel takes its one plane bit-inverted, in a partial window as in a full frame.
            old_rect_bytes = bytes(b ^ 0xFF for b in old_rect_bytes)
            new_rect_bytes = bytes(b ^ 0xFF for b in new_rect_bytes)
        logical_stream = build_partial_logical_stream(old_rect_bytes, new_rect_bytes)
        # A partial stream rides inside the 0x76 initial bytes; firmware only
        # accepts a <= 9-bit zlib window, so always use a 9-bit window (a 15-bit
        # window would be NACKed with ERR_PARTIAL_STREAM by 9-bit firmware).
        compressed_stream = compress_image_data(logical_stream, level=6, window_bits=FIRMWARE_ZLIB_WINDOW_BITS)
        use_compression = self.supports_compression and len(compressed_stream) < len(logical_stream)
        stream_bytes = compressed_stream if use_compression else logical_stream

        flags = 0
        if use_compression:
            flags |= PARTIAL_FLAG_COMPRESSED

        _LOGGER.debug(
            "Partial stream: rect=(%d,%d,%d,%d), uncompressed=%d, wire=%d, compressed=%s",
            region.rx,
            region.ry,
            region.rw,
            region.rh,
            len(logical_stream),
            len(stream_bytes),
            use_compression,
        )

        new_etag = _generate_etag()
        _LOGGER.debug("Partial upload: old_etag=0x%08x new_etag=0x%08x", old_etag, new_etag)

        # Pipe-first: ride the sliding window when PIPE_WRITE is allowed and
        # pipe-partial has not been disabled this connection. partial_update_support
        # != NONE is already guaranteed (compute_partial_region gated on it). Falls
        # back to the legacy 0x76 flow below on any None result.
        if self.pipe_write_allowed(display) and self.pipe_partial_supported is not False:
            total_size = len(logical_stream)
            try:
                params = await self.negotiate_pipe_partial(use_compression, total_size, old_etag, region)
            except _PipePartialEtagMismatch:
                # Device already cleared its etag — a 0x76 retry would mismatch
                # again, so skip straight to a full upload.
                _LOGGER.info("pipe-partial etag mismatch (0x05); clearing state, falling back to full")
                state.invalidate()
                return "fallback_full"
            except _PipePartialRejected as exc:
                # 0x76 runs identical bpp/rect checks and would fail identically.
                _LOGGER.info("pipe-partial rejected (%s); clearing state, falling back to full", exc)
                state.invalidate()
                return "fallback_full"
            if params is not None:
                # Negotiation may have downgraded compressed→uncompressed (NACK 0x02).
                payload = compressed_stream if params.compressed else logical_stream
                try:
                    await self.run_pipe_upload(payload, params, RefreshMode.PARTIAL, progress_callback, new_etag)
                except RefreshTimeoutError:
                    # 0x74 after END_ACK: firmware already cleared its etag on
                    # the failed refresh; re-raise (parity with the 0x76 path).
                    # Note a read timeout on the post-DATA reads deliberately
                    # propagates too (not caught below): the END may already have
                    # committed on the device, so falling back to full and
                    # re-baselining state on an unknown outcome would be unsafe.
                    raise
                except (AuthenticationError, IntegrityCheckError):
                    # An auth/session failure or a decrypt-integrity rejection is NOT
                    # a clean, safe-to-retry protocol abort. Auth errors MUST surface
                    # so the caller (e.g. Home Assistant) can trigger reauth instead
                    # of silently retrying; an integrity failure signals an out-of-sync
                    # encrypted channel that a full upload over the same session would
                    # likely hit again. Masking either as a full-upload fallback would
                    # hide it, so re-raise. Only the genuine protocol NACKs below are
                    # safe to recover from with a full upload.
                    raise
                except ProtocolError as exc:
                    # Mid-stream NACK / MAX_RETX / END NACK before any refresh — the
                    # transfer aborted cleanly, so a full upload is safe.
                    _LOGGER.info("pipe-partial upload failed (%s); clearing state, falling back to full", exc)
                    state.invalidate()
                    return "fallback_full"
                state.commit(new_etag, region.new_palette, region.width, region.height)
                return "success"
            # params is None → fall through to the legacy 0x76 flow unchanged.

        # Start partial upload (0x76), stream remaining 0x71 chunks, and finish
        # with partial refresh.
        max_start = self._channel.start_payload_limit()
        start_pkt, remaining = build_direct_write_partial_start(
            old_etag=old_etag,
            new_etag=new_etag,
            flags=flags,
            x=region.rx,
            y=region.ry,
            width=region.rw,
            height=region.rh,
            stream_bytes=stream_bytes,
            max_start_payload=max_start,
        )
        await self._channel.write(start_pkt)
        try:
            response = await self._channel.read(self._timeouts.TIMEOUT_ACK)
            nack = parse_nack(response)
            if nack is not None:
                opcode, err = nack
                raise_for_upload_start_refusal(opcode, err)
                if nack == (CommandCode.DIRECT_WRITE_PARTIAL_START, ERR_PARTIAL_UNSUPPORTED):
                    self._remember_partial_unavailable(display)
                # No partial data has been applied yet, so any pre-refresh 0x76
                # NACK (etag mismatch, rect OOB/align, flags, unsupported, ...) is
                # safe to recover from by falling back to a full upload rather than
                # raising and losing the upload entirely.
                _LOGGER.info(
                    "Partial upload rejected at START (opcode=0x%02x err=0x%02x); falling back to full upload",
                    opcode,
                    err,
                )
                state.invalidate()
                return "fallback_full"
            validate_ack_response(response, CommandCode.DIRECT_WRITE_PARTIAL_START)
        except (OpenDisplayTimeoutError, InvalidResponseError):
            _LOGGER.info("Partial upload start was not acknowledged; falling back to full upload")
            return "fallback_full"

        if await self.send_partial_chunks(remaining, stream_bytes, state, progress_callback) == "fallback_full":
            return "fallback_full"

        await self._channel.write(build_direct_write_end_command(RefreshMode.PARTIAL.value))
        response = await self._channel.read(self._timeouts.TIMEOUT_ACK)
        validate_ack_response(response, CommandCode.DIRECT_WRITE_END)
        await self.await_refresh_complete()

        state.commit(new_etag, region.new_palette, region.width, region.height)
        return "success"

    async def _write_start(self, start_cmd: bytes, *, armed: ArmedUpload | None = None) -> bytes:
        """Write a DIRECT_WRITE START and return the answer; a busy panel gets one more try.

        ``[FF][70][09][00]`` (panel busy) is retried once after ``PANEL_BUSY_RETRY_S``
        (opendisplay_protocol.h § 11.2(12)); a second one raises ``PanelBusyError``.

        Raises:
            NeedsMigrationError, PanelBusyError: A START refusal that names its reason.
        """
        await self._channel.write(start_cmd)
        if armed is not None:
            response = await self._channel.read(armed.start_timeout)
            if response != b"\x00\x70":
                self._check_armed_start_refusal(response, CommandCode.DIRECT_WRITE_START, armed)
                raise InvalidResponseError(f"Armed DIRECT_WRITE START refused or malformed: {response.hex(' ')}")
            armed.mark_arm_spent()
            return response
        response = await self._channel.read(self._timeouts.TIMEOUT_FIRST_CHUNK)
        try:
            self._raise_for_start_refusal(response)
        except PanelBusyError:
            _LOGGER.info("The panel is busy; sending START once more in %.0f s", PANEL_BUSY_RETRY_S)
            await asyncio.sleep(PANEL_BUSY_RETRY_S)
            await self._channel.write(start_cmd)
            response = await self._channel.read(self._timeouts.TIMEOUT_FIRST_CHUNK)
            self._raise_for_start_refusal(response)
        return response

    async def execute_upload(
        self,
        image_data: bytes,
        refresh_mode: RefreshMode,
        use_compression: bool = False,
        compressed_data: bytes | None = None,
        uncompressed_size: int | None = None,
        progress_callback: Callable[[int, int], None] | None = None,
        new_etag: int | None = None,
        *,
        armed: ArmedUpload | None = None,
    ) -> bool:
        """Execute image upload using compressed or uncompressed protocol.

        Args:
            image_data: Raw uncompressed image data (always needed for uncompressed)
            refresh_mode: Display refresh mode
            use_compression: True to use compressed protocol
            compressed_data: Compressed data (required if use_compression=True)
            uncompressed_size: Original size (required if use_compression=True)

        Returns:
            True if ``new_etag`` was committed via END-with-etag, False if the
            firmware auto-completed the upload (no etag committed).

        Raises:
            ProtocolError: If upload fails
        """
        # 0. Sliding-window (PIPE_WRITE) attempt (see _pipe_write_allowed). The
        # 0x0080 negotiation below remains authoritative for the transfer
        # parameters when the gate passes.
        stored = armed is not None
        if self.pipe_write_allowed(self._display_config):
            total_size = len(image_data)
            params = await self.negotiate_pipe(use_compression, total_size, armed=armed)
            self.pipe_probed = True
            if params is not None:
                self.pipe_supported = True
                # Negotiation may have downgraded compressed→uncompressed (NACK 0x02).
                if params.compressed and compressed_data is not None:
                    payload = compressed_data
                else:
                    payload = image_data
                    if params.compressed:
                        # Contract: use_compression implies compressed_data; guard anyway.
                        params = PipeParams(params.window, params.ack_every, params.max_frame, params.selective, False)
                return await self.run_pipe_upload(
                    payload, params, refresh_mode, progress_callback, new_etag, stored=stored
                )
            self.pipe_supported = False
            _LOGGER.info("PIPE_WRITE unavailable on %s; using legacy direct-write flow", self._target().name)
            # Fall through to the untouched legacy flow below.

        # 1. Send START command (different for each protocol)
        if use_compression:
            if uncompressed_size is None or compressed_data is None:
                raise ValueError("uncompressed_size and compressed_data are required when use_compression=True")
            max_start = self._channel.start_payload_limit()
            start_cmd, remaining_compressed = build_direct_write_start_compressed(
                uncompressed_size, compressed_data, max_start_payload=max_start
            )
        else:
            start_cmd = build_direct_write_start_uncompressed()
            remaining_compressed = None

        # 2. Wait for START ACK — firmware initializes display hardware here, which can be slow
        response = await self._write_start(start_cmd, armed=armed)
        try:
            validate_ack_response(response, CommandCode.DIRECT_WRITE_START)
        except InvalidResponseError:
            # _write_start has already rejected any non-ACK for a stored upload.
            if not use_compression:
                raise
            # Device rejected the compressed START. Fall back to the uncompressed
            # protocol and retry; the same image_data (for 4-gray, the two split
            # planes) streams fine uncompressed. Firmware may report the failure as
            # the legacy {0xFF, 0xFF} frame or the spec-conformant {0xFF, 0x70}
            # ({0xFF, <cmd low byte>}); both are recognized as the same signal.
            if is_compressed_failure_frame(response):
                _LOGGER.warning(
                    "Device signalled compressed-write failure (0x%04x); falling back to uncompressed",
                    int.from_bytes(response[:2], "big"),
                )
            else:
                _LOGGER.warning(
                    "Compressed START rejected by device (0x%04x); falling back to uncompressed",
                    int.from_bytes(response[:2], "big"),
                )
            use_compression = False
            start_cmd = build_direct_write_start_uncompressed()
            response = await self._write_start(start_cmd)
            validate_ack_response(response, CommandCode.DIRECT_WRITE_START)

        # 3. Send data chunks: whatever the compressed START could not carry, or
        # the whole uncompressed frame.
        chunk_data = remaining_compressed if use_compression else image_data
        auto_completed = False
        if chunk_data:
            auto_completed = await self.send_data_chunks(chunk_data, progress_callback)

        # 4. Send END (unless device auto-triggered refresh), then wait for 0x73
        if not auto_completed:
            end_cmd = (
                build_direct_write_end_with_etag(refresh_mode.value, new_etag)
                if new_etag is not None
                else build_direct_write_end_command(refresh_mode.value)
            )
            await self._channel.write(end_cmd)

            # END triggers the SPI write and/or refresh on device before the ACK is sent.
            # Both paths can block up to ~60s on slow displays (Spectra/ACeP).
            end_ack_timeout = (
                self._timeouts.TIMEOUT_COMPRESSED_END_ACK
                if use_compression
                else self._timeouts.TIMEOUT_UNCOMPRESSED_END_ACK
            )
            response = await self._channel.read(end_ack_timeout)
            validate_ack_response(response, CommandCode.DIRECT_WRITE_END)
        await self.await_refresh_complete(stored=stored)

        # The etag is only committed on the device when we send END-with-etag;
        # a firmware auto-END (auto_completed) never sets displayed_etag.
        return not auto_completed and new_etag is not None

    async def await_refresh_complete(self, *, stored: bool = False) -> None:
        """Wait for the panel refresh that follows a completed transfer (0x73).

        Raises:
            RefreshTimeoutError: If the device reports a refresh timeout (0x74)
            ProtocolError: If any other frame arrives instead
        """
        if stored:
            await self._await_store_complete()
            return
        _LOGGER.debug("Display refresh started, waiting for completion...")
        response = await self._channel.read(self._timeouts.TIMEOUT_REFRESH)
        command, _ = check_response_type(response)
        if command == CommandCode.DIRECT_WRITE_REFRESH_TIMEOUT:
            raise RefreshTimeoutError("Display refresh timed out (device sent 0x74)")
        if command != CommandCode.DIRECT_WRITE_REFRESH_COMPLETE:
            raise ProtocolError(f"Unexpected response waiting for refresh: {command.name} (0x{command:04x})")
        _LOGGER.info("Display refresh complete")

    async def _await_store_complete(self) -> None:
        """Require the slot commit notification, including after an accepted END."""
        try:
            response = await self._channel.read(max(130.0, self._timeouts.TIMEOUT_REFRESH))
        except OpenDisplayTimeoutError as err:
            raise OpenDisplayTimeoutError("Image slot completion timed out; check the slot with FLASH_LIST") from err
        if response != b"\x00\x73":
            raise ProtocolError(f"Image slot commit failed ({response.hex(' ')}); check the slot with FLASH_LIST")
        _LOGGER.info("Image slot committed")

    async def send_data_chunks(
        self,
        image_data: bytes,
        progress_callback: Callable[[int, int], None] | None = None,
        *,
        named_store_timeout: float | None = None,
        max_frame: int | None = None,
    ) -> bool:
        """Send image data chunks, waiting for ACK after each.

        Returns:
            True if the device sent 0x72 in place of a 0x71 ACK, meaning it
            auto-triggered the refresh (uncompressed protocol, buffer full).
            Caller must NOT send an explicit END in this case.
            False on normal completion — caller should send END.

        Raises:
            ProtocolError: If device responds with an unexpected code
            OpenDisplayTimeoutError: If no response within the DATA-ACK budget

        Reads use TIMEOUT_DIRECT_WRITE_DATA_ACK rather than the general
        TIMEOUT_ACK: every 0x0071 ACK waits on a blocking panel write, so the 5s
        command-ack budget is never right here.
        """
        bytes_sent = 0
        chunks_sent = 0

        chunk_size = self._channel.direct_chunk_size(max_frame)
        timeout = self._timeouts.TIMEOUT_DIRECT_WRITE_DATA_ACK if named_store_timeout is None else named_store_timeout
        while bytes_sent < len(image_data):
            chunk_data = image_data[bytes_sent : bytes_sent + chunk_size]

            # Send the data chunk without waiting for the ATT write confirmation
            # (Write Without Response). Flow control is preserved by the per-chunk
            # application ACK read below, so only one write is ever in flight.
            await self._channel.write(
                build_direct_write_data_command(chunk_data, max_data_len=chunk_size), response=False
            )
            bytes_sent += len(chunk_data)
            chunks_sent += 1

            if progress_callback is not None:
                progress_callback(bytes_sent, len(image_data))

            response = await self._channel.read(timeout)
            if named_store_timeout is not None:
                validate_named_store_data_response(response)
                continue
            command, _ = check_response_type(response)

            if command == CommandCode.DIRECT_WRITE_END:
                # Device auto-triggered refresh (buffer full) and sent 0x72
                # instead of 0x71. No explicit END should follow.
                _LOGGER.debug(
                    "Device auto-completed upload after %d bytes (%d chunks)",
                    bytes_sent,
                    chunks_sent,
                )
                return True

            if command != CommandCode.DIRECT_WRITE_DATA:
                raise ProtocolError(f"Unexpected response during upload: {command.name} (0x{command:04x})")

            if chunks_sent % 50 == 0 or bytes_sent >= len(image_data):
                _LOGGER.debug(
                    "Sent %d/%d bytes (%.1f%%)",
                    bytes_sent,
                    len(image_data),
                    bytes_sent / len(image_data) * 100,
                )

        _LOGGER.debug("All data chunks sent (%d chunks total)", chunks_sent)
        return False

    def qualified_pipe_start(self, total_size: int, max_frame: int, *, compressed: bool) -> bytes:
        """Build a full-frame PIPE START with a DATA ACK for every frame."""
        frame = min(max_frame, DEFAULT_MAX_FRAME)
        if self._channel.pipe_data_size(frame) < 1:
            raise ProtocolError("The connection cannot carry qualified PIPE_WRITE DATA")
        window = max(1, min(self._max_queue_size, 32))
        return build_pipe_write_start_command(compressed, window, 1, frame, total_size)

    async def negotiate_pipe(
        self,
        compressed: bool,
        total_size: int,
        _retry_uncompressed: bool = True,
        *,
        armed: ArmedUpload | None = None,
    ) -> PipeParams | None:
        """Probe + negotiate a sliding-window transfer via 0x0080.

        Sends PIPE_WRITE_START and waits ``TIMEOUT_PIPE_START`` for the response.
        Attempts are config-gated (transmission_modes bit 0x10), so this is a plain
        command timeout rather than a discovery probe. Silence (stale config bit on
        pipe-less firmware) or an unrecoverable NACK returns
        None → the caller falls back to the legacy 0x70 flow. A NACK err 0x02
        (compression unsupported) on a compressed request retries 0x0080 once
        uncompressed before giving up.

        Returns:
            PipeParams (effective, post-min-rule) on success, else None.
        """
        req_frame = self._channel.transport.max_frame  # transport frame ceiling; our client_max_frame (BLE=244)
        # The 0x0080 is the single pre-stream write; _write re-authenticates here
        # (once, never again mid-stream).
        # Stored uploads cannot probe a compressed tail by retransmitting it.
        ack_every = self._blocks_per_ack if armed is None else 1
        await self._channel.write(
            build_pipe_write_start_command(compressed, self._max_queue_size, ack_every, req_frame, total_size)
        )
        if armed is not None:
            return await self._read_armed_pipe_start(compressed, armed)
        try:
            resp = await self._channel.read(TIMEOUT_PIPE_START)
        except OpenDisplayTimeoutError:
            _LOGGER.debug("No 0x0080 response within %.1fs; firmware lacks PIPE_WRITE", TIMEOUT_PIPE_START)
            return None

        try:
            ok, payload = parse_pipe_start_response(resp)
        except InvalidResponseError as err:
            _LOGGER.debug("Garbled 0x0080 response (%s); falling back to legacy", err)
            return None

        if not ok:
            err_code = cast(int, payload)
            raise_for_upload_start_refusal(CommandCode.PIPE_WRITE_START & 0xFF, err_code)
            if err_code == PIPE_START_NACK_COMPRESSION and compressed and _retry_uncompressed:
                _LOGGER.info("Device rejected compressed PIPE_WRITE (err 0x02); retrying uncompressed")
                return await self.negotiate_pipe(False, total_size, _retry_uncompressed=False)
            _LOGGER.info("PIPE_WRITE START NACK (err 0x%02x); falling back to legacy", err_code)
            return None

        return self.effective_pipe_params(cast("tuple[int, int, int, int, int]", payload), compressed, partial=False)

    def _check_armed_start_refusal(self, response: bytes, opcode: CommandCode, armed: ArmedUpload) -> None:
        """Record refusals known to follow the arm take before reporting the error."""
        nack = parse_nack(response)
        err = nack[1] if nack is not None and nack[0] == opcode else None
        if err == UPLOAD_START_NACK_STORE_FAILED:
            # 0x0A is emitted only after taking an arm, even without READ_IDENT.
            armed.mark_arm_spent()
        else:
            ident = self._target().ident
            if ident is not None and ident.proto_minor >= 10:
                # 2.10 moved arm taking before validation. PIPE BAD_HEADER also covers
                # unclassified or wrong-origin STARTs, so it cannot prove the arm was taken.
                if opcode == CommandCode.DIRECT_WRITE_START:
                    spent = response == b"\xff\x70" or err in (
                        UPLOAD_START_NACK_NEEDS_MIGRATION,
                        UPLOAD_START_NACK_PANEL_BUSY,
                    )
                else:
                    spent = err in (
                        PIPE_START_NACK_COMPRESSION,
                        PIPE_START_NACK_SIZE,
                        UPLOAD_START_NACK_NEEDS_MIGRATION,
                    )
                if spent:
                    armed.mark_arm_spent()
        if err is not None:
            raise_for_upload_start_refusal(opcode, err, stored=True)

    async def _read_armed_pipe_start(self, compressed: bool, armed: ArmedUpload) -> PipeParams:
        """Require a full-frame START ACK; every refusal stops the stored upload."""
        response = await self._channel.read(armed.start_timeout)
        self._check_armed_start_refusal(response, CommandCode.PIPE_WRITE_START, armed)
        ok, payload = parse_pipe_start_response(response)
        if not ok or len(response) != 8:
            raise InvalidResponseError(f"Armed PIPE_WRITE START refused or malformed: {response.hex(' ')}")
        ack = cast("tuple[int, int, int, int, int]", payload)
        version, window, cadence, frame, flags = ack
        if (
            version != PIPE_VERSION
            or not all(1 <= value <= 32 for value in (window, cadence))
            or frame > DEFAULT_MAX_FRAME
            or self._channel.pipe_data_size(frame) < 1
            or flags & PIPE_FLAG_PARTIAL
        ):
            raise InvalidResponseError(f"Malformed armed PIPE_WRITE START ACK: {response.hex(' ')}")
        armed.mark_arm_spent()
        return self.effective_pipe_params(ack, compressed, partial=False, ack_every=1)

    def effective_pipe_params(
        self, ack: tuple[int, int, int, int, int], compressed: bool, *, partial: bool, ack_every: int | None = None
    ) -> PipeParams:
        """Apply the min-rule (Part 1 §1.1) to a 0x0080 ACK — computed identically to firmware."""
        ver, dev_max_window, dev_max_ack_every, dev_max_frame, flags = ack
        w_eff = max(1, min(self._max_queue_size, dev_max_window, 32))
        n_eff = max(1, min(ack_every or self._blocks_per_ack, dev_max_ack_every, w_eff))
        frame_eff = min(self._channel.transport.max_frame, dev_max_frame)
        selective = bool(flags & 0x01)
        _LOGGER.info(
            "%s negotiated: W=%d N=%d frame=%d selective=%s compressed=%s (dev max %d/%d/%d, ver %d)",
            "pipe-partial" if partial else "PIPE_WRITE",
            w_eff,
            n_eff,
            frame_eff,
            selective,
            compressed,
            dev_max_window,
            dev_max_ack_every,
            dev_max_frame,
            ver,
        )
        return PipeParams(w_eff, n_eff, frame_eff, selective, compressed, partial=partial)

    async def negotiate_pipe_partial(
        self,
        compressed: bool,
        total_size: int,
        old_etag: int,
        region: PartialRegion,
        _retry_uncompressed: bool = True,
    ) -> PipeParams | None:
        """Probe + negotiate a partial-region sliding-window transfer via 0x0080.

        Sends an extended PIPE_WRITE_START (flags bit1 + 12-byte geometry) and
        interprets the response per Part 1 §1.2. A partial 0x0080 is a valid pipe
        probe, so this also updates ``pipe_probed`` / ``pipe_supported``.

        Returns:
            PipeParams(partial=True) on an ACK confirming partial (flags bit1),
            or None when the caller should fall back to the legacy 0x76 flow
            (silence / garble / other NACK / partial-flag rejected / bit1 clear).

        Raises:
            _PipePartialEtagMismatch: NACK 0x05 — caller skips 0x76, goes full.
            _PipePartialRejected: NACK 0x06/0x07 — caller skips 0x76, goes full.
        """
        req_frame = self._channel.transport.max_frame  # transport frame ceiling; our client_max_frame (BLE=244)
        partial = PipePartialRequest(old_etag=old_etag, x=region.rx, y=region.ry, w=region.rw, h=region.rh)
        # The 0x0080 is the single pre-stream write; _write re-authenticates here
        # (once, never again mid-stream).
        await self._channel.write(
            build_pipe_write_start_command(
                compressed,
                self._max_queue_size,
                self._blocks_per_ack,
                req_frame,
                total_size,
                partial=partial,
            )
        )
        try:
            with redraw.no_wait():  # firmware without PIPE_WRITE answers with silence
                resp = await self._channel.read(TIMEOUT_PIPE_START)
        except OpenDisplayTimeoutError:
            _LOGGER.debug("No 0x0080 partial response within %.1fs; firmware lacks PIPE_WRITE", TIMEOUT_PIPE_START)
            self.pipe_probed = True
            self.pipe_supported = False
            return None

        try:
            ok, payload = parse_pipe_start_response(resp)
        except InvalidResponseError as err:
            _LOGGER.debug("Garbled 0x0080 partial response (%s); falling back to legacy", err)
            self.pipe_probed = True
            self.pipe_supported = False
            return None

        if not ok:
            err_code = cast(int, payload)
            raise_for_upload_start_refusal(CommandCode.PIPE_WRITE_START & 0xFF, err_code)
            # The device answered 0x0080, so pipe write itself is supported.
            self.pipe_probed = True
            self.pipe_supported = True
            if err_code == PIPE_START_NACK_COMPRESSION and compressed and _retry_uncompressed:
                _LOGGER.info("Device rejected compressed pipe-partial (err 0x02); retrying uncompressed still-partial")
                return await self.negotiate_pipe_partial(False, total_size, old_etag, region, _retry_uncompressed=False)
            if err_code == PIPE_START_NACK_COMPRESSION:
                # A second 0x02 (or 0x02 on an already-uncompressed request) means
                # the partial flag bit itself is unknown — older pipe-capable
                # firmware. Cache the negative so we never re-send a partial 0x0080
                # this connection.
                _LOGGER.info("Device rejected the pipe-partial flag (err 0x02); disabling pipe-partial this connection")
                self.pipe_partial_supported = False
                return None
            if err_code == PIPE_START_NACK_ETAG_MISMATCH:
                raise _PipePartialEtagMismatch("Device rejected pipe-partial START: displayed etag mismatch (0x05)")
            if err_code in (PIPE_START_NACK_PARTIAL_UNSUPPORTED, PIPE_START_NACK_RECT_INVALID):
                if err_code == PIPE_START_NACK_PARTIAL_UNSUPPORTED:
                    self.pipe_partial_supported = False
                    if parse_nack(resp) == (CommandCode.PIPE_WRITE_START, err_code):
                        self._remember_partial_unavailable(region.display)
                raise _PipePartialRejected(f"Device rejected pipe-partial START (err 0x{err_code:02x})")
            _LOGGER.info("pipe-partial START NACK (err 0x%02x); falling back to legacy", err_code)
            return None

        ack = cast("tuple[int, int, int, int, int]", payload)
        # A valid ACK is a valid pipe probe.
        self.pipe_probed = True
        self.pipe_supported = True
        if not ack[4] & PIPE_FLAG_PARTIAL:
            # Requested partial but the device did not confirm bit1 → older
            # pipe-capable firmware. Abandon the pipe attempt; the subsequent 0x76
            # START resets the orphaned firmware session (Part 1 §1.2).
            _LOGGER.info("Device ACKed 0x0080 without the partial bit; pipe-partial unsupported this connection")
            self.pipe_partial_supported = False
            return None
        self.pipe_partial_supported = True
        return self.effective_pipe_params(ack, compressed, partial=True)

    async def run_pipe_upload(
        self,
        payload: bytes,
        params: PipeParams,
        refresh_mode: RefreshMode,
        progress_callback: Callable[[int, int], None] | None,
        new_etag: int | None,
        *,
        stored: bool = False,
    ) -> bool:
        """Split, stream, END, and await refresh for a sliding-window transfer.

        Returns True if ``new_etag`` was committed via END-with-etag, False if the
        firmware auto-completed the upload (no etag committed).
        """
        size = self._channel.pipe_data_size(params.max_frame)
        if size < 1:
            raise ProtocolError(f"Negotiated pipe frame {params.max_frame} too small for a data byte")
        # Always keep at least one frame so the receiver's total check + END
        # handshake run even for an empty payload (mirrors legacy START/END).
        chunks = [payload[i : i + size] for i in range(0, len(payload), size)] or [b""]
        if params.partial and new_etag is None:
            # An etag-less partial END would make firmware commit displayed_etag=0
            # on a successful refresh, silently desyncing the client PartialState.
            raise ProtocolError("PIPE_WRITE partial transfer requires a new_etag for the END commit")
        chunk_timeout = (
            self._timeouts.TIMEOUT_PIPE_DATA_COMPRESSED
            if params.compressed
            else self._timeouts.TIMEOUT_PIPE_DATA_UNCOMPRESSED
        )

        auto_completed = await self.send_pipe_chunks(chunks, params, chunk_timeout, progress_callback, stored=stored)
        # Uncompressed full-frame transfers ALWAYS auto-complete (firmware
        # resets pipe state and sends an unsolicited END_ACK once total_size is
        # reached), so the explicit END path below is skipped there. Compressed
        # and partial transfers use the explicit END (partial firmware never
        # auto-completes — Part 1 §1.5). Sending an END after auto-complete
        # would be NACKed and desync etag accounting.
        if params.partial and auto_completed:
            # Partial firmware must never auto-complete; an unsolicited END_ACK
            # here is a contract violation (would have refreshed FULL, not
            # REFRESH_PARTIAL, with no committed etag).
            raise ProtocolError("PIPE_WRITE partial transfer auto-completed unexpectedly (unsolicited END_ACK)")
        if not auto_completed:
            await self.await_pipe_end_ack(refresh_mode, new_etag, params)

        await self.await_refresh_complete(stored=stored)
        return not auto_completed and new_etag is not None

    async def send_pipe_chunks(  # pylint: disable=too-many-locals,too-many-branches,too-many-statements
        self,
        chunks: list[bytes],
        params: PipeParams,
        chunk_timeout: float,
        progress_callback: Callable[[int, int], None] | None = None,
        *,
        stored: bool = False,
        qualified: bool = False,
    ) -> bool:
        """QUIC-style selective-repeat sender for PIPE_WRITE data frames.

        Keeps up to ``params.window`` frames in flight (span-based tokens), refunds
        tokens on ACK, retransmits only missing chunks (selective repeat) — or
        rewinds when the receiver does not buffer out-of-order (bit0 clear).

        Completion contract is set by ``explicit_end = params.compressed or
        params.partial``:
        - explicit-END path (compressed OR partial): returns once every chunk is
          acked; the caller sends the explicit 0x0082 END. Compressed firmware can
          only verify totals at zlib flush; partial firmware never auto-completes
          (Part 1 §1.5) because only the 0x0082 carries the refresh mode + new_etag.
          A tail of < N_eff unacked frames never earns a cadence ACK, so the tail
          wait uses TIMEOUT_PIPE_TAIL_FLUSH and a dup-probe instead of stalling
          on chunk_timeout.
        - auto-complete path (uncompressed full-frame only): the client sends
          exactly total_size bytes, so firmware ALWAYS auto-completes — flush-ACK,
          then an unsolicited {0x00,0x82}, resetting its pipe state before any
          explicit END could arrive. This sender therefore keeps reading past the
          flush-ACK until that END_ACK and returns True (mirroring legacy
          send_data_chunks' 0x72-in-place-of-0x71 handling); the caller must NOT
          send END.

        Returns:
            True if the device auto-completed (unsolicited END_ACK — only the
            uncompressed full-frame path), False on normal explicit-END completion
            (compressed or partial; caller sends END).

        Raises:
            ProtocolError: On a fatal NACK, MAX_RETX/MAX_PTO exhaustion, a missing
                auto-complete END_ACK, or an unexpected frame.
        """
        n = len(chunks)
        window = params.window
        # Partial transfers never auto-complete (Part 1 §1.5), so they use the
        # same explicit-END completion contract compressed transfers use today.
        explicit_end = params.compressed or params.partial
        # Flat 3*W is fine for small transfers but starves multi-thousand-chunk
        # uploads (E1004 ~960KB): BLE write-without-response drops are normal and
        # legitimately need more repairs. Match the web client's scaled budget.
        max_retx = max(3 * window, math.ceil(n * PIPE_MAX_RETX_FRACTION))
        acked: set[int] = set()
        window_base = 0  # lowest unacked
        next_to_send = 0
        pending_retx: dict[int, int] = {}  # missing idx → ACKs seen since last (re)transmit
        retx_count = 0
        pto_count = 0
        stall_acks = 0  # consecutive ACKs that neither advance window_base nor expose a hole
        bytes_total = sum(len(c) for c in chunks)
        bytes_sent_hw = 0

        async def _send(idx: int) -> None:
            await self._channel.write_stream_frame(
                build_pipe_write_data_command(idx % 256, chunks[idx]), response=False
            )

        while True:
            # 1. Send new chunks while span-tokens are available.
            while next_to_send < n and (next_to_send - window_base) < window:
                await _send(next_to_send)
                bytes_sent_hw += len(chunks[next_to_send])
                if progress_callback is not None:
                    progress_callback(min(bytes_sent_hw, bytes_total), bytes_total)
                next_to_send += 1

            # Explicit-END (compressed or partial): all acked → done, caller sends
            # the explicit END. Uncompressed full-frame: keep reading for the
            # unsolicited auto-complete END_ACK.
            if window_base >= n and explicit_end:
                break

            # 2. Block for an ACK (credit exhausted or tail pending). Compressed
            # tail (< N_eff unacked frames, no holes) will never earn a cadence
            # ACK, so wait only briefly before dup-probing — never send END with
            # unacked chunks (a genuinely lost tail chunk must be repaired by
            # retransmit, not surface as a fatal END NACK at zlib flush).
            tail_flush = (
                explicit_end
                and next_to_send >= n
                and 0 < n - window_base < params.ack_every
                and not (acked and max(acked) >= window_base)  # no known holes
            )
            read_timeout = self._timeouts.TIMEOUT_PIPE_TAIL_FLUSH if tail_flush else chunk_timeout
            try:
                # START was answered. Keep both DATA and tail timeouts short for loss recovery.
                with redraw.no_wait():
                    resp = await self._channel.read(read_timeout)
            except OpenDisplayTimeoutError:
                if stored:
                    raise
                if window_base >= n:
                    # Uncompressed with everything acked: firmware owes the
                    # unsolicited END_ACK; there is nothing left to probe.
                    raise ProtocolError("PIPE_WRITE aborted: auto-complete END_ACK never arrived") from None
                pto_count += 1
                if pto_count >= MAX_PTO:
                    raise ProtocolError(f"PIPE_WRITE aborted: no ACK progress after {MAX_PTO} PTO probes") from None
                # PTO / tail-flush dup-probe: resend the oldest unacked chunk
                # (fresh nonce); a duplicate elicits an immediate ACK.
                await _send(window_base)
                retx_count += 1
                if retx_count > max_retx:
                    raise ProtocolError(f"PIPE_WRITE aborted: MAX_RETX ({max_retx}) exceeded (PTO)") from None
                continue

            kind = classify_pipe_frame(resp)
            if kind == PIPE_FRAME_NACK:
                err, _hs, _mask = parse_pipe_data_nack(resp)
                raise ProtocolError(f"PIPE_WRITE data NACK err=0x{err:02x} (fatal)")
            if kind == PIPE_FRAME_END_ACK:
                if qualified and (explicit_end or next_to_send != n):
                    raise ProtocolError("Unexpected END ACK during qualified PIPE_WRITE DATA")
                # Unsolicited auto-complete: the receiver confirms it holds the full
                # image (accepted total reached total_size), so it is authoritative
                # and terminal — even if a final local ACK was lost. Mirrors legacy
                # 0x72 auto-finish; the client sends no explicit END.
                if window_base < n:
                    _LOGGER.debug("PIPE auto-complete END_ACK with %d/%d chunks locally acked", len(acked), n)
                return True
            if kind != PIPE_FRAME_ACK:
                raise ProtocolError(f"Unexpected pipe frame during send: {resp[:8].hex()}")

            # 3. Process the ACK — refund tokens over the contiguous acked prefix.
            pto_count = 0
            highest_seen, ack_mask = parse_pipe_data_ack(resp)
            acked |= unpack_ack_ranges(highest_seen, ack_mask, window_base)
            prev_base = window_base
            while window_base in acked:
                pending_retx.pop(window_base, None)
                window_base += 1
            # Progress bound: an ACK stream that never advances the cumulative
            # point and never exposes a hole would otherwise reset pto_count each
            # pass and loop forever (only reachable with pathological firmware —
            # real firmware ACKs in response to frames, not unsolicited).
            if window_base > prev_base:
                stall_acks = 0
            if window_base >= n:
                # Loop top: explicit-end (compressed or partial) breaks (caller
                # sends END); uncompressed full-frame keeps reading for the
                # unsolicited auto-complete END_ACK.
                stall_acks += 1
                if stall_acks > max_retx:
                    raise ProtocolError(f"PIPE_WRITE aborted: {stall_acks} ACKs without auto-complete END_ACK")
                continue

            # 4. Loss handling — holes below the highest received are definite losses.
            highest_recv = max(acked) if acked else window_base - 1
            missing = [i for i in range(window_base, min(highest_recv, next_to_send)) if i not in acked]
            if not missing:
                stall_acks += 1
                if stall_acks > max_retx:
                    raise ProtocolError(f"PIPE_WRITE aborted: {stall_acks} consecutive ACKs without progress")
                continue
            if stored:
                raise ProtocolError("Stored PIPE_WRITE aborted: device reported missing DATA")

            if params.selective:
                # Selective repeat, oldest first. pending_retx counts ACKs seen
                # since a chunk was last (re)sent — wait PIPE_RETX_ACK_SPACING
                # ACKs before repeating so an in-flight repair isn't double-counted.
                for m in missing:  # oldest first
                    seen = pending_retx.get(m)
                    if seen is None:
                        do_retx = True  # newly detected hole
                    else:
                        seen += 1
                        pending_retx[m] = seen
                        do_retx = seen >= PIPE_RETX_ACK_SPACING
                    if do_retx:
                        await _send(m)
                        pending_retx[m] = 0
                        retx_count += 1
                        if retx_count > max_retx:
                            raise ProtocolError(f"PIPE_WRITE aborted: MAX_RETX ({max_retx}) exceeded")
            else:
                # bit0 clear: rewind-style recovery (resend from window_base).
                next_to_send = window_base
                pending_retx.clear()
                retx_count += 1
                if retx_count > max_retx:
                    raise ProtocolError(f"PIPE_WRITE aborted: MAX_RETX ({max_retx}) exceeded (rewind)")

        return False

    async def await_pipe_end_ack(
        self,
        refresh_mode: RefreshMode,
        new_etag: int | None,
        params: PipeParams,
    ) -> None:
        """Send 0x0082 END and wait for the END_ACK (explicit-END transfers).

        Reached by compressed transfers and ALL partial transfers (partial never
        auto-completes — the END alone carries the refresh selector + new_etag).
        Uncompressed full-frame transfers never reach here: firmware always
        auto-completes them (see send_pipe_chunks), and an END sent after that
        reset would be NACKed. Called only after ``send_pipe_chunks`` has seen
        every chunk acked, so the transfer is complete; a trailing tail-flush
        PIPE_ACK may precede the END_ACK in the queue and is skipped. An
        END_NACK or data NACK aborts (the caller's existing retry-from-scratch
        recovers).
        """
        end_cmd = build_pipe_write_end_command(refresh_mode.value, new_etag)
        await self._channel.write_stream_frame(end_cmd, response=True)

        end_timeout = (
            self._timeouts.TIMEOUT_COMPRESSED_END_ACK
            if params.compressed
            else self._timeouts.TIMEOUT_UNCOMPRESSED_END_ACK
        )
        stray_acks = 0
        while True:
            resp = await self._channel.read(end_timeout)
            kind = classify_pipe_frame(resp)
            if kind == PIPE_FRAME_END_ACK:
                return
            if kind == PIPE_FRAME_END_NACK:
                raise ProtocolError("PIPE_WRITE END NACK (byte-total mismatch or incomplete transfer)")
            if kind == PIPE_FRAME_NACK:
                err, _hs, _mask = parse_pipe_data_nack(resp)
                raise ProtocolError(f"PIPE_WRITE data NACK during END: err=0x{err:02x}")
            if kind == PIPE_FRAME_ACK:
                # Tail-flush ACK preceding END_ACK — ignore, keep reading. Bounded:
                # firmware sends at most one flush ACK per END; an unending ACK
                # stream would otherwise renew end_timeout forever.
                stray_acks += 1
                if stray_acks > 32:
                    raise ProtocolError(f"PIPE_WRITE aborted: {stray_acks} ACK frames while awaiting END_ACK")
                continue
            raise ProtocolError(f"Unexpected frame awaiting END_ACK: {resp[:8].hex()}")
