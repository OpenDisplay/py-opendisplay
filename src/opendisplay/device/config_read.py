"""Reading the stored config off the device: READ_CONFIG, its chunks, and nothing else.

Returns the assembled bytes as the device sent them; parsing is the caller's choice, so the
legacy ``interrogate()`` and the new ``Device`` can parse the same bytes strictly or leniently.
"""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable
from typing import Final

from .. import redraw
from ..exceptions import (
    NoStoredConfigError,
    OpenDisplayError,
    OpenDisplayTimeoutError,
    ProtocolError,
    TruncatedConfigError,
)
from ..protocol import CommandCode, build_read_config_command
from ..protocol.responses import describe_command_code, matches_command_echo, strip_command_echo, unpack_command_code
from .channel import FrameLimitError, SecureChannel

_LOGGER = logging.getLogger(__name__)


async def read_matching_echo(
    read: Callable[[float], Awaitable[bytes]],
    expected: CommandCode,
    timeout: float,
    max_stray: int,
    *,
    purpose: str,
    allow_nack: bool = False,
) -> bytes:
    """Read until a frame echoes ``expected``, ignoring frames from other commands.

    The notification queue has no request/response correlation, so a frame
    belonging to a different exchange — a duplicated response, or one the
    firmware held in its TX ring until notifications were enabled — can land
    mid-transfer. Skipping such frames keeps each command on its own stream.

    When ``allow_nack`` is true, a NACK form ``{0xFF, <cmd low byte>, ...}`` for
    ``expected`` is returned rather than skipped (config read uses this).

    Raises:
        OpenDisplayTimeoutError: If no frame arrives within ``timeout``
        ProtocolError: If more than ``max_stray`` foreign frames arrive first
    """
    for _ in range(max_stray + 1):
        response = await read(timeout)
        if matches_command_echo(response, expected):
            return response
        if allow_nack and len(response) >= 2 and response[0] == 0xFF and response[1] == (expected & 0xFF):
            return response
        _LOGGER.warning(
            "Ignoring stray %s frame (%d B) while reading %s",
            (
                describe_command_code(unpack_command_code(response))
                if len(response) >= 2
                else f"malformed {response.hex() or '<empty>'}"
            ),
            len(response),
            purpose,
        )
    raise FrameLimitError(
        f"{purpose} read aborted: more than {max_stray} frames from other "
        f"commands arrived while waiting for a {purpose} response"
    )


async def _read_config_frame(channel: SecureChannel, timeout: float, max_stray: int) -> bytes:
    """Read the next READ_CONFIG frame, ignoring frames from other commands.

    The device's no-config error frame ({0xFF, 0x40, ...}) is passed through
    rather than skipped: it answers this command and the caller reports it.
    """
    return await read_matching_echo(
        channel.read,
        CommandCode.READ_CONFIG,
        timeout,
        max_stray,
        purpose="config",
        allow_nack=True,
    )


class ConfigChunkLostError(ProtocolError):
    """A config-read chunk did not arrive in order; a read sent again usually succeeds."""


#: How many times a config read is tried when chunks go missing or the stream stops.
CONFIG_READ_ATTEMPTS: Final = 3
#: How long the link must stay quiet before a cut-off read counts as finished.
_DRAIN_QUIET_S: Final = 0.5


async def _drain(channel: SecureChannel, max_reads: int) -> None:
    """Discard responses for up to ``max_reads`` channel reads, stopping after a quiet interval.

    Silence is only a heuristic. A chunk delayed beyond the interval or still queued at the
    read limit can reach the next command.
    """
    with redraw.no_wait():  # silence is the answer here, even while a redraw is noted
        for _ in range(max_reads):
            try:
                await channel.read(_DRAIN_QUIET_S)
            except OpenDisplayTimeoutError:
                return
            except FrameLimitError:
                # The session discarded another batch. Its limit still counts as a busy read.
                continue


async def read_config_blob(
    channel: SecureChannel, *, first_timeout: float, chunk_timeout: float, max_stray: int, retry: bool = True
) -> bytes:
    """Send READ_CONFIG and assemble the stored config from its chunks.

    A read that loses a chunk or stops before the announced length is sent again, up to
    :data:`CONFIG_READ_ATTEMPTS` times: a notification lost on the way (an ESPHome proxy's queue,
    a busy Bluetooth stack) is chance, so a second read usually gets through. What is left of the
    cut-off read is drained, including when a frame limit ends the read without a retry. A final
    read timeout already counts as a quiet interval. Frames delayed beyond either timeout can
    still arrive during the next command.

    Returns:
        The config as stored: ``[length:2][version:1][packets...][crc:2]``.

    Raises:
        NoStoredConfigError: The device has no config.
        TruncatedConfigError: The device stopped sending before the announced length, every time.
        ProtocolError: Chunks went missing every time, or too many frames from other commands
            arrived. When every attempt fails, the first attempt's error is raised.
    """
    first_error: ProtocolError | None = None
    attempts = CONFIG_READ_ATTEMPTS if retry else 1
    for attempt in range(1, attempts + 1):
        try:
            return await _read_once(
                channel,
                first_timeout=first_timeout,
                chunk_timeout=chunk_timeout,
                max_stray=max_stray,
                strict_length=not retry,
            )
        except NoStoredConfigError:
            raise
        except (ConfigChunkLostError, TruncatedConfigError, FrameLimitError) as err:
            first_error = first_error or err
            quiet = isinstance(err.__cause__, OpenDisplayTimeoutError)
        except (ProtocolError, OpenDisplayTimeoutError) as err:
            if first_error is None:
                raise
            _LOGGER.debug("Config read attempt %d failed too: %s", attempt, err)
            quiet = isinstance(err, OpenDisplayTimeoutError)
        retrying = attempt < attempts and not isinstance(first_error, FrameLimitError)
        if retrying or not quiet:
            try:
                await _drain(channel, max_stray * 8)
            except OpenDisplayError as err:
                _LOGGER.debug("Could not finish draining the interrupted config read: %s", err)
                break
        if not retrying:
            break
        _LOGGER.warning("Config read lost a chunk (%s); reading it again", first_error)
    assert first_error is not None
    raise first_error


