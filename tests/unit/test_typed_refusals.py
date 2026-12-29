"""Refusals firmware 3.0 gives a reason for: needs migration, panel busy, config write busy.

Frames follow Firmware_Unified ``opendisplay_protocol.h`` sections 4g and 4h: an upload START
NACK is ``[FF][70|76|80][err][00]`` with err 0x08 (no usable drive data) or 0x09 (panel busy);
a refused config write is ``[FF][41|42][01][00]`` while a display pass is running.
"""

from __future__ import annotations

import zlib
from pathlib import Path

import pytest
from PIL import Image
from test_device_partial import _config as partial_config
from test_device_partial import _image
from test_pipe_write import ScriptedConn, make_config, make_device, make_region, start_nack

from opendisplay import OpenDisplayDevice, PartialState, RefreshMode
from opendisplay.exceptions import (
    ConfigClearError,
    ConfigKeyMismatchError,
    ConfigReadOnlyError,
    ConfigSecretNeedsClaimError,
    ConfigWriteBusyError,
    InvalidResponseError,
    NeedsMigrationError,
    PanelBusyError,
    ProtocolError,
)
from opendisplay.models.capabilities import DeviceCapabilities
from opendisplay.models.enums import ColorScheme
from opendisplay.protocol import serialize_config
from opendisplay.protocol.config_parser import parse_config_response

ZIP_ONLY = 0x02  # no pipe bit: uploads go straight to DIRECT_WRITE
ZIP_AND_PIPE = 0x12
ACK_START, ACK_DATA, ACK_END, ACK_REFRESH = b"\x00\x70", b"\x00\x71", b"\x00\x72", b"\x00\x73"
_COMPRESSED = zlib.compress(b"\x00" * 64)


def _opcodes(conn: ScriptedConn) -> list[int]:
    return [frame[1] for frame in conn.written]


# ─── DIRECT_WRITE START (0x70) ───────────────────────────────────────────────


async def test_direct_write_start_needs_migration() -> None:
    dev, conn = make_device([bytes.fromhex("ff700800")], transmission_modes=ZIP_ONLY)

    with pytest.raises(NeedsMigrationError):
        await dev._uploader.execute_upload(b"\x00" * 8, RefreshMode.FULL, use_compression=False)

    assert _opcodes(conn) == [0x70]


async def test_compressed_start_needs_migration_does_not_fall_back() -> None:
    dev, conn = make_device([bytes.fromhex("ff700800")], transmission_modes=ZIP_ONLY)

    with pytest.raises(NeedsMigrationError):
        await dev._uploader.execute_upload(
            b"\x00" * 64, RefreshMode.FULL, use_compression=True, compressed_data=_COMPRESSED, uncompressed_size=64
        )

    assert _opcodes(conn) == [0x70]  # no second, uncompressed START


BUSY = bytes.fromhex("ff700900")


