"""Tests for the upload wire protocol: timeouts, fallbacks, encrypted sessions.

These tests inject a fake BLE connection and exercise _execute_upload / _read
directly so that the correct firmware ACK bytes and timeouts are verified
without requiring real hardware.

ACK constants derived from display_service.cpp (sendResponse echoes plain
2-byte command code for all direct-write responses):
  0x0070 START ACK   0x0071 DATA ACK
  0x0072 END ACK     0x0073 REFRESH_COMPLETE
  0xFF,0xFF          error (no compressed buffer / overflow)
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from epaper_dithering import DitherOptions, Palette

from opendisplay import OpenDisplayDevice
from opendisplay.device.channel import LegacySession
from opendisplay.exceptions import (
    AuthenticationRequiredError,
    ClaimFirstError,
    ClaimModeError,
    FrameTooLongError,
    ImageEncodingError,
    IntegrityCheckError,
    QuarantinedError,
)
from opendisplay.models.capabilities import DeviceCapabilities
from opendisplay.models.config import (
    DisplayConfig,
    GlobalConfig,
    ManufacturerData,
    PowerOption,
    SystemConfig,
)
from opendisplay.models.enums import ColorScheme, FitMode, RefreshMode
from opendisplay.protocol.commands import ENCRYPTED_CHUNK_SIZE

# Firmware ACK bytes (2-byte plaintext command echoes, sent unencrypted)
ACK_START = b"\x00\x70"
ACK_DATA = b"\x00\x71"
ACK_END = b"\x00\x72"
ACK_REFRESH = b"\x00\x73"
ERR_FRAME = b"\xff\xff"


class _FakeConnection:
    """Replays scripted responses; records written commands and read timeouts."""

    max_frame: int = 244  # Transport structural conformance (BLE GATT ceiling)

    def __init__(self, responses: list[bytes]) -> None:
        self.written: list[bytes] = []
        self.write_responses: list[bool] = []
        self._responses = list(responses)
        self.timeouts: list[float] = []

    async def write_command(self, data: bytes, response: bool = True) -> None:
        self.written.append(data)
        self.write_responses.append(response)

    async def read_response(self, timeout: float) -> bytes:
        self.timeouts.append(timeout)
        if not self._responses:
            raise RuntimeError("_FakeConnection: no responses left")
        return self._responses.pop(0)


def _make_config(
    transmission_modes: int = 0x02, width: int = 4, height: int = 4, color_scheme: int = ColorScheme.MONO.value
) -> GlobalConfig:
    return GlobalConfig(
        system=SystemConfig(ic_type=0, communication_modes=0, device_flags=0, pwr_pin=0xFF, reserved=b"\x00" * 17),
        manufacturer=ManufacturerData(manufacturer_id=0, board_type=0, board_revision=0, reserved=b"\x00" * 18),
        power=PowerOption(
            power_mode=0,
            battery_capacity_mah=b"\x00\x00\x00",
            sleep_timeout_ms=0,
            tx_power=0,
            sleep_flags=0,
            battery_sense_pin=0xFF,
            battery_sense_enable_pin=0xFF,
            battery_sense_flags=0,
            capacity_estimator=0,
            voltage_scaling_factor=0,
            deep_sleep_current_ua=0,
            deep_sleep_time_seconds=0,
            charge_enable_pin=0xFF,
            charge_state_pin=0xFF,
            charger_flags=0,
            min_wake_time_seconds=0,
            screen_timeout_seconds=0,
            reserved=b"\x00" * 12,
        ),
        displays=[
            DisplayConfig(
                instance_number=0,
                display_technology=0,
                panel_ic_type=0,
                pixel_width=width,
                pixel_height=height,
                active_width_mm=10,
                active_height_mm=10,
                tag_type=0,
                rotation=0,
                reset_pin=0xFF,
                busy_pin=0xFF,
                dc_pin=0xFF,
                cs_pin=0xFF,
                data_pin=0,
                partial_update_support=0,
                color_scheme=color_scheme,
                transmission_modes=transmission_modes,
                clk_pin=0,
                reserved_pins=b"\x00" * 7,
                full_update_mC=0,
                reserved=b"\x00" * 4,
            )
        ],
    )


def _make_device(transmission_modes: int = 0x02, width: int = 4, height: int = 4) -> OpenDisplayDevice:
    config = _make_config(transmission_modes=transmission_modes, width=width, height=height)
    caps = DeviceCapabilities(width=width, height=height, color_scheme=ColorScheme.MONO)
    # These tests exercise the LEGACY 0x70/0x71/0x72 wire protocol; max_queue_size=1
    # disables the PIPE_WRITE probe so the scripted legacy responses line up.
    device = OpenDisplayDevice(mac_address="AA:BB:CC:DD:EE:FF", config=config, capabilities=caps, max_queue_size=1)
    device._attach(SimpleNamespace(max_frame=244))  # inert link: these tests stop before any I/O
    return device


# ─── _read(): encrypted session behaviour ────────────────────────────────────


@pytest.mark.asyncio
async def test_read_short_frame_passthrough_during_session() -> None:
    """Direct-write ACKs (2 bytes) are sent unencrypted even in authenticated sessions."""
    device = OpenDisplayDevice(mac_address="AA:BB:CC:DD:EE:FF")
    device._attach(_FakeConnection([ACK_START]))
    device._channel.session = LegacySession(session_key=b"\x00" * 16, session_id=b"\x00" * 8)
    result = await device._channel.read(timeout=5.0)
    assert result == ACK_START


@pytest.mark.asyncio
async def test_read_error_frame_passthrough_during_session() -> None:
    """0xFF,0xFF error frame is 2 bytes and must not trigger a decryption attempt."""
    device = OpenDisplayDevice(mac_address="AA:BB:CC:DD:EE:FF")
    device._attach(_FakeConnection([ERR_FRAME]))
    device._channel.session = LegacySession(session_key=b"\x00" * 16, session_id=b"\x00" * 8)
    result = await device._channel.read(timeout=5.0)
    assert result == ERR_FRAME


@pytest.mark.asyncio
async def test_read_3byte_0xfe_raises_authentication_required() -> None:
    """3-byte response ending in 0xFE signals authentication required."""
    device = OpenDisplayDevice(mac_address="AA:BB:CC:DD:EE:FF")
    device._attach(_FakeConnection([b"\x00\x43\xfe"]))
    with pytest.raises(AuthenticationRequiredError):
        await device._channel.read(timeout=5.0)


@pytest.mark.asyncio
async def test_read_3byte_0xff_raises_integrity_check() -> None:
    """3-byte {0x00, cmd, 0xFF} decrypt/integrity-failure frame must not pass as an ACK."""
    device = OpenDisplayDevice(mac_address="AA:BB:CC:DD:EE:FF")
    # {0x00, 0x71, 0xFF}: echoes the DATA command but signals integrity failure.
    device._attach(_FakeConnection([b"\x00\x71\xff"]))
    device._channel.session = LegacySession(session_key=b"\x00" * 16, session_id=b"\x00" * 8)
    with pytest.raises(IntegrityCheckError):
        await device._channel.read(timeout=5.0)


@pytest.mark.asyncio
async def test_read_long_frame_decrypted_during_session(monkeypatch: pytest.MonkeyPatch) -> None:
    """Frames ≥31 bytes are decrypted; result is reconstructed as cmd + payload."""
    device = OpenDisplayDevice(mac_address="AA:BB:CC:DD:EE:FF")
    long_frame = b"\x00" * 31  # len >= _ENCRYPTED_RESPONSE_MIN_LEN
    device._attach(_FakeConnection([long_frame]))
    device._channel.session = LegacySession(session_key=b"\xab" * 16, session_id=b"\x00" * 8)
    monkeypatch.setattr("opendisplay.device.channel.decrypt_response", lambda key, raw: (0x0070, b""))
    result = await device._channel.read(timeout=5.0)
    assert result == ACK_START


# ─── Uncompressed upload path ─────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_uncompressed_data_chunks_use_90s_timeout() -> None:
    """DATA and END ACKs must use the 90s uncompressed timeouts, not the 5s general ACK."""
    image_data = b"\x00" * 10
    device = _make_device()
    fake = _FakeConnection([ACK_START, ACK_DATA, ACK_END, ACK_REFRESH])
    device._attach(fake)
    await device._uploader.execute_upload(image_data, RefreshMode.FULL, use_compression=False)
    assert fake.timeouts[0] == device.TIMEOUT_FIRST_CHUNK
    assert fake.timeouts[1] == device.TIMEOUT_DIRECT_WRITE_DATA_ACK
    assert fake.timeouts[2] == device.TIMEOUT_UNCOMPRESSED_END_ACK
    assert fake.timeouts[3] == device.TIMEOUT_REFRESH


@pytest.mark.asyncio
async def test_uncompressed_auto_completed_skips_end_write() -> None:
    """When device sends 0x72 instead of 0x71, no explicit END should be written."""
    image_data = b"\x00" * 10
    device = _make_device()
    # Device replies with ACK_END to the DATA chunk (buffer full → auto-refresh)
    fake = _FakeConnection([ACK_START, ACK_END, ACK_REFRESH])
    device._attach(fake)
    await device._uploader.execute_upload(image_data, RefreshMode.FULL, use_compression=False)
    # Only START write + 1 DATA write; no END write
    assert len(fake.written) == 2
    assert fake.written[0][:2] == b"\x00\x70"  # START
    assert fake.written[1][:2] == b"\x00\x71"  # DATA


@pytest.mark.asyncio
async def test_uncompressed_full_sequence() -> None:
    """Full uncompressed upload: START → DATA → END → REFRESH."""
    image_data = b"\x00" * 10
    device = _make_device()
    fake = _FakeConnection([ACK_START, ACK_DATA, ACK_END, ACK_REFRESH])
    device._attach(fake)
    await device._uploader.execute_upload(image_data, RefreshMode.FULL, use_compression=False)
    assert len(fake.written) == 3
    assert fake.written[0][:2] == b"\x00\x70"  # START
    assert fake.written[1][:2] == b"\x00\x71"  # DATA
    assert fake.written[2][:2] == b"\x00\x72"  # END
    # 0x71 DATA is sent Write-Without-Response; START/END use write-with-response.
    assert fake.write_responses == [True, False, True]


# ─── Compressed upload path ───────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_compressed_end_ack_uses_90s_timeout() -> None:
    """Compressed END triggers blocking SPI write (~60s on Spectra/ACeP); ACK must wait 90s."""
    image_data = b"\x00" * 100
    compressed = b"\xff" * 5  # Tiny — fits entirely in START payload
    device = _make_device()
    fake = _FakeConnection([ACK_START, ACK_END, ACK_REFRESH])
    device._attach(fake)
    await device._uploader.execute_upload(
        image_data,
        RefreshMode.FULL,
        use_compression=True,
        compressed_data=compressed,
        uncompressed_size=len(image_data),
    )
    # Timeouts: [TIMEOUT_FIRST_CHUNK, TIMEOUT_COMPRESSED_END_ACK, TIMEOUT_REFRESH]
    assert fake.timeouts[1] == device.TIMEOUT_COMPRESSED_END_ACK
    assert fake.timeouts[1] == 90.0


@pytest.mark.asyncio
async def test_compressed_data_chunk_acks_use_same_timeout_as_uncompressed() -> None:
    """Compressed DATA chunk ACKs get the full 90s DATA budget, same as uncompressed.

    Regression: they used to fall through to TIMEOUT_ACK (5s) on the theory that a
    compressed chunk is only buffered. It is not — firmware inflates it and streams
    the result to the panel inside the ACK, so one 4KB frame can mean ~90KB of
    blocking SPI. The 5s budget aborted healthy transfers mid-stream.
    """
    image_data = b"\x00" * 500
    # 300B > 194B (MAX_START_PAYLOAD - 6) → START gets 194B, remaining 106B sent as DATA chunk
    compressed = b"\xff" * 300
    device = _make_device()
    fake = _FakeConnection([ACK_START, ACK_DATA, ACK_END, ACK_REFRESH])
    device._attach(fake)
    await device._uploader.execute_upload(
        image_data,
        RefreshMode.FULL,
        use_compression=True,
        compressed_data=compressed,
        uncompressed_size=len(image_data),
    )
    # Timeouts: [FIRST_CHUNK, DIRECT_WRITE_DATA_ACK, COMPRESSED_END_ACK, REFRESH]
    assert fake.timeouts[1] == device.TIMEOUT_DIRECT_WRITE_DATA_ACK
    assert fake.timeouts[2] == device.TIMEOUT_COMPRESSED_END_ACK


@pytest.mark.asyncio
async def test_compressed_start_payload_capped_at_encrypted_chunk_size_during_session(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """With active session, START payload must not exceed ENCRYPTED_CHUNK_SIZE (154B)."""
    # 190B: fits in 200B limit (no overflow), but overflows 154B limit (42B remaining)
    image_data = b"\x00" * 500
    compressed = b"\xff" * 190
    device = _make_device()
    monkeypatch.setattr(
        "opendisplay.device.channel.encrypt_command",
        lambda key, session_id, counter, cmd, payload: cmd + payload,
    )
    fake = _FakeConnection([ACK_START, ACK_DATA, ACK_END, ACK_REFRESH])
    device._attach(fake)
    device._channel.session = LegacySession(session_key=b"\x00" * 16, session_id=b"\x00" * 8)
    await device._uploader.execute_upload(
        image_data,
        RefreshMode.FULL,
        use_compression=True,
        compressed_data=compressed,
        uncompressed_size=len(image_data),
    )
    # Without session: 190B fits in START (194 slots) → only 2 writes (START + END)
    # With session: only 148 slots in START → 42B overflow → 3 writes (START + DATA + END)
    assert len(fake.written) == 3
    start_cmd = fake.written[0]
    # cmd(2) + size(4) + 148B data = 154B exactly
    assert len(start_cmd) == ENCRYPTED_CHUNK_SIZE


@pytest.mark.asyncio
async def test_compressed_full_sequence_small_payload() -> None:
    """Full compressed upload where all data fits in START: START → END → REFRESH."""
    image_data = b"\x00" * 100
    compressed = b"\xff" * 5
    device = _make_device()
    fake = _FakeConnection([ACK_START, ACK_END, ACK_REFRESH])
    device._attach(fake)
    await device._uploader.execute_upload(
        image_data,
        RefreshMode.FULL,
        use_compression=True,
        compressed_data=compressed,
        uncompressed_size=len(image_data),
    )
    assert len(fake.written) == 2
    assert fake.written[0][:2] == b"\x00\x70"  # START (with size + compressed data)
    assert fake.written[1][:2] == b"\x00\x72"  # END


# ─── Compression fallback ─────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_compressed_start_rejected_retries_uncompressed() -> None:
    """When device rejects compressed START (0xFF,0xFF), fall back to bare 0x0070 START."""
    image_data = b"\x00" * 10
    compressed = b"\xff" * 5
    device = _make_device()
    # Device rejects compressed START, then accepts bare START
    fake = _FakeConnection([ERR_FRAME, ACK_START, ACK_DATA, ACK_END, ACK_REFRESH])
    device._attach(fake)
    await device._uploader.execute_upload(
        image_data,
        RefreshMode.FULL,
        use_compression=True,
        compressed_data=compressed,
        uncompressed_size=len(image_data),
    )
    # First written cmd: compressed START (has size + data embedded)
    assert len(fake.written[0]) > 2
    assert fake.written[0][:2] == b"\x00\x70"
    # Second written cmd: bare uncompressed START (just 2 bytes)
    assert fake.written[1] == b"\x00\x70"


@pytest.mark.asyncio
async def test_compressed_start_rejected_spec_frame_retries_uncompressed() -> None:
    """Spec-conformant {0xFF, 0x70} failure frame also triggers uncompressed fallback."""
    image_data = b"\x00" * 10
    compressed = b"\xff" * 5
    device = _make_device()
    spec_err_frame = b"\xff\x70"  # {0xFF, <DIRECT_WRITE_START low byte>}
    fake = _FakeConnection([spec_err_frame, ACK_START, ACK_DATA, ACK_END, ACK_REFRESH])
    device._attach(fake)
    await device._uploader.execute_upload(
        image_data,
        RefreshMode.FULL,
        use_compression=True,
        compressed_data=compressed,
        uncompressed_size=len(image_data),
    )
    # First cmd: compressed START (size + data embedded); second: bare uncompressed START.
    assert len(fake.written[0]) > 2
    assert fake.written[0][:2] == b"\x00\x70"
    assert fake.written[1] == b"\x00\x70"


@pytest.mark.asyncio
async def test_after_fallback_data_chunks_use_uncompressed_timeout() -> None:
    """After fallback to uncompressed, DATA chunk ACKs must use 90s timeout."""
    image_data = b"\x00" * 10
    compressed = b"\xff" * 5
    device = _make_device()
    fake = _FakeConnection([ERR_FRAME, ACK_START, ACK_DATA, ACK_END, ACK_REFRESH])
    device._attach(fake)
    await device._uploader.execute_upload(
        image_data,
        RefreshMode.FULL,
        use_compression=True,
        compressed_data=compressed,
        uncompressed_size=len(image_data),
    )
    # timeouts: [FIRST_CHUNK(err), FIRST_CHUNK(retry), DIRECT_WRITE_DATA_ACK, ACK, REFRESH]
    assert device.TIMEOUT_DIRECT_WRITE_DATA_ACK in fake.timeouts


# ─── _dispatch_upload: ZIPXL zlib window and size semantics ──────────────────


@pytest.mark.asyncio
async def test_dispatch_streaming_accepts_large_compressed_data(monkeypatch: pytest.MonkeyPatch) -> None:
    """Streaming-decompression devices (bit 0x01) do not apply the legacy 50KB compressed-size limit."""
    import random

    from opendisplay.encoding import FIRMWARE_ZLIB_WINDOW_BITS, compress_image_data, zlib_window_bits
    from opendisplay.protocol.commands import MAX_COMPRESSED_SIZE

    # transmission_modes=0x03 → ZIPXL (bit 0) + ZIP (bit 1)
    device = _make_device(transmission_modes=0x03)
    captured: dict = {}

    async def fake_execute(image_data, refresh_mode, use_compression=False, **kwargs):
        captured["use_compression"] = use_compression
        captured["compressed_data"] = kwargs["compressed_data"]

    monkeypatch.setattr(device._uploader, "execute_upload", fake_execute)
    image_data = random.Random(0).randbytes(MAX_COMPRESSED_SIZE + 10 * 1024)
    compressed_data = compress_image_data(image_data, window_bits=FIRMWARE_ZLIB_WINDOW_BITS)
    assert len(compressed_data) > MAX_COMPRESSED_SIZE
    await device._uploader.dispatch_upload(image_data, RefreshMode.FULL, True, compressed_data, None)
    assert captured["use_compression"] is True
    assert zlib_window_bits(captured["compressed_data"]) == FIRMWARE_ZLIB_WINDOW_BITS


@pytest.mark.asyncio
async def test_dispatch_streaming_recompresses_prepared_data_with_512_byte_window(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Prepared data for streaming devices is repaired to the firmware's 512-byte zlib window."""
    from opendisplay.encoding import (
        DEFAULT_ZLIB_WINDOW_BITS,
        FIRMWARE_ZLIB_WINDOW_BITS,
        compress_image_data,
        zlib_window_bits,
    )

    device = _make_device(transmission_modes=0x03)
    captured: dict = {}

    async def fake_execute(image_data, refresh_mode, use_compression=False, **kwargs):
        captured["compressed_data"] = kwargs["compressed_data"]

    monkeypatch.setattr(device._uploader, "execute_upload", fake_execute)
    image_data = b"abc123" * 100
    compressed_data = compress_image_data(image_data, window_bits=DEFAULT_ZLIB_WINDOW_BITS)
    assert zlib_window_bits(compressed_data) == DEFAULT_ZLIB_WINDOW_BITS

    await device._uploader.dispatch_upload(image_data, RefreshMode.FULL, True, compressed_data, None)

    assert zlib_window_bits(captured["compressed_data"]) == FIRMWARE_ZLIB_WINDOW_BITS


