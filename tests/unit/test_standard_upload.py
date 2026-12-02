"""Mode-0 upload rules of the OpenDisplay standard (opendisplay_protocol.h § 11.2(3), (8))."""

from __future__ import annotations

import pytest
from PIL import Image
from test_profile import _config, _display

import opendisplay
from opendisplay import OpenDisplayDevice
from opendisplay.device.upload import Uploader
from opendisplay.exceptions import ImageEncodingError
from opendisplay.protocol import serialize_config


def test_the_refresh_wait_is_at_least_130_s() -> None:
    """§ 11.2(3): 0x73 / 0x74 after END, 130 s at least (the old ESP32 refresh loop runs ~126 s)."""
    assert Uploader.TIMEOUT_REFRESH >= 130
    assert OpenDisplayDevice.TIMEOUT_REFRESH == Uploader.TIMEOUT_REFRESH


def _config_reply(config) -> bytes:  # noqa: ANN001
    blob = serialize_config(config)
    return b"\x00\x40\x00\x00" + len(blob).to_bytes(2, "little") + blob


@pytest.mark.parametrize("scheme", [9, 10])
async def test_schemes_9_and_10_are_refused_with_the_reason(fake_transport, scheme: int) -> None:
    """§ 11.2(8): 9 and 10 are never a DisplayConfig scheme; refuse with a message, send nothing."""
    config = _config(displays=[_display(pixel_width=16, pixel_height=4, color_scheme=scheme, rotation=0)])
    version = b"\x00\x43" + bytes([3, 3, 40]) + b"0" * 40 + b"\x02"
    ident = bytes([0x00, 0x46, 9, 1, 0]) + bytes.fromhex("00a00f00000000")
    fake = fake_transport([version, ident, _config_reply(config)])

    async with opendisplay.connect(transport=fake) as dev:
        fake.written.clear()
        with pytest.raises(ImageEncodingError, match=f"color scheme value {scheme}"):
            await dev.display.show(Image.new("RGB", (16, 4)))

    assert fake.written == []
