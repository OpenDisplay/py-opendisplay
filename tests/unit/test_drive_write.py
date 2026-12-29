"""Uploads in a named drive mode through CMD_DRIVE_WRITE_START (0x0085) (piece 3b, Task 5b).

Wire (Firmware_Unified f6d3a83 opendisplay_protocol.h): START [00][85][mode][refresh][flags][rsv:2]
(+ uncompressed_size:4 LE + first compressed bytes when flags bit0); answer [00][85][mode][passes]
[temp_c]; refusal [FF][85][err][mode]; data over 0x71; END 0x72; refresh-complete 0x73.
"""

from __future__ import annotations

import dataclasses
import zlib
from pathlib import Path

import pytest
from PIL import Image

import opendisplay
from opendisplay import OpenDisplayDevice
from opendisplay.device.drive_write import drive_frame_key
from opendisplay.device.imaging import prepare_multipass
from opendisplay.encoding.rect import Rect, crop_rect, paste_rect
from opendisplay.exceptions import (
    DriveEtagMismatchError,
    DriveModeSubstitutedError,
    DriveModeTemperatureError,
    DriveModeUnavailableError,
    DriveSequenceUnsupportedError,
    InvalidResponseError,
    NeedsMigrationError,
    PanelBusyError,
)
from opendisplay.models.config import GlobalConfig
from opendisplay.protocol.commands import build_drive_write_start
from opendisplay.protocol.config_parser import parse_config_response
from opendisplay.protocol.config_serializer import serialize_config
from opendisplay.protocol.responses import parse_drive_write_start

ALPHA = parse_config_response(
    (Path(__file__).parent.parent / "fixtures" / "configs" / "bg22_alpha_drive_packets.bin").read_bytes()
)
# A 3.0 BG22 identity: target 0x03, no display records, flags 0x01, max_config 3120, 128 steps.
IDENT_BG22 = bytes.fromhex("004604030001300c800000")
ACK_DATA, ACK_END, REFRESHED = b"\x00\x71", b"\x00\x72", b"\x00\x73"
# SEC_STATUS of an unclaimed 3.0 device (connect() reads it before any handshake, piece 4).
SEC_UNCLAIMED = bytes.fromhex("005402000000000000441bf6c96440100e0100")


def _version(major: int = 3, minor: int = 0) -> bytes:
    return b"\x00\x43" + bytes([major, minor, 40]) + b"0" * 40 + b"\x02"


def _config_reply(config: GlobalConfig) -> bytes:
    blob = serialize_config(config)
    return b"\x00\x40\x00\x00" + len(blob).to_bytes(2, "little") + blob


def _streaming(config: GlobalConfig) -> GlobalConfig:
    """The config with streaming decompression advertised (transmission_modes bit 0x01)."""
    display = dataclasses.replace(config.displays[0], transmission_modes=config.displays[0].transmission_modes | 0x01)
    return dataclasses.replace(config, displays=[display])


def _image() -> Image.Image:
    image = Image.new("RGB", (184, 360))
    for x in range(184):
        for y in range(360):
            image.putpixel((x, y), ((x * 7) % 256, (y * 3) % 256, ((x + y) * 5) % 256))
    return image


async def _connected(fake_transport, config: GlobalConfig = ALPHA):  # noqa: ANN001, ANN202
    fake = fake_transport([_version(), IDENT_BG22, SEC_UNCLAIMED, _config_reply(config)])
    dev = opendisplay.connect(transport=fake)
    await dev.__aenter__()
    fake.written.clear()
    fake.timeouts.clear()
    return dev, fake


