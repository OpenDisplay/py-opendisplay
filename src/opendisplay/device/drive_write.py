"""An upload in a named drive mode: CMD_DRIVE_WRITE_START (0x0085), data over 0x71, END 0x72.

One transfer carries every pass of a multi-pass mode back to back (one zlib stream when
compressed); the device advances to the next pass at each frame boundary, and each boundary is
a panel refresh that can land on any data chunk. ``PIPELINED`` is never set. Timeouts follow the
design note (``2026-11-16-v3-3b-drive-modes-design.md``, the website's rule).
"""

from __future__ import annotations

import dataclasses
import logging
from collections.abc import Callable, Iterable
from typing import Final, NamedTuple

from ..encoding.layout import SCHEME_BITS, SCHEME_PLANES
from ..encoding.rect import Rect, changed_rect, crop_rect, paste_rect
from ..exceptions import (
    DriveModeSubstitutedError,
    DriveModeTemperatureError,
    DriveModeUnavailableError,
    InvalidResponseError,
)
from ..models.config import DisplayConfig
from ..models.enums import RefreshMode
from ..models.panel_drive import (
    COLOR_SCHEME_INHERIT,
    NATIVE_LOAD_STATE,
    TEMP_POLICY_SUBSTITUTE,
    DisplayMode,
    DriveModeFlags,
)
from ..protocol import CommandCode, validate_ack_response
from ..protocol.commands import (
    build_direct_write_end_command,
    build_direct_write_end_with_etag,
    build_drive_write_start,
)
from ..protocol.responses import is_drive_size_refusal, parse_drive_write_start
from .channel import SecureChannel
from .upload import Uploader

_LOGGER = logging.getLogger(__name__)

_START_HEAD: Final = 11  # [00][85][mode][refresh][flags][rsv:2][uncompressed_size:4]
_ETAG_LEN: Final = 4  # [old_etag:4 BE] after the header, with a claim
_RECT_LEN: Final = 8  # [x,y,w,h:2 LE] after the claim, with a rectangle
_PASS_REFRESH_S: Final = 45.0  # budget for one pass boundary (a panel refresh, observed up to 35 s)
_MIN_ACK_S: Final = 90.0


def start_timeout(passes: int, *, inline_data: bool, first_chunk: float) -> float:
    """How long to wait for the START answer.

    A START that carries data can see every pass boundary but the last before it is answered.
    Measured on 2026-11-16: 0.9 s without inline data (OD58D951, BG22, colour16) and 1.1 s with
    it (E1002, ESP32, single pass, so no pass boundary before the answer).
    """
    if not inline_data:
        return first_chunk
    return 10.0 + max(_MIN_ACK_S, (passes - 1) * _PASS_REFRESH_S)


def end_timeout(passes: int) -> float:
    """How long to wait for the END acknowledgement: one refresh per pass."""
    return max(_MIN_ACK_S, passes * _PASS_REFRESH_S)


def mode_scheme(mode: DisplayMode, display: DisplayConfig) -> int:
    """The scheme ``mode``'s frames are packed at: its own, or the display's when it inherits (0xFF)."""
    return display.color_scheme if mode.color_scheme == COLOR_SCHEME_INHERIT else mode.color_scheme


def drive_frame_key(display: DisplayConfig, scheme: int) -> str:
    """The encoding of a single-pass drive-mode frame on ``display`` (``PartialState.frame_key``).

    A single-pass mode packs its frame at ``scheme`` (``mode_scheme``), so two such frames compare
    code for code exactly when scheme, size and frame layout are the same.
    """
    layout = display.frame_layout
    fields = (
        layout.frame_split,
        layout.frame_scan,
        layout.part_width,
        layout.part_stride,
        layout.plane_invert,
        layout.pixel_pack,
        layout.row_order,
    )
    return f"drive:{scheme}:{display.pixel_width}x{display.pixel_height}:" + ".".join(map(str, fields))


class RectWrite(NamedTuple):
    """A drive write of one rectangle: where, and the bytes it streams."""

    rect: Rect
    data: bytes