@pytest.fixture
def busy_waits(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    """The sleeps before a busy retry, recorded instead of slept."""
    waits: list[float] = []

    async def fake_sleep(seconds: float) -> None:
        waits.append(seconds)

    monkeypatch.setattr("opendisplay.device.upload.asyncio.sleep", fake_sleep)
    return waits


async def test_direct_write_start_busy_twice_raises_panel_busy(busy_waits: list[float]) -> None:
    dev, conn = make_device([BUSY, BUSY], transmission_modes=ZIP_ONLY)

    with pytest.raises(PanelBusyError):
        await dev._uploader.execute_upload(b"\x00" * 8, RefreshMode.FULL, use_compression=False)

    assert _opcodes(conn) == [0x70, 0x70]  # retried once, not more
    assert busy_waits == [5.0]


async def test_direct_write_start_busy_once_is_retried_after_5_s(busy_waits: list[float]) -> None:
    """§ 11.2(12): panel busy, retry once after at least 5 s."""
    dev, conn = make_device([BUSY, ACK_START, ACK_DATA, ACK_END, ACK_REFRESH], transmission_modes=ZIP_ONLY)

    await dev._uploader.execute_upload(b"\x00" * 8, RefreshMode.FULL, use_compression=False)

    assert _opcodes(conn) == [0x70, 0x70, 0x71, 0x72]
    assert busy_waits and busy_waits[0] >= 5.0


async def test_unknown_start_refusal_keeps_the_compressed_fallback() -> None:
    dev, conn = make_device(
        [bytes.fromhex("ff700a00"), ACK_START, ACK_DATA, ACK_END, ACK_REFRESH], transmission_modes=ZIP_ONLY
    )

    await dev._uploader.execute_upload(
        b"\x00" * 64, RefreshMode.FULL, use_compression=True, compressed_data=_COMPRESSED, uncompressed_size=64
    )

    assert _opcodes(conn)[:2] == [0x70, 0x70]  # compressed START refused, uncompressed START follows
    assert len(conn.written[1]) < len(conn.written[0])  # the retry carries no compressed payload


@pytest.mark.parametrize("reply", ["ff70", "ff700300", "ff700a00"])
async def test_uncompressed_start_refusal_is_still_an_invalid_response(reply: str) -> None:
    dev, conn = make_device([bytes.fromhex(reply)], transmission_modes=ZIP_ONLY)

    with pytest.raises(InvalidResponseError):
        await dev._uploader.execute_upload(b"\x00" * 8, RefreshMode.FULL, use_compression=False)
    assert _opcodes(conn) == [0x70]


# ─── Partial START (0x76) ────────────────────────────────────────────────────


def _partial_device(reply: bytes) -> tuple[OpenDisplayDevice, ScriptedConn, PartialState, Image.Image]:
    """A 16x8 device whose config allows partial updates, with one frame already displayed."""
    dev = OpenDisplayDevice(
        mac_address="AA:BB:CC:DD:EE:FF",
        config=partial_config(),
        capabilities=DeviceCapabilities(width=16, height=8, color_scheme=ColorScheme.MONO),
    )
    conn = ScriptedConn([reply])
    dev._attach(conn)
    state = PartialState(etag=0x01020304, last_image=_image().tobytes(), width=16, height=8, bytes_per_pixel=1)
    return dev, conn, state, _image(changed=True)


async def test_partial_start_needs_migration() -> None:
    dev, conn, state, new = _partial_device(bytes.fromhex("ff760800"))

    with pytest.raises(NeedsMigrationError):
        await dev.upload_prepared_image((b"\x00" * 16, None, new), state=state)

    assert _opcodes(conn) == [0x76]  # no fallback to a full 0x70 upload


async def test_partial_start_panel_busy() -> None:
    dev, conn, state, new = _partial_device(bytes.fromhex("ff760900"))

    with pytest.raises(PanelBusyError):
        await dev.upload_prepared_image((b"\x00" * 16, None, new), state=state)

    assert _opcodes(conn) == [0x76]


# ─── PIPE START (0x80) ───────────────────────────────────────────────────────


async def test_pipe_start_needs_migration() -> None:
    dev, conn = make_device([start_nack(0x08)], transmission_modes=ZIP_AND_PIPE)

    with pytest.raises(NeedsMigrationError):
        await dev.upload_prepared_image((b"\x00" * 8, None, Image.new("P", (8, 8), 0)))

    assert _opcodes(conn) == [0x80]  # no fallback to DIRECT_WRITE


@pytest.mark.parametrize("error", [0x03, 0x04])
async def test_pipe_start_other_nack_still_falls_back_to_direct_write(error: int) -> None:
    dev, conn = make_device(
        [start_nack(error), ACK_START, ACK_DATA, ACK_END, ACK_REFRESH], transmission_modes=ZIP_AND_PIPE
    )

    await dev.upload_prepared_image((b"\x00" * 8, None, Image.new("P", (8, 8), 0)), compress=False)

    assert _opcodes(conn)[:2] == [0x80, 0x70]
    assert conn.written[2] == b"\x00\x71" + b"\x00" * 8


async def test_pipe_start_unknown_opcode_answer_falls_back_to_direct_write() -> None:
    """[FF][80], the answer to an opcode the firmware does not implement (protocol 2.9), means no PIPE."""
    dev, conn = make_device([b"\xff\x80", ACK_START, ACK_DATA, ACK_END, ACK_REFRESH], transmission_modes=ZIP_AND_PIPE)

    await dev.upload_prepared_image((b"\x00" * 8, None, Image.new("P", (8, 8), 0)), compress=False)

    assert _opcodes(conn)[:2] == [0x80, 0x70]
    assert dev._uploader.pipe_probed and not dev._uploader.pipe_supported  # not probed again


async def test_pipe_partial_start_needs_migration() -> None:
    dev, conn = make_device([start_nack(0x08)], transmission_modes=ZIP_AND_PIPE)

    with pytest.raises(NeedsMigrationError):
        await dev._uploader.negotiate_pipe_partial(compressed=False, total_size=16, old_etag=0x1, region=make_region())

    assert _opcodes(conn) == [0x80]


async def test_pipe_start_0x09_is_not_panel_busy() -> None:
    """PIPE never sends "panel busy": it ACKs before the panel comes up. 0x09 there stays a plain NACK."""
    dev, conn = make_device(
        [start_nack(0x09), ACK_START, ACK_DATA, ACK_END, ACK_REFRESH], transmission_modes=ZIP_AND_PIPE
    )

    await dev.upload_prepared_image((b"\x00" * 8, None, Image.new("P", (8, 8), 0)), compress=False)

    assert _opcodes(conn)[:2] == [0x80, 0x70]  # fell back to DIRECT_WRITE as for any other pipe NACK


# ─── Config write (0x41 / 0x42) ──────────────────────────────────────────────


async def test_config_write_busy() -> None:
    dev, _ = make_device([bytes.fromhex("ff410100")])

    with pytest.raises(ConfigWriteBusyError):
        await dev.write_config(make_config())


@pytest.mark.parametrize("frames", [["ff410200"], ["0041", "ff420200"]], ids=["first chunk", "later chunk"])
async def test_config_write_read_only(frames: list[str]) -> None:
    """Protocol 2.9: [FF][41|42][02][00] is a read-only config (third-party firmware, or a locked one)."""
    config = _BG22_CONFIG if len(frames) > 1 else make_config()
    dev, conn = make_device([bytes.fromhex(f) for f in frames])

    with pytest.raises(ConfigReadOnlyError, match="read-only"):
        await dev.write_config(config)

    assert len(conn.written) == len(frames)  # not retried


async def test_config_clear_refusal_names_read_only_as_a_cause() -> None:
    dev, _ = make_device([bytes.fromhex("ff45")])

    with pytest.raises(ConfigClearError, match="read-only"):
        await dev.clear_config()


async def test_config_write_other_refusal_is_unchanged() -> None:
    dev, _ = make_device([bytes.fromhex("ff410000")])

    with pytest.raises(InvalidResponseError):
        await dev.write_config(make_config())


# ─── Config write refused by firmware 3.0 security (SECURITY_V2.md § 10.3, § 10.4) ────────────
# [FF][41|42][err][00]; 0x10 / 0x11 from Firmware_Unified f6d3a83 shared/core/od_sec2_wire.h.

_BG22_CONFIG = parse_config_response(
    (Path(__file__).parent.parent / "fixtures" / "configs" / "bg22_alpha_drive_packets.bin").read_bytes()
)


async def test_unclaimed_device_refusing_secrets_raises_secret_needs_claim() -> None:
    dev, _ = make_device([bytes.fromhex("ff411000")])

    with pytest.raises(ConfigSecretNeedsClaimError, match="claim"):
        await dev.write_config(make_config())


async def test_secret_refusal_on_the_last_chunk_of_a_chunked_write() -> None:
    chunks = -(-len(serialize_config(_BG22_CONFIG)) // 200)
    dev, _ = make_device([bytes.fromhex("0041")] + [bytes.fromhex("0042")] * (chunks - 2) + [bytes.fromhex("ff421000")])

    with pytest.raises(ConfigSecretNeedsClaimError):
        await dev.write_config(_BG22_CONFIG)


async def test_claimed_device_refusing_another_key_raises_key_mismatch() -> None:
    dev, _ = make_device([bytes.fromhex("ff411100")])

    with pytest.raises(ConfigKeyMismatchError, match="key"):
        await dev.write_config(make_config())


async def test_key_mismatch_on_a_later_chunk() -> None:
    dev, _ = make_device([bytes.fromhex("0041"), bytes.fromhex("ff421100")])

    with pytest.raises(ConfigKeyMismatchError):
        await dev.write_config(_BG22_CONFIG)


def test_new_config_write_refusals_are_protocol_errors() -> None:
    assert issubclass(ConfigSecretNeedsClaimError, ProtocolError)
    assert issubclass(ConfigKeyMismatchError, ProtocolError)
    assert not issubclass(ConfigSecretNeedsClaimError, ConfigWriteBusyError)  # not transient