def _script_transfer(dev, fake, start_answer: bytes, payload_len: int, *, inline: int = 0) -> None:  # noqa: ANN001
    chunk = dev.legacy._channel.direct_chunk_size()  # noqa: SLF001
    chunks = -(-(payload_len - inline) // chunk) if payload_len > inline else 0
    fake._responses.extend([start_answer] + [ACK_DATA] * chunks + [ACK_END, REFRESHED])  # noqa: SLF001


# ── the wire format ──────────────────────────────────────────────────────────


def test_start_bytes_uncompressed() -> None:
    assert build_drive_write_start(1, 0) == bytes.fromhex("00850100000000")


def test_start_bytes_compressed_carry_the_size_and_the_first_bytes() -> None:
    cmd = build_drive_write_start(1, 1, uncompressed_size=49680, first_chunk=b"\x78\x01\xaa")

    assert cmd == bytes.fromhex("00850101010000") + (49680).to_bytes(4, "little") + b"\x78\x01\xaa"


def test_start_answer_is_parsed() -> None:
    assert parse_drive_write_start(bytes.fromhex("0085010319")) == (1, 3, 25)
    assert parse_drive_write_start(bytes.fromhex("008501037f")) == (1, 3, None)  # 0x7F: unknown
    assert parse_drive_write_start(bytes.fromhex("00850103f6")) == (1, 3, -10)  # int8


@pytest.mark.parametrize(
    ("err", "error"),
    [
        (0x06, DriveModeTemperatureError),
        (0x07, DriveSequenceUnsupportedError),
        (0x08, PanelBusyError),
        (0x02, NeedsMigrationError),
        (0x03, DriveModeUnavailableError),
    ],
)
def test_each_refusal_maps_to_its_error(err: int, error: type[Exception]) -> None:
    with pytest.raises(error):
        parse_drive_write_start(bytes([0xFF, 0x85, err, 0x01]))


def test_an_unnamed_refusal_names_its_code() -> None:
    with pytest.raises(InvalidResponseError, match="0x01"):
        parse_drive_write_start(bytes([0xFF, 0x85, 0x01, 0x01]))


def test_an_etag_mismatch_is_named() -> None:
    """Protocol 2.5 refusal 0x09 (flag ETAG): named, not reported as an unknown error."""
    with pytest.raises(InvalidResponseError, match=r"0x09 \(the panel does not show the frame the etag names\)"):
        parse_drive_write_start(bytes([0xFF, 0x85, 0x09, 0x00]))


# ── the transfer ─────────────────────────────────────────────────────────────


async def test_colour16_upload_sends_start_all_passes_and_end(fake_transport) -> None:
    dev, fake = await _connected(fake_transport)
    frames, _ = prepare_multipass(_image(), ALPHA, next(m for m in ALPHA.display_modes if m.name == "colour16"))
    _script_transfer(dev, fake, bytes.fromhex("0085010319"), len(frames))

    await dev.display.show(_image(), mode="colour16")

    assert fake.written[0] == bytes.fromhex("00850100000000")  # BG22 here: no compression
    data = b"".join(frame[2:] for frame in fake.written[1:-1])
    assert all(frame[:2] == b"\x00\x71" for frame in fake.written[1:-1])
    assert data == frames
    assert fake.written[-1][:2] == b"\x00\x72"
    await dev.__aexit__(None, None, None)


async def test_mode_names_match_case_insensitively(fake_transport) -> None:
    dev, fake = await _connected(fake_transport)
    frames, _ = prepare_multipass(_image(), ALPHA, next(m for m in ALPHA.display_modes if m.name == "colour16"))
    _script_transfer(dev, fake, bytes.fromhex("0085010319"), len(frames))

    await dev.display.show(_image(), mode="Colour16")

    assert fake.written[0][2] == 1


async def test_compressed_start_carries_the_first_bytes_and_timeouts_follow_the_answer(fake_transport) -> None:
    config = _streaming(ALPHA)
    dev, fake = await _connected(fake_transport, config)
    frames, _ = prepare_multipass(_image(), config, next(m for m in config.display_modes if m.name == "colour16"))
    from opendisplay.encoding import compress_image_data

    stream = compress_image_data(frames, level=6, window_bits=9)  # the transfer's own, deterministic
    _script_transfer(dev, fake, bytes.fromhex("0085010319"), len(stream), inline=200 - 11)

    await dev.display.show(_image(), mode="colour16")

    start = fake.written[0]
    assert start[:7] == bytes.fromhex("00850100010000")  # flags bit0 COMPRESSED
    assert int.from_bytes(start[7:11], "little") == len(frames)
    sent = start[11:] + b"".join(f[2:] for f in fake.written[1:] if f[:2] == b"\x00\x71")
    assert zlib.decompressobj().decompress(sent) == frames
    assert fake.timeouts[0] == 10 + max(90, (3 - 1) * 45)  # START with inline data
    end_index = next(i for i, f in enumerate(fake.written) if f[:2] == b"\x00\x72")
    assert fake.timeouts[end_index] == max(90, 3 * 45)  # END: one refresh per pass


async def test_a_substituted_mode_sends_nothing_more_and_raises(fake_transport) -> None:
    dev, fake = await _connected(fake_transport)
    fake._responses.append(bytes.fromhex("0085000119"))  # the device runs mode 0 instead  # noqa: SLF001

    with pytest.raises(DriveModeSubstitutedError) as err:
        await dev.display.show(_image(), mode="colour16")

    assert (err.value.requested, err.value.actual, err.value.temp_c) == ("colour16", 0, 25)
    assert len(fake.written) == 1


async def test_a_pass_count_other_than_the_config_raises(fake_transport) -> None:
    dev, fake = await _connected(fake_transport)
    fake._responses.append(bytes.fromhex("0085010219"))  # device expects 2 frames, we encoded 3  # noqa: SLF001

    with pytest.raises(InvalidResponseError, match="pass"):
        await dev.display.show(_image(), mode="colour16")

    assert len(fake.written) == 1


async def test_a_temperature_refusal_names_the_window(fake_transport) -> None:
    dev, fake = await _connected(fake_transport)
    fake._responses.append(bytes([0xFF, 0x85, 0x06, 0x01]))  # noqa: SLF001

    with pytest.raises(DriveModeTemperatureError, match="colour16"):
        await dev.display.show(_image(), mode="colour16")


@pytest.mark.parametrize("name", ["fast", "partial", "FAST"])
async def test_reserved_names_are_rejected_before_any_io(fake_transport, name: str) -> None:
    dev, fake = await _connected(fake_transport)

    with pytest.raises(ValueError, match="refresh|partial"):
        await dev.display.show(_image(), mode=name)

    assert fake.written == []


async def test_an_unknown_name_lists_the_devices_modes(fake_transport) -> None:
    dev, fake = await _connected(fake_transport)

    with pytest.raises(ValueError, match="full, colour16"):
        await dev.display.show(_image(), mode="sepia")

    assert fake.written == []


async def test_a_single_pass_named_mode_sends_the_normal_frame(fake_transport) -> None:
    dev, fake = await _connected(fake_transport)
    frames, _ = prepare_multipass(_image(), ALPHA, next(m for m in ALPHA.display_modes if m.name == "full"))
    _script_transfer(dev, fake, bytes.fromhex("0085000119"), len(frames))

    await dev.display.show(_image(), mode="full")

    assert fake.written[0] == bytes.fromhex("00850000000000")
    assert b"".join(frame[2:] for frame in fake.written[1:-1]) == frames


async def test_named_drive_write_disarms_pending_preload(fake_transport) -> None:
    dev, fake = await _connected(fake_transport)
    try:
        info = bytes.fromhex("00 47 01 08 00 10 00 00 00 10 02 00")
        fake._responses.extend([info, b"\x00\x4a\x03", info, b"\x00\x4a"])  # noqa: SLF001
        await dev.legacy.flash_preload(3)

        image = Image.new("RGB", (184, 360), "white")
        mode = next(mode for mode in ALPHA.display_modes if mode.name == "full")
        frames, _ = prepare_multipass(image, ALPHA, mode)
        _script_transfer(dev, fake, bytes.fromhex("0085000119"), len(frames))
        await dev.display.show(image, mode="full", compress=False)
    finally:
        await dev.__aexit__(None, None, None)
    assert fake.written[:5] == [
        b"\x00\x47",
        b"\x00\x4a\x03",
        b"\x00\x47",
        b"\x00\x4a\xff",
        bytes.fromhex("00850000000000"),
    ]


async def test_show_without_a_mode_is_todays_upload(fake_transport, monkeypatch) -> None:
    dev, fake = await _connected(fake_transport)
    calls: list[tuple] = []

    async def upload_image(self: OpenDisplayDevice, image: Image.Image, **kwargs: object) -> Image.Image:
        calls.append((image, kwargs))
        return image

    monkeypatch.setattr(OpenDisplayDevice, "upload_image", upload_image)
    image = _image()

    result = await dev.display.show(image, dither_mode=opendisplay.DitherMode.NONE)

    assert result is None
    assert len(calls) == 1 and calls[0][0] is image
    assert calls[0][1]["dither_mode"] is opendisplay.DitherMode.NONE
    assert calls[0][1]["refresh_mode"] is opendisplay.RefreshMode.FULL
    assert fake.written == []


async def test_a_refused_end_raises(fake_transport) -> None:
    dev, fake = await _connected(fake_transport)
    frames, _ = prepare_multipass(_image(), ALPHA, next(m for m in ALPHA.display_modes if m.name == "full"))
    _script_transfer(dev, fake, bytes.fromhex("0085000119"), len(frames))
    fake._responses[-2] = b"\xff\x72"  # END refused instead of acknowledged  # noqa: SLF001

    with pytest.raises(InvalidResponseError):
        await dev.display.show(_image(), mode="full")


# ── review fixes (piece 3b review I1 I2 M1) ──────────────────────────────────


async def test_encoding_and_compression_run_off_the_event_loop(fake_transport, monkeypatch) -> None:  # I1
    import threading

    import opendisplay.device.api as api

    config = _streaming(ALPHA)
    dev, fake = await _connected(fake_transport, config)
    threads: dict[str, threading.Thread] = {}
    real_prepare, real_compress = api.prepare_drive_mode, api.compress_image_data

    def prepare(*args, **kwargs):  # noqa: ANN002, ANN003, ANN202
        threads["prepare"] = threading.current_thread()
        return real_prepare(*args, **kwargs)

    def compress(*args, **kwargs):  # noqa: ANN002, ANN003, ANN202
        threads["compress"] = threading.current_thread()
        return real_compress(*args, **kwargs)

    monkeypatch.setattr(api, "prepare_drive_mode", prepare)
    monkeypatch.setattr(api, "compress_image_data", compress)
    frames = real_prepare(_image(), config, "colour16").frames
    from opendisplay.encoding import compress_image_data

    _script_transfer(
        dev,
        fake,
        bytes.fromhex("0085010319"),
        len(compress_image_data(frames, level=6, window_bits=9)),
        inline=200 - 11,
    )

    await dev.display.show(_image(), mode="colour16")

    assert threads["prepare"] is not threading.main_thread()
    assert threads["compress"] is not threading.main_thread()


async def test_an_option_the_mode_path_cannot_take_is_a_type_error_before_any_io(fake_transport) -> None:  # I2
    dev, fake = await _connected(fake_transport)

    with pytest.raises(TypeError):
        await dev.display.show(_image(), mode="colour16", tone=0.5)  # type: ignore[call-arg]

    assert fake.written == []


async def test_a_mode_upload_returns_the_panel_temperature(fake_transport) -> None:  # I2
    dev, fake = await _connected(fake_transport)
    frames, _ = prepare_multipass(_image(), ALPHA, next(m for m in ALPHA.display_modes if m.name == "full"))
    _script_transfer(dev, fake, bytes.fromhex("0085000119"), len(frames))

    assert await dev.display.show(_image(), mode="full") == 25


async def test_the_mode_of_display_0_is_used_not_another_displays(fake_transport) -> None:  # M1
    from opendisplay.models.panel_drive import LengthPrefixedPacket

    other = next(p for p in ALPHA.length_prefixed_packets if p.packet_type == 0xAE and p.body[1] == 1)
    body = bytearray(other.body)
    body[0] = 1  # the same mode_index, for display instance 1
    config = dataclasses.replace(
        ALPHA,
        length_prefixed_packets=[
            LengthPrefixedPacket(number=9, packet_type=0xAE, body=bytes(body)),
            *ALPHA.length_prefixed_packets,
        ],
    )
    dev, _ = await _connected(fake_transport, config)

    assert dev.display.drive_mode("colour16").instance_number == 0


async def test_nominal_colours_are_reported_for_an_unmeasured_multi_pass_mode(fake_transport) -> None:  # M3
    dev, _ = await _connected(fake_transport)

    assert dev.display.nominal_colours(dev.display.drive_mode("colour16")) is True
    assert dev.display.nominal_colours(dev.display.drive_mode("full")) is False


# ── the etag claim (protocol 2.5) ────────────────────────────────────────────


def test_start_with_an_etag_claim_carries_it_after_the_header() -> None:
    """Flag bit3 ETAG; [old_etag:4 BE] follows the header, before uncompressed_size."""
    assert build_drive_write_start(1, 0, old_etag=0x11223344) == bytes.fromhex("00850100080000") + bytes.fromhex(
        "11223344"
    )
    cmd = build_drive_write_start(1, 1, old_etag=0x11223344, uncompressed_size=100, first_chunk=b"\x78")
    assert cmd == bytes.fromhex("00850101090000") + bytes.fromhex("11223344") + (100).to_bytes(4, "little") + b"\x78"


def test_start_with_a_rectangle_carries_it_after_the_claim() -> None:
    """Flag bit4 RECT; [x,y,w,h:2 LE] after old_etag, before uncompressed_size."""
    rect = Rect(8, 2, 16, 3)
    cmd = build_drive_write_start(1, 0, old_etag=0x11223344, rect=rect, uncompressed_size=6, first_chunk=b"\x78")
    assert cmd == (
        bytes.fromhex("00850100190000")
        + bytes.fromhex("11223344")
        + bytes.fromhex("0800020010000300")
        + (6).to_bytes(4, "little")
        + b"\x78"
    )


def test_a_rectangle_without_a_claim_is_refused() -> None:
    with pytest.raises(ValueError, match="claim"):
        build_drive_write_start(1, 0, rect=Rect(0, 0, 8, 1))


def test_an_etag_mismatch_raises_its_own_error() -> None:
    with pytest.raises(DriveEtagMismatchError):
        parse_drive_write_start(bytes([0xFF, 0x85, 0x09, 0x00]))


# ── what the display shows: state=, the etag, hold codes ─────────────────────

# The same BG22 identity at protocol minor 5: the firmware checks a drive write's etag claim.
IDENT_V5 = bytes.fromhex("004605030001300c800000")
HOLD_TAIL = bytes([1, 0x01, 1, 0xFF, 0x08, 2, 0])  # experimental, hold code 3, held_k_code 2


def _with_hold_mode(config: GlobalConfig = ALPHA) -> GlobalConfig:
    """``config`` plus mode 2 ``partial_bw``: ``full``'s sequence with a hold-code tail."""
    full = next(p for p in config.length_prefixed_packets if p.packet_type == 0xAE and p.body[1] == 0)
    body = bytearray(full.body)
    body[1] = 2
    body[2:14] = b"partial_bw".ljust(12, b"\x00")
    packet = dataclasses.replace(full, number=2, body=bytes(body) + HOLD_TAIL)
    return dataclasses.replace(config, length_prefixed_packets=[*config.length_prefixed_packets, packet])


HOLD = _with_hold_mode()


async def _connected_v5(fake_transport, config: GlobalConfig = HOLD):  # noqa: ANN001, ANN202
    # Firmware 3.2: drive-write etags (protocol minor 5) and the frame layout came with it.
    fake = fake_transport([_version(3, 2), IDENT_V5, SEC_UNCLAIMED, _config_reply(config)])
    dev = opendisplay.connect(transport=fake)
    await dev.__aenter__()
    fake.written.clear()
    fake.timeouts.clear()
    return dev, fake


def _plain(color: tuple[int, int, int] = (255, 255, 255), box: tuple[int, int, int] | None = None) -> Image.Image:
    image = Image.new("RGB", (184, 360), color)
    if box is not None:
        image.paste(box, (40, 80, 120, 200))
    return image


def _frames(image: Image.Image, mode: str, config: GlobalConfig = HOLD) -> bytes:
    return prepare_multipass(image, config, config_mode(config, mode), dither_mode=opendisplay.DitherMode.NONE)[0]


def config_mode(config: GlobalConfig, name: str):  # noqa: ANN201
    return next(m for m in config.display_modes if m.name == name)


def _sent(fake) -> bytes:  # noqa: ANN001
    return b"".join(frame[2:] for frame in fake.written[1:-1])


async def test_a_mode_write_with_state_names_the_new_frame_and_records_it(fake_transport) -> None:
    dev, fake = await _connected_v5(fake_transport)
    frames = _frames(_plain(), "full")
    _script_transfer(dev, fake, bytes.fromhex("0085000119"), len(frames))
    state = opendisplay.PartialState()

    await dev.display.show(_plain(), mode="full", state=state, dither_mode=opendisplay.DitherMode.NONE)

    assert fake.written[0] == bytes.fromhex("00850000000000")  # a whole frame claims nothing
    end = fake.written[-1]
    assert end[:3] == b"\x00\x72\x00" and len(end) == 7
    assert state.etag == int.from_bytes(end[3:7], "big") != 0
    assert state.last_image == frames and state.frame_key


async def test_a_hold_mode_sends_only_the_changed_pixels_and_claims_the_prior(fake_transport) -> None:
    from opendisplay.encoding.hold import hold_unchanged
    from opendisplay.encoding.layout import scheme_geometry

    dev, fake = await _connected_v5(fake_transport)
    white, boxed = _frames(_plain(), "full"), _frames(_plain(box=(0, 0, 0)), "partial_bw")
    state = opendisplay.PartialState()
    _script_transfer(dev, fake, bytes.fromhex("0085000119"), len(white))
    await dev.display.show(_plain(), mode="full", state=state, dither_mode=opendisplay.DitherMode.NONE)
    prior_etag = state.etag
    fake.written.clear()
    _script_transfer(dev, fake, bytes.fromhex("0085020119"), len(boxed))

    await dev.display.show(
        _plain(box=(0, 0, 0)), mode="partial_bw", state=state, dither_mode=opendisplay.DitherMode.NONE
    )

    assert fake.written[0] == bytes.fromhex("00850200080000") + prior_etag.to_bytes(4, "big")
    ext = config_mode(HOLD, "partial_bw").ext
    cells = scheme_geometry(HOLD.displays[0].frame_layout, 3, 184, 360).cells
    assert _sent(fake) == hold_unchanged(boxed, white, ext, cells=cells).frame
    assert state.last_image == boxed  # the frame the panel shows, not the one with hold codes
    assert state.etag == int.from_bytes(fake.written[-1][3:7], "big") not in (0, prior_etag)


async def test_a_refused_claim_sends_the_whole_frame_without_one(fake_transport) -> None:
    """A reboot or another host's write: the device refuses the claim and clears its etag."""
    dev, fake = await _connected_v5(fake_transport)
    boxed = _frames(_plain(box=(0, 0, 0)), "partial_bw")
    state = opendisplay.PartialState()
    state.commit(
        0x11223344,
        _frames(_plain(), "full"),
        184,
        360,
        frame_key=drive_frame_key(HOLD.displays[0], HOLD.displays[0].color_scheme),
    )
    fake._responses.append(bytes([0xFF, 0x85, 0x09, 0x02]))  # noqa: SLF001
    _script_transfer(dev, fake, bytes.fromhex("0085020119"), len(boxed))

    await dev.display.show(
        _plain(box=(0, 0, 0)), mode="partial_bw", state=state, dither_mode=opendisplay.DitherMode.NONE
    )

    assert fake.written[0] == bytes.fromhex("00850200080000") + bytes.fromhex("11223344")
    assert fake.written[1] == bytes.fromhex("00850200000000")
    assert b"".join(frame[2:] for frame in fake.written[2:-1]) == boxed
    assert state.last_image == boxed and state.etag not in (0, 0x11223344)


async def test_a_hold_mode_without_a_prior_sends_the_whole_frame(fake_transport) -> None:
    dev, fake = await _connected_v5(fake_transport)
    boxed = _frames(_plain(box=(0, 0, 0)), "partial_bw")
    state = opendisplay.PartialState()
    state.commit(0x11223344, b"\x00" * 16, 16, 8)  # a palette frame of the plain upload path
    _script_transfer(dev, fake, bytes.fromhex("0085020119"), len(boxed))

    await dev.display.show(
        _plain(box=(0, 0, 0)), mode="partial_bw", state=state, dither_mode=opendisplay.DitherMode.NONE
    )

    assert fake.written[0] == bytes.fromhex("00850200000000")
    assert _sent(fake) == boxed


async def test_firmware_that_does_not_check_the_claim_keeps_no_frame(fake_transport) -> None:
    """Protocol minor 4: no claim can be proven, so the state is forgotten."""
    dev, fake = await _connected(fake_transport, HOLD)
    frames = _frames(_plain(), "full")
    state = opendisplay.PartialState()
    state.commit(0x11223344, frames, 184, 360, frame_key="stale")
    _script_transfer(dev, fake, bytes.fromhex("0085000119"), len(frames))

    await dev.display.show(_plain(), mode="full", state=state, dither_mode=opendisplay.DitherMode.NONE)

    assert fake.written[0] == bytes.fromhex("00850000000000")
    assert fake.written[-1] == b"\x00\x72\x00"
    assert (state.etag, state.last_image) == (0, None)


async def test_a_multi_pass_write_keeps_no_frame(fake_transport) -> None:
    dev, fake = await _connected_v5(fake_transport)
    frames, _ = prepare_multipass(_image(), HOLD, config_mode(HOLD, "colour16"))
    state = opendisplay.PartialState()
    state.commit(0x11223344, b"\x00", 1, 1, frame_key="x")
    _script_transfer(dev, fake, bytes.fromhex("0085010319"), len(frames))

    await dev.display.show(_image(), mode="colour16", state=state)

    assert fake.written[-1] == b"\x00\x72\x00"
    assert (state.etag, state.last_image) == (0, None)


async def test_show_without_a_mode_passes_the_state_to_the_upload(fake_transport, monkeypatch) -> None:
    dev, _ = await _connected(fake_transport)
    seen: list[object] = []

    async def upload_image(self: OpenDisplayDevice, image: Image.Image, **kwargs: object) -> Image.Image:
        seen.append(kwargs.get("state"))
        return image

    monkeypatch.setattr(OpenDisplayDevice, "upload_image", upload_image)
    state = opendisplay.PartialState()

    await dev.display.show(_image(), state=state)

    assert seen == [state]


# ── rectangles (START flag RECT) ─────────────────────────────────────────────
AREA_TAIL = bytes([1, 0x02])  # AREA, rect_align 8 (absent)
FAST_TAIL = bytes([1, 0x04])  # FAST


def _mode_packet(config: GlobalConfig, index: int, name: str, tail: bytes, *, native: int | None = None):  # noqa: ANN202
    """``full``'s 0xAE renamed to ``index``/``name`` with ``tail``; ``native`` = a built-in waveform, no sequence."""
    full = next(p for p in config.length_prefixed_packets if p.packet_type == 0xAE and p.body[1] == 0)
    head = bytearray(full.body[:37])
    head[1] = index
    head[2:14] = name.encode().ljust(12, b"\x00")
    seq = full.body[37 : 37 + (head[35] | head[36] << 8)]
    if native is not None:
        head[19] = native
        head[35:37] = b"\x00\x00"
        seq = b""
    return dataclasses.replace(full, number=10 + index, body=bytes(head) + seq + tail)


RECT = dataclasses.replace(
    ALPHA,
    length_prefixed_packets=[
        *ALPHA.length_prefixed_packets,
        _mode_packet(ALPHA, 3, "area", AREA_TAIL),
        _mode_packet(ALPHA, 4, "fastseq", FAST_TAIL),
        _mode_packet(ALPHA, 5, "du", FAST_TAIL, native=1),
        _mode_packet(ALPHA, 6, "loadbw", b"", native=0xFE),
    ],
)
BOX = Rect(40, 80, 80, 120)  # _plain's box, x and w on 8-pixel steps


def _crop(frame: bytes) -> bytes:
    return crop_rect(frame, BOX, width=184, height=360, bits=2, planes=1)


async def _rect_device(fake_transport, mode: str, config: GlobalConfig = RECT):  # noqa: ANN001, ANN202
    """Connected, with a white frame drawn in ``full`` and recorded in the returned state."""
    dev, fake = await _connected_v5(fake_transport, config)
    white = _frames(_plain(), "full", config)
    state = opendisplay.PartialState()
    _script_transfer(dev, fake, bytes.fromhex("0085000119"), len(white))
    await dev.display.show(_plain(), mode="full", state=state, dither_mode=opendisplay.DitherMode.NONE)
    fake.written.clear()
    return dev, fake, state, white, _frames(_plain(box=(0, 0, 0)), mode, config)


def _rect_start(mode: int, etag: int, rect: Rect = BOX) -> bytes:
    return build_drive_write_start(mode, 0, old_etag=etag, rect=rect)


async def test_an_area_mode_sends_only_the_changed_rectangle(fake_transport) -> None:
    dev, fake, state, _, boxed = await _rect_device(fake_transport, "area")
    prior = state.etag
    _script_transfer(dev, fake, bytes.fromhex("0085030119"), len(_crop(boxed)))

    await dev.display.show(_plain(box=(0, 0, 0)), mode="area", state=state, dither_mode=opendisplay.DitherMode.NONE)

    assert fake.written[0] == _rect_start(3, prior)
    assert _sent(fake) == _crop(boxed)
    assert state.last_image == boxed  # the whole frame the glass now shows
    assert state.etag == int.from_bytes(fake.written[-1][3:7], "big") not in (0, prior)


async def test_a_fast_sequence_mode_sends_the_old_rectangle_then_the_new(fake_transport) -> None:
    dev, fake, state, white, boxed = await _rect_device(fake_transport, "fastseq")
    _script_transfer(dev, fake, bytes.fromhex("0085040119"), 2 * len(_crop(boxed)))

    await dev.display.show(_plain(box=(0, 0, 0)), mode="fastseq", state=state, dither_mode=opendisplay.DitherMode.NONE)

    assert _sent(fake) == _crop(white) + _crop(boxed)


async def test_an_unchanged_frame_is_sent_whole(fake_transport) -> None:
    dev, fake, state, white, _ = await _rect_device(fake_transport, "area")
    _script_transfer(dev, fake, bytes.fromhex("0085030119"), len(white))

    await dev.display.show(_plain(), mode="area", state=state, dither_mode=opendisplay.DitherMode.NONE)

    assert fake.written[0] == bytes.fromhex("00850300000000")
    assert _sent(fake) == white


async def test_a_refused_rectangle_claim_sends_the_whole_frame(fake_transport) -> None:
    dev, fake, state, _, boxed = await _rect_device(fake_transport, "area")
    prior = state.etag
    fake._responses.append(bytes([0xFF, 0x85, 0x09, 0x03]))  # noqa: SLF001
    _script_transfer(dev, fake, bytes.fromhex("0085030119"), len(boxed))

    await dev.display.show(_plain(box=(0, 0, 0)), mode="area", state=state, dither_mode=opendisplay.DitherMode.NONE)

    assert fake.written[0] == _rect_start(3, prior)
    assert fake.written[1] == bytes.fromhex("00850300000000")
    assert b"".join(frame[2:] for frame in fake.written[2:-1]) == boxed
    assert state.last_image == boxed


async def test_a_native_controller_that_lost_its_record_is_given_the_prior(fake_transport) -> None:
    """The ask: refused with the etag kept; the prior goes in the load-state mode, then the rectangle."""
    dev, fake, state, white, boxed = await _rect_device(fake_transport, "du")
    prior = state.etag
    fake._responses.append(bytes([0xFF, 0x85, 0x09, 0x05]))  # noqa: SLF001
    _script_transfer(dev, fake, bytes.fromhex("0085060119"), len(white))  # the load-state write
    load_end = 1 + -(-len(white) // dev.legacy._channel.direct_chunk_size()) + 1  # noqa: SLF001
    _script_transfer(dev, fake, bytes.fromhex("0085050119"), len(_crop(boxed)))

    await dev.display.show(_plain(box=(0, 0, 0)), mode="du", state=state, dither_mode=opendisplay.DitherMode.NONE)

    assert fake.written[0] == _rect_start(5, prior)
    assert fake.written[1] == build_drive_write_start(6, 0, old_etag=prior)
    assert b"".join(frame[2:] for frame in fake.written[2:load_end]) == white
    assert fake.written[load_end] == b"\x00\x72\x00" + prior.to_bytes(4, "big")  # names the same frame
    assert fake.written[load_end + 1] == _rect_start(5, prior)
    assert b"".join(frame[2:] for frame in fake.written[load_end + 2 : -1]) == _crop(boxed)
    assert state.last_image == boxed and state.etag not in (0, prior)


async def test_a_stale_prior_refused_again_on_the_load_write_sends_the_whole_frame(fake_transport) -> None:
    dev, fake, state, _, boxed = await _rect_device(fake_transport, "du")
    prior = state.etag
    fake._responses.extend([bytes([0xFF, 0x85, 0x09, 0x05]), bytes([0xFF, 0x85, 0x09, 0x06])])  # noqa: SLF001
    _script_transfer(dev, fake, bytes.fromhex("0085050119"), len(boxed))

    await dev.display.show(_plain(box=(0, 0, 0)), mode="du", state=state, dither_mode=opendisplay.DitherMode.NONE)

    assert fake.written[0] == _rect_start(5, prior)
    assert fake.written[1] == build_drive_write_start(6, 0, old_etag=prior)
    assert fake.written[2] == bytes.fromhex("00850500000000")
    assert b"".join(frame[2:] for frame in fake.written[3:-1]) == boxed


# ── show(region=...) ─────────────────────────────────────────────────────────
def _two_boxes() -> Image.Image:
    """_plain's box, and a second one well outside it."""
    image = _plain(box=(0, 0, 0))
    image.paste((0, 0, 0), (136, 0, 184, 40))
    return image


async def test_a_region_changes_only_that_area_of_the_panel(fake_transport) -> None:
    dev, fake, state, _, boxed = await _rect_device(fake_transport, "area")
    prior = state.etag
    _script_transfer(dev, fake, bytes.fromhex("0085030119"), len(_crop(boxed)))

    await dev.display.show(
        _two_boxes(), mode="area", state=state, region=tuple(BOX), dither_mode=opendisplay.DitherMode.NONE
    )

    assert fake.written[0] == _rect_start(3, prior)
    assert _sent(fake) == _crop(boxed)
    assert state.last_image == boxed  # the second box was never drawn


async def test_a_region_inside_the_change_cuts_it_to_the_pixel(fake_transport) -> None:
    dev, fake, state, white, boxed = await _rect_device(fake_transport, "area")
    prior = state.etag
    region = Rect(40, 80, 37, 10)  # not on 8-pixel steps: the write is widened, the change is not
    shown = paste_rect(white, boxed, region, width=184, height=360, bits=2, planes=1)
    sent = Rect(40, 80, 40, 10)
    crop = crop_rect(shown, sent, width=184, height=360, bits=2, planes=1)
    _script_transfer(dev, fake, bytes.fromhex("0085030119"), len(crop))

    await dev.display.show(
        _two_boxes(), mode="area", state=state, region=tuple(region), dither_mode=opendisplay.DitherMode.NONE
    )

    assert fake.written[0] == _rect_start(3, prior, sent)
    assert _sent(fake) == crop
    assert state.last_image == shown


async def test_no_region_sends_the_whole_frame(fake_transport) -> None:
    dev, fake, state, _, boxed = await _rect_device(fake_transport, "area")
    _script_transfer(dev, fake, bytes.fromhex("0085030119"), len(boxed))

    await dev.display.show(
        _plain(box=(0, 0, 0)), mode="area", state=state, region=None, dither_mode=opendisplay.DitherMode.NONE
    )

    assert fake.written[0] == bytes.fromhex("00850300000000")
    assert _sent(fake) == boxed
    assert state.last_image == boxed


@pytest.mark.parametrize("region", [(0, 0, 0, 10), (180, 0, 8, 10), (-1, 0, 8, 8), (0, 0, 184, 361)])
async def test_a_region_outside_the_panel_is_refused_before_any_io(fake_transport, region) -> None:  # noqa: ANN001
    dev, fake, state, _, _ = await _rect_device(fake_transport, "area")

    with pytest.raises(ValueError, match="panel"):
        await dev.display.show(_plain(), mode="area", state=state, region=region)

    assert fake.written == []


async def test_a_region_without_a_mode_is_refused(fake_transport) -> None:
    dev, fake, state, _, _ = await _rect_device(fake_transport, "area")

    with pytest.raises(ValueError, match="mode"):
        await dev.display.show(_plain(), state=state, region=(0, 0, 8, 8))

    assert fake.written == []


async def test_a_region_on_a_display_whose_frame_is_not_linear_is_refused_before_any_io(fake_transport) -> None:
    mirrored = dataclasses.replace(RECT, displays=[dataclasses.replace(RECT.displays[0], frame_scan=2)])
    dev, fake, state, white, _ = await _rect_device(fake_transport, "area", mirrored)
    etag = state.etag

    with pytest.raises(ValueError, match="linear"):
        await dev.display.show(_plain(box=(0, 0, 0)), mode="area", state=state, region=tuple(BOX))

    assert fake.written == []
    assert state.last_image == white and state.etag == etag  # the panel still shows it


# ── encoding and sending apart (prepare_drive_mode / show_prepared) ──────────


def test_prepare_drive_mode_encodes_the_named_mode_without_a_device() -> None:
    mode = next(m for m in ALPHA.display_modes if m.name == "colour16")
    frames, processed = prepare_multipass(_image(), ALPHA, mode)

    prepared = opendisplay.prepare_drive_mode(_image(), ALPHA, "Colour16")

    assert prepared.mode == mode
    assert prepared.frames == frames
    assert prepared.processed.tobytes() == processed.tobytes()


@pytest.mark.parametrize(("name", "match"), [("fast", "refresh"), ("partial", "partial"), ("sepia", "full, colour16")])
def test_prepare_drive_mode_refuses_a_name_it_cannot_draw(name: str, match: str) -> None:
    with pytest.raises(ValueError, match=match):
        opendisplay.prepare_drive_mode(_image(), ALPHA, name)


@pytest.mark.parametrize("rotate", list(opendisplay.Rotation))
def test_a_prepared_frame_previews_like_a_normal_upload(rotate: opendisplay.Rotation) -> None:
    """``preview_image`` turns a drive-mode frame back to face the source, as it does a normal one."""
    _, _, normal = opendisplay.prepare_image(_image(), config=ALPHA, compress=False, rotate=rotate)

    prepared = opendisplay.prepare_drive_mode(_image(), ALPHA, "colour16", rotate=rotate)
    preview = opendisplay.preview_image(prepared.processed, config=ALPHA, rotate=rotate)

    assert prepared.processed.size == normal.size
    assert preview.mode == "RGB"
    assert preview.size == opendisplay.preview_image(normal, config=ALPHA, rotate=rotate).size


async def test_show_prepared_sends_the_prepared_frames(fake_transport) -> None:
    dev, fake = await _connected(fake_transport)
    prepared = opendisplay.prepare_drive_mode(_image(), ALPHA, "colour16")
    _script_transfer(dev, fake, bytes.fromhex("0085010319"), len(prepared.frames))

    temp_c = await dev.display.show_prepared(prepared)

    assert temp_c == 25
    assert fake.written[0] == bytes.fromhex("00850100000000")
    assert b"".join(frame[2:] for frame in fake.written[1:-1]) == prepared.frames


async def test_show_prepared_refuses_frames_for_a_mode_the_device_defines_differently(fake_transport) -> None:
    dev, fake = await _connected(fake_transport)
    mode = next(m for m in ALPHA.display_modes if m.name == "colour16")
    stale = dataclasses.replace(mode, passes=2)
    prepared = opendisplay.DriveModeImage(mode=stale, frames=b"\x00" * 16, processed=_image())

    with pytest.raises(ValueError, match="prepare"):
        await dev.display.show_prepared(prepared)

    assert fake.written == []


async def test_show_prepared_refuses_a_mode_the_device_no_longer_has(fake_transport) -> None:
    dev, fake = await _connected(fake_transport)
    gone = dataclasses.replace(ALPHA.display_modes[1], name="sepia")
    prepared = opendisplay.DriveModeImage(mode=gone, frames=b"\x00" * 16, processed=_image())

    with pytest.raises(ValueError, match="sepia"):
        await dev.display.show_prepared(prepared)

    assert fake.written == []


# ── a 4-gray drive mode on a panel the 2.x list does not name ────────────────


def _with_gray4_mode(config: GlobalConfig) -> GlobalConfig:
    """``config`` plus a single-pass 4-gray mode, as Firmware_Unified's 0x003B preset declares one."""
    full = next(p for p in config.length_prefixed_packets if p.packet_type == 0xAE and p.body[1] == 0)
    body = bytearray(full.body)  # <BB12sBB...: instance, mode index, name, colour scheme, passes
    body[1] = 2
    body[2:14] = b"gray4".ljust(12, b"\x00")
    body[14] = opendisplay.ColorScheme.GRAYSCALE_4
    gray4 = dataclasses.replace(full, body=bytes(body))
    return dataclasses.replace(config, length_prefixed_packets=[*config.length_prefixed_packets, gray4])


def test_a_declared_gray4_mode_is_not_checked_against_the_2x_panel_list(caplog) -> None:  # noqa: ANN001
    config = _with_gray4_mode(ALPHA)
    assert config.displays[0].panel_ic_type not in opendisplay.display_palettes.PANELS_4GRAY

    with caplog.at_level("WARNING"):
        opendisplay.prepare_drive_mode(_image(), config, "gray4")

    assert "4-gray" not in caplog.text


@pytest.mark.parametrize("prepared", [False, True])
async def test_gray4_refusal_names_the_mode_and_ordinary_upload_dithers_to_mono(fake_transport, prepared) -> None:
    display = dataclasses.replace(
        ALPHA.displays[0],
        pixel_width=8,
        pixel_height=8,
        color_scheme=opendisplay.ColorScheme.MONO,
    )
    config = _with_gray4_mode(dataclasses.replace(ALPHA, displays=[display]))
    dev, fake = await _connected(fake_transport, config)
    image = Image.new("L", (8, 8), 128)
    gray = opendisplay.prepare_drive_mode(image, config, "gray4")
    fake._responses.append(bytes.fromhex("ff850302"))
    state = opendisplay.PartialState(etag=1, last_image=gray.frames, width=8, height=8, bytes_per_pixel=1)

    with pytest.raises(
        DriveModeUnavailableError,
        match=r"^The device has no drive mode 'gray4' for the fitted panel \(0x03\); "
        r"the stored config may have changed since it was read\.$",
    ) as caught:
        if prepared:
            await dev.display.show_prepared(gray, state=state, compress=False)
        else:
            await dev.display.show(image, mode="gray4", state=state, compress=False)

    assert caught.value.mode == "gray4"
    assert fake.written == [bytes.fromhex("00850200000000")]
    assert state.etag == 0 and state.last_image is None

    fake.written.clear()
    fake._responses.extend([b"\x00\x70", ACK_DATA, ACK_END, REFRESHED])
    await dev.display.show(image, compress=False)

    frame, _, processed = opendisplay.prepare_image(image, config=config, compress=False)
    assert set(processed.tobytes()) == {0, 1}
    assert len(frame) == 8 and len(gray.frames) == 16
    assert fake.written == [b"\x00\x70", b"\x00\x71" + frame, b"\x00\x72\x00"]
    await dev.__aexit__(None, None, None)


def test_a_display_set_to_gray4_on_an_unlisted_panel_still_warns(caplog) -> None:  # noqa: ANN001
    display = dataclasses.replace(ALPHA.displays[0], color_scheme=opendisplay.ColorScheme.GRAYSCALE_4)
    config = dataclasses.replace(ALPHA, displays=[display])

    with caplog.at_level("WARNING"):
        opendisplay.prepare_image(_image(), config=config, compress=False)

    assert "not a known 4-gray panel" in caplog.text


# ── below a substitute window, a compressed START is refused for its size ────
# Firmware_Unified od_cmd_drive.c: drive_begin() substitutes mode 0 outside the window, then
# od_epd_cfg_stream_init() compares the declared size (passes x frame of the mode asked for) with
# mode 0's and refuses 0x04. Without compression START declares no size and is answered with the
# mode the device runs.


def _substituting(config: GlobalConfig, policy: int = 1) -> GlobalConfig:
    """``config`` with colour16's temperature policy set (1 = substitute, 2 = reject)."""
    packets = []
    for p in config.length_prefixed_packets:
        if p.packet_type == 0xAE and p.body[2:10] == b"colour16":
            body = bytearray(p.body)
            body[18] = policy  # <BB12sBBbbB: instance, index, name, scheme, passes, min, max, policy
            p = dataclasses.replace(p, body=bytes(body))
        packets.append(p)
    return dataclasses.replace(config, length_prefixed_packets=packets)


REFUSED_SIZE = bytes([0xFF, 0x85, 0x04, 0x01])


async def test_a_size_refusal_below_a_substitute_window_names_the_mode_the_device_runs(fake_transport) -> None:
    config = _substituting(_streaming(ALPHA))
    dev, fake = await _connected(fake_transport, config)
    fake._responses.extend([REFUSED_SIZE, bytes.fromhex("0085000118")])  # noqa: SLF001

    with pytest.raises(DriveModeSubstitutedError) as err:
        await dev.display.show(_image(), mode="colour16")

    assert (err.value.requested, err.value.actual, err.value.temp_c) == ("colour16", 0, 24)
    assert len(fake.written) == 2  # the compressed START, then one without data: nothing else
    assert fake.written[0][4] & 0x01  # COMPRESSED
    assert fake.written[1] == bytes.fromhex("00850100000000")


async def test_when_the_second_start_is_accepted_the_frames_go_uncompressed(fake_transport) -> None:
    """The window can open between the two STARTs (the chip reading is refreshed every advert)."""
    config = _substituting(_streaming(ALPHA))
    dev, fake = await _connected(fake_transport, config)
    frames = opendisplay.prepare_drive_mode(_image(), config, "colour16").frames
    fake._responses.append(REFUSED_SIZE)  # noqa: SLF001
    _script_transfer(dev, fake, bytes.fromhex("0085010319"), len(frames))

    assert await dev.display.show(_image(), mode="colour16") == 25

    assert fake.written[1] == bytes.fromhex("00850100000000")
    assert b"".join(f[2:] for f in fake.written[2:] if f[:2] == b"\x00\x71") == frames


@pytest.mark.parametrize("policy", [0, 2])
async def test_a_size_refusal_without_a_substitute_window_is_reported(fake_transport, policy: int) -> None:
    dev, fake = await _connected(fake_transport, _substituting(_streaming(ALPHA), policy))
    fake._responses.append(REFUSED_SIZE)  # noqa: SLF001

    with pytest.raises(InvalidResponseError, match="0x04"):
        await dev.display.show(_image(), mode="colour16")

    assert len(fake.written) == 1


async def test_an_uncompressed_size_refusal_is_not_repeated(fake_transport) -> None:
    dev, fake = await _connected(fake_transport, _substituting(ALPHA))  # BG22 here: no compression
    fake._responses.append(REFUSED_SIZE)  # noqa: SLF001

    with pytest.raises(InvalidResponseError, match="0x04"):
        await dev.display.show(_image(), mode="colour16")

    assert len(fake.written) == 1