def plan_rect(mode: DisplayMode, display: DisplayConfig, frames: bytes, prior: bytes) -> RectWrite | None:
    """The rectangle write that turns ``prior`` into ``frames`` in ``mode``; ``None`` = send it whole.

    Only for a single-pass mode whose tail declares AREA or FAST, on a linear frame layout (the
    firmware draws a rectangle of no other). A FAST mode with a sequence streams the rectangle's
    old plane, then its new one; a built-in controller's FAST mode keeps its own record. ``None``
    as well when nothing changed or the change spans the whole panel.
    """
    ext = mode.ext
    if ext is None or not ext.takes_rect or mode.passes != 1 or len(frames) != len(prior):
        return None
    if not dataclasses.replace(display.frame_layout, plane_invert=0).is_default:
        return None
    scheme = mode_scheme(mode, display)
    bits = SCHEME_BITS.get(scheme)
    planes = SCHEME_PLANES.get(scheme, 1)
    old_plane = DriveModeFlags.FAST in ext.flags and bool(mode.sequence)
    if bits is None or (old_plane and planes != 1):
        return None
    width, height = display.pixel_width, display.pixel_height
    try:
        rect = changed_rect(frames, prior, width=width, height=height, bits=bits, planes=planes, align=ext.rect_align)
    except ValueError as err:
        _LOGGER.debug("No rectangle for '%s': %s", mode.name, err)
        return None
    if rect is None or rect == Rect(0, 0, width, height):
        return None
    data = crop_rect(frames, rect, width=width, height=height, bits=bits, planes=planes)
    if old_plane:
        data = crop_rect(prior, rect, width=width, height=height, bits=bits, planes=planes) + data
    return RectWrite(rect, data)


def region_rect(region: tuple[int, int, int, int], display: DisplayConfig) -> Rect:
    """``region`` as a ``Rect`` of ``display``'s frame pixels.

    Raises:
        ValueError: The region is empty or not inside the panel.
    """
    rect = Rect(*region)
    x, y, w, h = rect
    width, height = display.pixel_width, display.pixel_height
    if not (0 <= x < x + w <= width and 0 <= y < y + h <= height):
        raise ValueError(f"region {region} is not inside the {width}x{height} panel")
    return rect


def paste_region(mode: DisplayMode, display: DisplayConfig, frames: bytes, prior: bytes, region: Rect) -> bytes:
    """The frame the panel shows once only ``region`` of ``frames`` is drawn over ``prior``.

    Raises:
        ValueError: The frame layout is not linear, or ``mode``'s scheme has no pixel geometry.
    """
    scheme = mode_scheme(mode, display)
    bits = SCHEME_BITS.get(scheme)
    if bits is None or not dataclasses.replace(display.frame_layout, plane_invert=0).is_default:
        raise ValueError(f"a region needs a linear frame layout and a scheme of known geometry for '{mode.name}'")
    return paste_rect(
        prior,
        frames,
        region,
        width=display.pixel_width,
        height=display.pixel_height,
        bits=bits,
        planes=SCHEME_PLANES.get(scheme, 1),
    )


def load_state_mode(modes: Iterable[DisplayMode], mode: DisplayMode, display_scheme: int) -> DisplayMode | None:
    """The mode that hands a built-in controller its record of the glass, for ``mode``'s frames.

    Only a built-in controller's FAST mode (no sequence) asks for that record; ``None`` otherwise
    or when the config declares no load-state mode of the same scheme.
    """
    if mode.sequence or mode.ext is None or DriveModeFlags.FAST not in mode.ext.flags:
        return None

    def scheme(m: DisplayMode) -> int:
        return display_scheme if m.color_scheme == COLOR_SCHEME_INHERIT else m.color_scheme

    return next(
        (
            m
            for m in modes
            if m.instance_number == mode.instance_number
            and m.passes == 1
            and not m.sequence
            and m.lut_slots[:1] == (NATIVE_LOAD_STATE,)
            and scheme(m) == scheme(mode)
        ),
        None,
    )


class DriveWriteResult(NamedTuple):
    """What a drive write left on the device."""

    temp_c: int | None  # the panel temperature the device reported; None = unknown
    etag_committed: bool  # END named ``new_etag``, so the device now shows it under that etag


