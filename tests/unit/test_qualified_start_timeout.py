"""START waits for qualified uploads cover the raw erase or the whole card file reservation."""

from __future__ import annotations

import struct
from dataclasses import replace

import pytest
from PIL import Image
from test_drive_write import ALPHA, _config_reply
from test_named_store import _frames
from test_qualified_store_upload import _FLAGS, _commands, _info, _qualified_detail, _ref, _setup

from opendisplay import AuthenticationRequiredError, DitherMode, OpenDisplayTimeoutError
from opendisplay.encoding.multipass import SCHEME_BWRY16
from opendisplay.models.stores import StoreBackend, StoreFlag

_START = b"\x00\x58\x08"
_SIZE = (400, 300)
_LOST = OpenDisplayTimeoutError("no START reply")


def _sized_info(frame_bytes: int, backend: StoreBackend, *, erase: int = 4096) -> bytes:
    info = bytearray(_info(flags=_FLAGS | StoreFlag.WRITE_NAMED, backend=backend, stride=47 * 4096, erase=erase))
    struct.pack_into("<I", info, 10, frame_bytes)
    return bytes(info)


@pytest.mark.parametrize("pipe", [False, True], ids=["direct", "pipe"])
@pytest.mark.parametrize(
    ("backend", "erase", "expected"),
    [
        # 960000 + 32 bytes round up to 235 units of 4 KiB, as in the legacy slot_stride.
        (StoreBackend.SD, 4096, 114.0),
        (StoreBackend.RAW, 4096, 38.8),
        (StoreBackend.RAW, 8192, 29.6),
    ],
    ids=["sd", "raw", "raw_8k_erase"],
)
async def test_ordinary_start_waits_for_erase_or_card_reservation(backend, erase, expected, pipe) -> None:
    frame = bytes(960_000)
    info = _sized_info(len(frame), backend, erase=erase)
    device, ble = _setup(info, _qualified_detail(1), _LOST, info=info)
    async with device:
        ref = await _ref(device)
        with pytest.raises(OpenDisplayTimeoutError, match="no START reply"):
            # The card reserves the full frame, however small the compressed payload is.
            await device.stores.write(ref, 1, frame, pipe=pipe, compressed=True)
    assert _commands(ble)[-1].startswith(_START)
    assert ble.read_response.await_args.kwargs["timeout"] == pytest.approx(expected)


@pytest.mark.parametrize("render", [False, True], ids=["prepared", "rendered"])
@pytest.mark.parametrize(
    ("backend", "expected"),
    # Three 30000-byte passes plus the header take 22 units of 4 KiB. Raw START erases only the head.
    [(StoreBackend.SD, 28.8), (StoreBackend.RAW, 38.8)],
    ids=["sd", "raw"],
)
async def test_named_start_waits_for_every_pass_on_a_card(backend, expected, render) -> None:
    display = replace(ALPHA.displays[0], pixel_width=_SIZE[0], pixel_height=_SIZE[1], rotation=0, transmission_modes=1)
    config = replace(ALPHA, displays=[display])
    frames = _frames(config, Image.new("RGB", _SIZE))
    assert len(frames) == 90_000
    info = _sized_info(30_000, backend)
    slots = (1, 2, 3) if backend == StoreBackend.RAW else (1,)
    configs = [_config_reply(config)] * (2 if render else 1)
    device, ble = _setup(info, *configs, *map(_qualified_detail, slots), _LOST, info=info)
    async with device:
        ref = await _ref(device)
        with pytest.raises(OpenDisplayTimeoutError, match="no START reply"):
            if render:
                await device.stores.store_drive_image(
                    ref, 1, Image.new("RGB", _SIZE), mode="colour16", dither_mode=DitherMode.NONE
                )
            else:
                await device.stores.write_named(ref, 1, frames, mode=1, passes=3, scheme=SCHEME_BWRY16, compressed=True)
    assert _commands(ble)[-1].startswith(_START)
    assert ble.read_response.await_args.kwargs["timeout"] == pytest.approx(expected)


async def test_rendered_card_upload_budgets_the_reservation_in_the_session() -> None:
    display = replace(ALPHA.displays[0], pixel_width=1600, pixel_height=1200, rotation=0, transmission_modes=1)
    config = replace(ALPHA, displays=[display])
    info = _sized_info(480_000, StoreBackend.SD)
    replies = [_config_reply(config), _config_reply(config), _qualified_detail(1)]
    device, ble = _setup(info, *replies, info=info)
    async with device:
        ref = await _ref(device)
        # The 432 s left cover a 20 s START and the transfer, but not reserving three passes (161 s).
        device._channel.session.established_at -= 3600 * 0.9 - 432
        with pytest.raises(AuthenticationRequiredError, match="insufficient time"):
            await device.stores.store_drive_image(
                ref, 1, Image.new("RGB", (1600, 1200)), mode="colour16", dither_mode=DitherMode.NONE
            )
    assert not any(command.startswith(_START) for command in _commands(ble))


async def test_named_card_start_counts_the_longer_multipass_header() -> None:
    # Three 2720-byte passes: with 32 bytes added they fill two 4 KiB units exactly. The file has a
    # 40-byte header, so its last 8 bytes need a third.
    size = (160, 68)
    display = replace(ALPHA.displays[0], pixel_width=size[0], pixel_height=size[1], rotation=0, transmission_modes=1)
    frames = _frames(replace(ALPHA, displays=[display]), Image.new("RGB", size))
    assert len(frames) + 32 == 2 * 4096
    info = _sized_info(len(frames) // 3, StoreBackend.SD)
    device, ble = _setup(
        info, _config_reply(replace(ALPHA, displays=[display])), _qualified_detail(1), _LOST, info=info
    )
    async with device:
        ref = await _ref(device)
        with pytest.raises(OpenDisplayTimeoutError, match="no START reply"):
            await device.stores.write_named(ref, 1, frames, mode=1, passes=3, scheme=SCHEME_BWRY16, compressed=True)
    assert _commands(ble)[-1].startswith(_START)
    assert ble.read_response.await_args.kwargs["timeout"] == pytest.approx(3 * 0.4 + 20)