async def _read_once(
    channel: SecureChannel, *, first_timeout: float, chunk_timeout: float, max_stray: int, strict_length: bool
) -> bytes:
    """Send READ_CONFIG and assemble the stored config from its chunks.

    Returns:
        The config as stored: ``[length:2][version:1][packets...][crc:2]``.

    Raises:
        NoStoredConfigError: The device has no config.
        TruncatedConfigError: The device stopped sending before the announced length.
        ProtocolError: Too many frames from other commands arrived.
    """
    # Send read config command
    cmd = build_read_config_command()
    await channel.write(cmd)

    # Read first chunk. A chunk left over from an earlier read that was cut off (numbered 1 or
    # higher) can still arrive first; it is not this read's start.
    for _ in range(max_stray + 1):
        response = await _read_config_frame(channel, first_timeout, max_stray)
        if len(response) < 4 or response[0] == 0xFF or int.from_bytes(response[2:4], "little") == 0:
            break
        _LOGGER.debug("Skipped chunk %d of an earlier config read", int.from_bytes(response[2:4], "little"))
    else:
        raise FrameLimitError(f"Config read aborted: more than {max_stray} chunks of an earlier read arrived")

    # Firmware answers a device-with-no-config with the 4-byte error frame
    # {0xFF, 0x40, 0x00, 0x00}. Without this check the {0x00,0x00} length
    # field is misread as a zero-length config instead of "no config".
    if len(response) == 4 and response[0] == 0xFF and response[1] == CommandCode.READ_CONFIG:
        raise NoStoredConfigError()

    chunk_data = strip_command_echo(response, CommandCode.READ_CONFIG)

    # Parse first chunk header
    total_length = int.from_bytes(chunk_data[2:4], "little")
    tlv_data = bytearray(chunk_data[4:])

    _LOGGER.debug("First chunk: %d bytes, total length: %d", len(chunk_data), total_length)

    # Read remaining chunks. Firmware caps config-read chunks, so a broken or
    # older firmware can stop sending before `total_length` is reached. Guard
    # against both a mid-transfer read timeout and a stalled transfer (empty
    # chunk making no progress) so we raise a typed error instead of hanging
    # or returning a partial config.
    #
    # Every firmware numbers the chunks 0, 1, 2, ... A Bluetooth stack can deliver a notification
    # twice (ESPHome proxies do): an exact repeat of the previous chunk is dropped, and any other
    # number fails the read, rather than splicing the wrong bytes into the config.
    previous, expected, repeats = response, 1, 0
    while len(tlv_data) < total_length:
        try:
            next_response = await _read_config_frame(channel, chunk_timeout, max_stray)
        except OpenDisplayTimeoutError as err:
            raise TruncatedConfigError(
                f"Config read truncated: device stopped sending chunks at {len(tlv_data)}/{total_length} bytes"
            ) from err
        next_chunk_data = strip_command_echo(next_response, CommandCode.READ_CONFIG)
        number = int.from_bytes(next_chunk_data[:2], "little")
        if next_response == previous:
            repeats += 1
            if repeats > max_stray:
                raise FrameLimitError(f"Config read aborted: more than {max_stray} chunks delivered twice")
            _LOGGER.warning(
                "Config chunk %d delivered twice; dropped the copy (the Bluetooth stack or a proxy "
                "repeats notifications)",
                expected - 1,
            )
            continue
        if number != expected:
            raise ConfigChunkLostError(f"Config read out of order: expected chunk {expected}, got chunk {number}")
        previous, expected = next_response, expected + 1

        # Skip chunk number field (2 bytes) and append data
        chunk_payload = next_chunk_data[2:]
        if not chunk_payload:
            raise TruncatedConfigError(
                f"Config read stalled: device sent an empty chunk at {len(tlv_data)}/{total_length} bytes"
            )
        tlv_data.extend(chunk_payload)

        _LOGGER.debug(
            "Received chunk, total: %d/%d bytes",
            len(tlv_data),
            total_length,
        )

    if strict_length and len(tlv_data) != total_length:
        raise ProtocolError(f"Config length {len(tlv_data)} differs from announced length {total_length}")
    _LOGGER.info("Received complete TLV data: %d bytes", len(tlv_data))
    return bytes(tlv_data)
