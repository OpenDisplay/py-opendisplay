"""Test upload image source-rotation behavior."""

from __future__ import annotations

import pytest
from epaper_dithering import DitherMode
from PIL import Image

from opendisplay import prepare_image, preview_image
from opendisplay.device.imaging import _rotate_source_image
from opendisplay.models.config import (
    DisplayConfig,
    GlobalConfig,
    ManufacturerData,
    PowerOption,
    SystemConfig,
)
from opendisplay.models.enums import ColorScheme, FitMode, Rotation


def _config(
    width: int = 2,
    height: int = 2,
    color_scheme: ColorScheme = ColorScheme.MONO,
    rotation: int = 0,
) -> GlobalConfig:
    return GlobalConfig(
        system=SystemConfig(
            ic_type=0,
            communication_modes=0,
            device_flags=0,
            pwr_pin=0xFF,
            reserved=b"\x00" * 17,
        ),
        manufacturer=ManufacturerData(
            manufacturer_id=0,
            board_type=0,
            board_revision=0,
            reserved=b"\x00" * 18,
        ),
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
                rotation=rotation,
                reset_pin=0xFF,
                busy_pin=0xFF,
                dc_pin=0xFF,
                cs_pin=0xFF,
                data_pin=0,
                partial_update_support=0,
                color_scheme=color_scheme.value,
                transmission_modes=0,
                clk_pin=0,
                reserved_pins=b"\x00" * 7,
                full_update_mC=0,
                reserved=b"\x00" * 4,
            )
        ],
    )


def _stub_prepare_pipeline(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        "opendisplay.device.imaging.get_palette_for_display",
        lambda panel_ic_type, color_scheme, use_measured_palettes, size_mm: None,
    )
    monkeypatch.setattr(
        "opendisplay.device.imaging.dither_image",
        lambda image, palette, options: image.convert("P"),
    )
    monkeypatch.setattr(
        "opendisplay.device.imaging.encode_image",
        lambda image, color_scheme, layout: b"\x01\x02",
    )


def test_rotate_source_image_requires_rotation_enum() -> None:
    """rotate must be Rotation enum, not raw int."""
    image = Image.new("RGB", (2, 1), (255, 255, 255))

    with pytest.raises(TypeError, match="rotate must be Rotation"):
        _rotate_source_image(image, 90)  # type: ignore[arg-type]


def test_rotate_source_image_uses_clockwise_semantics() -> None:
    """ROTATE_90 and ROTATE_270 should rotate clockwise from caller perspective."""
    image = Image.new("RGB", (2, 2))
    image.putpixel((0, 0), (255, 0, 0))  # A
    image.putpixel((1, 0), (0, 255, 0))  # B
    image.putpixel((0, 1), (0, 0, 255))  # C
    image.putpixel((1, 1), (255, 255, 0))  # D

    rotated_90 = _rotate_source_image(image, Rotation.ROTATE_90)
    assert [rotated_90.getpixel((x, y)) for y in range(2) for x in range(2)] == [
        (0, 0, 255),  # C
        (255, 0, 0),  # A
        (255, 255, 0),  # D
        (0, 255, 0),  # B
    ]

    rotated_270 = _rotate_source_image(image, Rotation.ROTATE_270)
    assert [rotated_270.getpixel((x, y)) for y in range(2) for x in range(2)] == [
        (0, 255, 0),  # B
        (255, 255, 0),  # D
        (255, 0, 0),  # A
        (0, 0, 255),  # C
    ]


def test_prepare_image_rotates_before_fit(monkeypatch: pytest.MonkeyPatch) -> None:
    """Rotation should be applied before fit strategy sees source dimensions."""
    _stub_prepare_pipeline(monkeypatch)

    seen: dict[str, tuple[int, int]] = {}

    def fake_fit_image(image: Image.Image, target_size: tuple[int, int], fit: FitMode) -> Image.Image:
        seen["size_before_fit"] = image.size
        return image.resize(target_size)

    monkeypatch.setattr("opendisplay.device.imaging.fit_image", fake_fit_image)

    image = Image.new("RGB", (4, 2), (255, 255, 255))
    encoded, compressed, processed = prepare_image(
        image,
        config=_config(width=2, height=2),
        dither_mode=DitherMode.BURKES,
        compress=False,
        fit=FitMode.CONTAIN,
        rotate=Rotation.ROTATE_90,
    )

    assert seen["size_before_fit"] == (2, 4)
    assert encoded == b"\x01\x02"
    assert compressed is None
    assert processed.size == (2, 2)


def test_prepare_image_without_rotation_preserves_orientation_before_fit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """ROTATE_0 should keep source orientation before fit."""
    _stub_prepare_pipeline(monkeypatch)

    seen: dict[str, tuple[int, int]] = {}

    def fake_fit_image(image: Image.Image, target_size: tuple[int, int], fit: FitMode) -> Image.Image:
        seen["size_before_fit"] = image.size
        return image.resize(target_size)

    monkeypatch.setattr("opendisplay.device.imaging.fit_image", fake_fit_image)

    image = Image.new("RGB", (4, 2), (255, 255, 255))
    prepare_image(
        image,
        config=_config(width=2, height=2),
        dither_mode=DitherMode.BURKES,
        compress=False,
        fit=FitMode.CONTAIN,
        rotate=Rotation.ROTATE_0,
    )

    assert seen["size_before_fit"] == (4, 2)


_K, _W, _R = (0, 0, 0), (255, 255, 255), (255, 0, 0)
# 4x2 and lopsided, so any wrong rotation or mirror changes some pixel.
_SOURCE_ROWS = [[_R, _W, _W, _K], [_W, _W, _K, _W]]


@pytest.mark.parametrize(
    ("base", "rotate"),
    [
        (0, Rotation.ROTATE_0),
        (90, Rotation.ROTATE_0),
        (0, Rotation.ROTATE_180),
        (90, Rotation.ROTATE_180),
        (180, Rotation.ROTATE_90),
    ],
)
def test_preview_image_restores_source_orientation(base: int, rotate: Rotation) -> None:
    """The preview of a dithered frame faces the same way as the source image."""
    source = Image.new("RGB", (4, 2))
    for y, row in enumerate(_SOURCE_ROWS):
        for x, color in enumerate(row):
            source.putpixel((x, y), color)
    transposed = (base + rotate.value) % 180 == 90
    config = _config(*((2, 4) if transposed else (4, 2)), color_scheme=ColorScheme.BWR, rotation=base)

    _, _, processed = prepare_image(source, config=config, dither_mode=DitherMode.NONE, rotate=rotate)
    preview = preview_image(processed, config=config, rotate=rotate)

    assert preview.mode == "RGB"
    assert [[preview.getpixel((x, y)) for x in range(4)] for y in range(2)] == _SOURCE_ROWS