async def drive_write(  # pylint: disable=too-many-arguments
    uploader: Uploader,
    channel: SecureChannel,
    mode: DisplayMode,
    frames: bytes,
    *,
    stream: bytes | None = None,
    refresh: RefreshMode = RefreshMode.FULL,
    progress_callback: Callable[[int, int], None] | None = None,
    old_etag: int | None = None,
    new_etag: int | None = None,
    rect: tuple[int, int, int, int] | None = None,
) -> DriveWriteResult:
    """Upload ``frames`` (every pass, concatenated) in ``mode``; no CPU-heavy work here.

    Args:
        stream: The frames as one zlib stream, to send compressed; ``None`` sends them as they are.
        old_etag: The etag of the frame the panel is claimed to show (START flag ETAG); only for
            firmware that checks it (protocol minor 5).
        new_etag: The etag END names for the frame drawn now; ``None`` names none.
        rect: ``(x, y, w, h)``: ``frames`` is this rectangle only, drawn over the frame
            ``old_etag`` names (START flag RECT); the mode's tail must declare AREA or FAST.

    Raises:
        DriveEtagMismatchError: The panel does not show the frame ``old_etag`` names; nothing
            was drawn.
        DriveModeSubstitutedError: The device runs another mode; nothing was sent after START.
            Also when a compressed START is refused for its size outside the mode's substitute
            window: a second START without the size asks which mode the device runs.
        DriveModeUnavailableError: The requested mode index is absent from the device's active
            drive set. The stored config may have changed since it was read.
        DriveModeTemperatureError, DriveSequenceUnsupportedError, PanelBusyError,
        NeedsMigrationError: The device refused the START.
        InvalidResponseError: Another refusal, or the device expects another pass count.
        ProtocolError: The stored config is in a form this firmware cannot draw; nothing was sent.
        FrameLayoutError: The layout reorders pixels and the display does not apply it.
    """
    uploader.refuse_config_in_other_form()
    uploader.refuse_layout_not_honoured()
    compressed = stream is not None
    if stream is not None:
        room = (
            channel.start_payload_limit()
            - _START_HEAD
            - (_ETAG_LEN if old_etag is not None else 0)
            - (_RECT_LEN if rect is not None else 0)
        )
        start = build_drive_write_start(
            mode.mode_index,
            refresh.value,
            old_etag=old_etag,
            rect=rect,
            uncompressed_size=len(frames),
            first_chunk=stream[:room],
        )
        remaining = stream[room:]
    else:
        start = build_drive_write_start(mode.mode_index, refresh.value, old_etag=old_etag, rect=rect)
        remaining = frames

    await channel.write(start)
    answer = await channel.read(
        start_timeout(mode.passes, inline_data=compressed, first_chunk=Uploader.TIMEOUT_FIRST_CHUNK)
    )
    if compressed and mode.temp_policy == TEMP_POLICY_SUBSTITUTE and is_drive_size_refusal(answer):
        # A compressed START declares passes x frame of the mode asked for. Outside the mode's
        # window the device runs mode 0 instead and refuses that size (0x04) before it can say
        # so (Firmware_Unified od_cmd_drive.c). A START without the size is answered with the
        # mode it runs; the frames then go uncompressed if the window has opened meanwhile.
        _LOGGER.info("'%s' was refused for its size; asking again without compression", mode.name)
        compressed = False
        start = build_drive_write_start(mode.mode_index, refresh.value, old_etag=old_etag, rect=rect)
        remaining = frames
        await channel.write(start)
        answer = await channel.read(
            start_timeout(mode.passes, inline_data=False, first_chunk=Uploader.TIMEOUT_FIRST_CHUNK)
        )
    try:
        actual, passes, temp_c = parse_drive_write_start(answer)
    except DriveModeTemperatureError as err:
        raise DriveModeTemperatureError(mode.name, mode.temp_min_c, mode.temp_max_c) from err
    except DriveModeUnavailableError as err:
        raise DriveModeUnavailableError(mode.name) from err
    if actual != mode.mode_index:
        raise DriveModeSubstitutedError(mode.name, actual, temp_c)
    if passes != mode.passes:
        raise InvalidResponseError(
            f"The device expects {passes} passes for '{mode.name}', the config declares {mode.passes}; nothing sent"
        )
    _LOGGER.info("Drive write '%s': %d passes, panel at %s °C", mode.name, passes, temp_c)

    auto_completed = await uploader.send_data_chunks(remaining, progress_callback) if remaining else False
    if not auto_completed:
        end = (
            build_direct_write_end_command(refresh.value)
            if new_etag is None
            else build_direct_write_end_with_etag(refresh.value, new_etag)
        )
        await channel.write(end)
        validate_ack_response(await channel.read(end_timeout(passes)), CommandCode.DIRECT_WRITE_END)
    await uploader.await_refresh_complete()
    return DriveWriteResult(temp_c, etag_committed=new_etag is not None and not auto_completed)
