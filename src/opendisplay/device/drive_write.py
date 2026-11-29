"""An upload in a named drive mode: CMD_DRIVE_WRITE_START (0x0085), data over 0x71, END 0x72.

One transfer carries every pass of a multi-pass mode back to back (one zlib stream when
compressed); the device advances to the next pass at each frame boundary, and each boundary is
a panel refresh that can land on any data chunk. ``PIPELINED`` is never set. Timeouts follow the
design note (``2026-11-16-v3-3b-drive-modes-design.md``, the website's rule).
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from typing import Final, NamedTuple

from ..exceptions import DriveModeSubstitutedError, DriveModeTemperatureError, InvalidResponseError
from ..models.config import DisplayConfig
from ..models.enums import RefreshMode
from ..models.panel_drive import DisplayMode
from ..protocol import CommandCode, validate_ack_response
from ..protocol.commands import (
    build_direct_write_end_command,
    build_direct_write_end_with_etag,
    build_drive_write_start,
)
from ..protocol.responses import parse_drive_write_start
from .channel import SecureChannel
from .upload import Uploader

_LOGGER = logging.getLogger(__name__)

_START_HEAD: Final = 11  # [00][85][mode][refresh][flags][rsv:2][uncompressed_size:4]
_ETAG_LEN: Final = 4  # [old_etag:4 BE] after the header, with a claim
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


def drive_frame_key(display: DisplayConfig) -> str:
    """The encoding of a single-pass drive-mode frame on ``display`` (``PartialState.frame_key``).

    Every single-pass mode packs its frame as the display's scheme, so two such frames compare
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
    return f"drive:{display.color_scheme}:{display.pixel_width}x{display.pixel_height}:" + ".".join(map(str, fields))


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
) -> DriveWriteResult:
    """Upload ``frames`` (every pass, concatenated) in ``mode``; no CPU-heavy work here.

    Args:
        stream: The frames as one zlib stream, to send compressed; ``None`` sends them as they are.
        old_etag: The etag of the frame the panel is claimed to show (START flag ETAG); only for
            firmware that checks it (protocol minor 5).
        new_etag: The etag END names for the frame drawn now; ``None`` names none.

    Raises:
        DriveEtagMismatchError: The panel does not show the frame ``old_etag`` names; nothing
            was drawn.
        DriveModeSubstitutedError: The device runs another mode; nothing was sent after START.
        DriveModeTemperatureError, DriveSequenceUnsupportedError, PanelBusyError,
        NeedsMigrationError: The device refused the START.
        InvalidResponseError: Another refusal, or the device expects another pass count.
        ProtocolError: The stored config is in a form this firmware cannot draw; nothing was sent.
    """
    uploader.refuse_config_in_other_form()
    compressed = stream is not None
    if stream is not None:
        room = channel.start_payload_limit() - _START_HEAD - (_ETAG_LEN if old_etag is not None else 0)
        start = build_drive_write_start(
            mode.mode_index,
            refresh.value,
            old_etag=old_etag,
            uncompressed_size=len(frames),
            first_chunk=stream[:room],
        )
        remaining = stream[room:]
    else:
        start = build_drive_write_start(mode.mode_index, refresh.value, old_etag=old_etag)
        remaining = frames

    await channel.write(start)
    answer = await channel.read(
        start_timeout(mode.passes, inline_data=compressed, first_chunk=Uploader.TIMEOUT_FIRST_CHUNK)
    )
    try:
        actual, passes, temp_c = parse_drive_write_start(answer)
    except DriveModeTemperatureError as err:
        raise DriveModeTemperatureError(mode.name, mode.temp_min_c, mode.temp_max_c) from err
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
