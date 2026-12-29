"""START waits for qualified uploads cover the raw erase or the whole card file reservation."""

from __future__ import annotations

from contextlib import asynccontextmanager
from dataclasses import replace

import pytest
from PIL import Image
from test_drive_write import ALPHA, _config_reply
from test_named_store import _frames
from test_qualified_store_upload import _FLAGS, _commands, _info, _qualified_detail, _ref, _setup

from opendisplay import DitherMode, OpenDisplayTimeoutError
from opendisplay.encoding.multipass import SCHEME_BWRY16
from opendisplay.models.stores import StoreBackend, StoreFlag

_START = b"\x00\x58\x08"


@asynccontextmanager
async def _start_wait(backend, frame_bytes, expected, *responses, erase=4096):
    info = _info(
        flags=_FLAGS | StoreFlag.WRITE_NAMED, backend=backend, stride=47 * 4096, erase=erase, frame_bytes=frame_bytes
    )
    device, ble = _setup(info, *responses, OpenDisplayTimeoutError("no START reply"), info=info)
    async with device:
        ref = await _ref(device)
        # START waits for the device even when the session has less time left.
        session = device._channel.session
        session.timeout_s = 60
        session.established_at -= 45
        with pytest.raises(OpenDisplayTimeoutError, match="no START reply"):
            yield device.stores, ref
    assert _commands(ble)[-1].startswith(_START)
    assert ble.read_response.await_args.kwargs["timeout"] == pytest.approx(expected)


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
    async with _start_wait(backend, len(frame), expected, _qualified_detail(1), erase=erase) as (stores, ref):
        await stores.write(ref, 1, frame, pipe=pipe, compressed=True)


@pytest.mark.parametrize("render", [False, True], ids=["prepared", "rendered"])
@pytest.mark.parametrize(
    ("backend", "size", "expected"),
    [
        # Three 30000-byte passes plus the header take 22 units. Raw erases only the head.
        (StoreBackend.SD, (400, 300), 28.8),
        (StoreBackend.RAW, (400, 300), 38.8),
        # 3 * 2720 + 32 exactly fills two units. The 40-byte ODF2 header requires a third.
        (StoreBackend.SD, (160, 68), 21.2),
    ],
    ids=["sd", "raw", "sd-header-boundary"],
)
async def test_named_start_waits_for_every_pass_on_a_card(backend, size, expected, render) -> None:
    display = replace(ALPHA.displays[0], pixel_width=size[0], pixel_height=size[1], rotation=0, transmission_modes=1)
    config = replace(ALPHA, displays=[display])
    image = Image.new("RGB", size)
    slots = (1, 2, 3) if backend == StoreBackend.RAW else (1,)
    configs = [_config_reply(config)] * (2 if render else 1)
    frame_bytes = size[0] * size[1] // 4
    async with _start_wait(backend, frame_bytes, expected, *configs, *map(_qualified_detail, slots)) as (stores, ref):
        if render:
            await stores.store_drive_image(ref, 1, image, mode="colour16", dither_mode=DitherMode.NONE)
        else:
            frames = _frames(config, image)
            assert len(frames) == 3 * frame_bytes
            await stores.write_named(ref, 1, frames, mode=1, passes=3, scheme=SCHEME_BWRY16, compressed=True)