@pytest.mark.asyncio
async def test_dispatch_zip_only_lazy_compression_uses_9bit_window(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Deferred compression (compressed_data=None) on a plain-ZIP device uses the 9-bit window."""
    from opendisplay.encoding import FIRMWARE_ZLIB_WINDOW_BITS, zlib_window_bits

    # transmission_modes=0x02 → ZIP only, no ZIPXL
    device = _make_device(transmission_modes=0x02)
    captured: dict = {}

    async def fake_execute(image_data, refresh_mode, use_compression=False, **kwargs):
        captured["use_compression"] = use_compression
        captured["compressed_data"] = kwargs["compressed_data"]

    monkeypatch.setattr(device._uploader, "execute_upload", fake_execute)
    image_data = b"abc123" * 100

    await device._uploader.dispatch_upload(image_data, RefreshMode.FULL, True, None, None)

    assert captured["use_compression"] is True
    assert zlib_window_bits(captured["compressed_data"]) == FIRMWARE_ZLIB_WINDOW_BITS


# ─── _execute_upload: error paths ────────────────────────────────────────────


@pytest.mark.asyncio
async def test_execute_upload_raises_valueerror_when_compression_args_missing() -> None:
    """use_compression=True without compressed_data/uncompressed_size must raise ValueError."""
    device = _make_device()
    device._attach(_FakeConnection([]))
    with pytest.raises(ValueError, match="uncompressed_size and compressed_data are required"):
        await device._uploader.execute_upload(b"\x00" * 10, RefreshMode.FULL, use_compression=True)


@pytest.mark.asyncio
async def test_execute_upload_reraises_when_uncompressed_start_rejected() -> None:
    """InvalidResponseError from an uncompressed START is not swallowed (no fallback to try)."""
    from opendisplay.exceptions import InvalidResponseError

    device = _make_device()
    device._attach(_FakeConnection([ERR_FRAME]))
    with pytest.raises(InvalidResponseError):
        await device._uploader.execute_upload(b"\x00" * 10, RefreshMode.FULL, use_compression=False)


@pytest.mark.asyncio
async def test_execute_upload_raises_on_refresh_timeout_response() -> None:
    """Device sending 0x74 (refresh timed out) must surface as ProtocolError."""
    from opendisplay.exceptions import ProtocolError

    image_data = b"\x00" * 10
    device = _make_device()
    # Minimal sequence up to the refresh wait, then device sends 0x74
    fake = _FakeConnection([ACK_START, ACK_DATA, ACK_END, b"\x00\x74"])
    device._attach(fake)
    with pytest.raises(ProtocolError, match="refresh timed out"):
        await device._uploader.execute_upload(image_data, RefreshMode.FULL, use_compression=False)


@pytest.mark.asyncio
async def test_execute_upload_raises_on_unexpected_refresh_response() -> None:
    """Any non-0x73 / non-0x74 response while waiting for refresh must surface as ProtocolError."""
    from opendisplay.exceptions import ProtocolError

    image_data = b"\x00" * 10
    device = _make_device()
    fake = _FakeConnection([ACK_START, ACK_DATA, ACK_END, b"\x00\x43"])  # READ_FW_VERSION echo
    device._attach(fake)
    with pytest.raises(ProtocolError, match="Unexpected response"):
        await device._uploader.execute_upload(image_data, RefreshMode.FULL, use_compression=False)


# ─── DisplayConfig.supports_raw alias ────────────────────────────────────────


def test_display_config_bit0_alias_properties() -> None:
    """supports_zipxl and supports_raw are deprecated aliases for supports_streaming_decompression."""
    config = _make_config(transmission_modes=0x01)
    display_cfg = config.displays[0]
    assert display_cfg.supports_streaming_decompression is True
    assert display_cfg.supports_zipxl is True
    assert display_cfg.supports_raw is True

    config_no = _make_config(transmission_modes=0x02)
    display_cfg_no = config_no.displays[0]
    assert display_cfg_no.supports_streaming_decompression is False
    assert display_cfg_no.supports_zipxl is False
    assert display_cfg_no.supports_raw is False


# ─── _prepare_image: default FitMode ─────────────────────────────────────────


def test_prepare_image_default_fit_is_contain(monkeypatch: pytest.MonkeyPatch) -> None:
    """_prepare_image() must default to CONTAIN (letterbox), not STRETCH (distort)."""
    import inspect

    from opendisplay.device import OpenDisplayDevice as _Dev

    sig = inspect.signature(_Dev._prepare_image)
    default_fit = sig.parameters["fit"].default
    assert default_fit is FitMode.CONTAIN, (
        f"_prepare_image default fit is {default_fit!r}, expected FitMode.CONTAIN. "
        "STRETCH would distort non-matching aspect ratios."
    )


def test_prepare_image_defaults_tone_and_gamut_off() -> None:
    """_prepare_image() should leave tone/gamut compression disabled unless requested."""
    import inspect

    from opendisplay.device import OpenDisplayDevice as _Dev

    sig = inspect.signature(_Dev._prepare_image)
    assert sig.parameters["tone"].default == 0.0
    assert sig.parameters["gamut"].default == 0.0


# ─── upload_image: CPU work stays off the event loop ─────────────────────────


@pytest.mark.asyncio
async def test_upload_image_prepares_off_the_event_loop(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fit/dither/encode is CPU-bound (seconds with DBS); it must not block the caller's loop.

    Home Assistant awaits upload_image() on its event loop, so a synchronous
    _prepare_image() would stall every other integration for the whole dither.
    """
    import threading

    from PIL import Image

    class _Stop(Exception):
        pass

    device = _make_device()
    loop_thread = threading.current_thread()
    seen: list[threading.Thread] = []

    def probe(*_args: object, **_kwargs: object) -> tuple[bytes, bytes | None, Image.Image]:
        seen.append(threading.current_thread())
        raise _Stop

    monkeypatch.setattr(device, "_prepare_image", probe)
    with pytest.raises(_Stop):
        await device.upload_image(Image.new("RGB", (4, 4)))

    assert seen, "_prepare_image was not called"
    assert seen[0] is not loop_thread, "_prepare_image ran on the event-loop thread"


# ─── GRAYSCALE_4: split planes over either transport ─────────────────────────


def _make_gray4_device(transmission_modes: int = 0x02) -> OpenDisplayDevice:
    """Device reporting a 4-gray panel (uploads ship two split planes, plane0 ++ plane1)."""
    config = _make_config(transmission_modes=transmission_modes, width=8, height=8)
    caps = DeviceCapabilities(width=8, height=8, color_scheme=ColorScheme.GRAYSCALE_4)
    # Legacy-protocol tests: disable the PIPE_WRITE probe (see _make_device).
    device = OpenDisplayDevice(mac_address="AA:BB:CC:DD:EE:FF", config=config, capabilities=caps, max_queue_size=1)
    device._attach(SimpleNamespace(max_frame=244))  # inert link: these tests stop before any I/O
    return device


@pytest.mark.asyncio
async def test_gray4_uncompressed_dispatch_uses_uncompressed_protocol() -> None:
    """4-gray with compress=False streams the split planes via the bare-0x70 protocol."""
    device = _make_gray4_device()
    fake = _FakeConnection([ACK_START, ACK_DATA, ACK_END, ACK_REFRESH])
    device._attach(fake)
    # compress=False forces the uncompressed branch; the two planes stream as 0x71 chunks.
    await device._uploader.dispatch_upload(b"\x00" * 16, RefreshMode.FULL, False, None, None)
    assert fake.written[0][:2] == b"\x00\x70"  # bare START (no size header)
    assert fake.written[0] == b"\x00\x70"  # no payload → firmware infers uncompressed
    assert fake.written[1][:2] == b"\x00\x71"  # DATA


@pytest.mark.asyncio
async def test_gray4_compressed_start_rejected_falls_back_to_uncompressed() -> None:
    """A rejected compressed START for 4-gray falls back to the bare-0x70 protocol like any scheme."""
    device = _make_gray4_device()
    # Reject compressed START, then accept the uncompressed retry.
    fake = _FakeConnection([ERR_FRAME, ACK_START, ACK_DATA, ACK_END, ACK_REFRESH])
    device._attach(fake)
    await device._uploader.execute_upload(
        b"\x00" * 16,
        RefreshMode.FULL,
        use_compression=True,
        compressed_data=b"\xff" * 5,
        uncompressed_size=16,
    )
    assert len(fake.written[0]) > 2  # compressed START (size + data embedded)
    assert fake.written[1] == b"\x00\x70"  # bare uncompressed START retry


# ─── color_scheme capability guard ───────────────────────────────────────────


def test_grayscale8_config_raises_image_encoding_error() -> None:
    """color_scheme 9 (GRAYSCALE_8) is library-local, never a device wire value."""
    config = _make_config(color_scheme=9)
    device = OpenDisplayDevice(mac_address="AA:BB:CC:DD:EE:FF", config=config, max_queue_size=1)
    with pytest.raises(ImageEncodingError, match=r"\(0–8\)"):
        device._extract_capabilities_from_config()


def test_out_of_range_color_scheme_raises_image_encoding_error() -> None:
    """An out-of-range color_scheme surfaces as ImageEncodingError, not a bare ValueError."""
    config = _make_config(color_scheme=99)
    device = OpenDisplayDevice(mac_address="AA:BB:CC:DD:EE:FF", config=config, max_queue_size=1)
    with pytest.raises(ImageEncodingError, match=r"\(0–8\)"):
        device._extract_capabilities_from_config()


# ─── DBS refinement ──────────────────────────────────────────────────────────


def _display(width: int = 800, height: int = 480, width_mm: int = 160, height_mm: int = 96) -> DisplayConfig:
    import dataclasses

    base = _make_config(width=width, height=height).displays[0]
    return dataclasses.replace(base, active_width_mm=width_mm, active_height_mm=height_mm)


def test_display_ppi_from_physical_size() -> None:
    """800×480 on a 160×96 mm active area is 127 ppi (7.3" Spectra 6 class)."""
    assert _display().ppi == pytest.approx(127.0, abs=0.1)


@pytest.mark.parametrize("width_mm, height_mm", [(0, 96), (160, 0), (0, 0)])
def test_display_ppi_unknown_without_physical_size(width_mm: int, height_mm: int) -> None:
    assert _display(width_mm=width_mm, height_mm=height_mm).ppi is None


def test_resolve_dbs_true_uses_panel_ppi() -> None:
    from epaper_dithering import DbsParams

    from opendisplay.device.imaging import _resolve_dbs

    params = _resolve_dbs(True, _display())
    assert isinstance(params, DbsParams)
    assert params.ppi == pytest.approx(127.0, abs=0.1)
    # Everything except ppi stays at the library defaults.
    assert params.viewing_distance_cm == DbsParams().viewing_distance_cm
    assert params.max_passes == DbsParams().max_passes


@pytest.mark.parametrize("display", [None, "no-size"])
def test_resolve_dbs_true_without_physical_size_uses_library_defaults(display: str | None) -> None:
    from epaper_dithering import DbsParams

    from opendisplay.device.imaging import _resolve_dbs

    cfg = _display(width_mm=0, height_mm=0) if display == "no-size" else None
    assert _resolve_dbs(True, cfg) == DbsParams()


def test_resolve_dbs_passes_explicit_params_through() -> None:
    """Caller-supplied parameters win, even when the panel's ppi is known."""
    from epaper_dithering import DbsParams

    from opendisplay.device.imaging import _resolve_dbs

    explicit = DbsParams(viewing_distance_cm=150.0, ppi=200.0, max_passes=3)
    assert _resolve_dbs(explicit, _display()) is explicit


@pytest.mark.parametrize("off", [None, False])
def test_resolve_dbs_off(off: bool | None) -> None:
    from opendisplay.device.imaging import _resolve_dbs

    assert _resolve_dbs(off, _display()) is None


def test_prepare_image_forwards_resolved_dbs_to_dither_image(monkeypatch: pytest.MonkeyPatch) -> None:
    from epaper_dithering import DbsParams
    from PIL import Image

    import opendisplay.device.imaging as device_module

    config = _make_config(width=8, height=8)
    config = GlobalConfig(**{**config.__dict__, "displays": [_display(width=8, height=8, width_mm=2, height_mm=2)]})
    captured: dict[str, object] = {}
    real = device_module.dither_image

    def spy(image: Image.Image, palette: Palette, options: DitherOptions) -> Image.Image:
        captured["dbs"] = options.dbs
        return real(image, palette, options)

    monkeypatch.setattr(device_module, "dither_image", spy)
    device_module.prepare_image(Image.new("RGB", (8, 8)), config=config, dbs=True)

    dbs = captured["dbs"]
    assert isinstance(dbs, DbsParams)
    assert dbs.ppi == pytest.approx(101.6, abs=0.1)  # 8 px over 2 mm


def test_prepare_image_dbs_defaults_off(monkeypatch: pytest.MonkeyPatch) -> None:
    from PIL import Image

    import opendisplay.device.imaging as device_module

    captured: dict[str, object] = {}
    real = device_module.dither_image

    def spy(image: Image.Image, palette: Palette, options: DitherOptions) -> Image.Image:
        captured["dbs"] = options.dbs
        return real(image, palette, options)

    monkeypatch.setattr(device_module, "dither_image", spy)
    device_module.prepare_image(Image.new("RGB", (4, 4)), config=_make_config())
    assert captured["dbs"] is None


@pytest.mark.asyncio
async def test_upload_image_forwards_dbs(monkeypatch: pytest.MonkeyPatch) -> None:
    from PIL import Image

    class _Stop(Exception):
        pass

    device = _make_device()
    captured: dict[str, object] = {}

    def probe(*_args: object, **kwargs: object) -> tuple[bytes, bytes | None, Image.Image]:
        captured.update(kwargs)
        raise _Stop

    monkeypatch.setattr(device, "_prepare_image", probe)
    with pytest.raises(_Stop):
        await device.upload_image(Image.new("RGB", (4, 4)), dbs=True)
    assert captured["dbs"] is True


# ─── § 11.2 refusal frames, matched by exact length 3 ─────────────────────────


@pytest.mark.asyncio
async def test_read_claim_mode_refusal() -> None:
    """[FF][cmd][FD]: the display is in claim mode (setup in progress), not an unknown command."""
    device = OpenDisplayDevice(mac_address="AA:BB:CC:DD:EE:FF")
    device._attach(_FakeConnection([b"\xff\x70\xfd"]))
    with pytest.raises(ClaimModeError, match="claim mode"):
        await device._channel.read(timeout=5.0)


@pytest.mark.asyncio
async def test_read_claim_first_refusal() -> None:
    """[FF][51][FC]: an unclaimed display takes no firmware update right now, as after a release until it restarts."""
    device = OpenDisplayDevice(mac_address="AA:BB:CC:DD:EE:FF")
    device._attach(_FakeConnection([b"\xff\x51\xfc"]))
    with pytest.raises(ClaimFirstError, match="restart it, or claim it"):
        await device._channel.read(timeout=5.0)


@pytest.mark.asyncio
async def test_read_quarantine_refusal() -> None:
    """[FF][cmd][FB]: a claim-mode session ended without a claim less than 10 minutes ago."""
    device = OpenDisplayDevice(mac_address="AA:BB:CC:DD:EE:FF")
    device._attach(_FakeConnection([b"\xff\x73\xfb"]))
    with pytest.raises(QuarantinedError, match="0x0073"):
        await device._channel.read(timeout=5.0)


@pytest.mark.asyncio
async def test_read_frame_too_long_is_not_authentication() -> None:
    """[FF][cmd][FE]: the frame was over 244 bytes, a client bug; it does not ask for a key."""
    device = OpenDisplayDevice(mac_address="AA:BB:CC:DD:EE:FF")
    device._attach(_FakeConnection([b"\xff\x71\xfe"]))
    with pytest.raises(FrameTooLongError, match="0x0071"):
        await device._channel.read(timeout=5.0)


@pytest.mark.asyncio
@pytest.mark.parametrize("frame", [b"\xff\x70\xfd\x00", b"\xff\x70\xfe\x00", b"\x00\x43\xfe\x00"])
async def test_refusals_need_exactly_three_bytes(frame: bytes) -> None:
    """A 4-byte [FF][cmd][err][00] NACK whose error byte happens to be FD or FE is passed on as it is."""
    device = OpenDisplayDevice(mac_address="AA:BB:CC:DD:EE:FF")
    device._attach(_FakeConnection([frame]))
    assert await device._channel.read(timeout=5.0) == frame
