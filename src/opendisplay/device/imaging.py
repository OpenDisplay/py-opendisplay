"""Image preparation for upload: rotation, fitting and dithering. No I/O."""

from __future__ import annotations

import dataclasses
import logging
from typing import TYPE_CHECKING, Final

import numpy as np
from epaper_dithering import DbsParams, DitherMode, DitherOptions, Palette, dither_image
from PIL import Image

from ..display_palettes import PANELS_4GRAY, get_gray4_codes, get_palette_for_display
from ..encoding import (
    FIRMWARE_ZLIB_WINDOW_BITS,
    compress_image_data,
    encode_2bpp,
    encode_bitplanes,
    encode_gray4_bitplanes,
    encode_image,
    fit_image,
    normalize_source_image,
)
from ..encoding.layout import FrameLayout, normalize_split_scheme, resolve_layout, scheme_geometry
from ..encoding.multipass import SCHEME_BWRY16, encode_multipass, mode_palette, single_pass_palette
from ..exceptions import ImageEncodingError
from ..models.capabilities import DeviceCapabilities
from ..models.config import DisplayConfig, GlobalConfig
from ..models.enums import ColorScheme, FitMode, Rotation
from ..models.firmware import FirmwareVersion
from ..models.panel_drive import COLOR_SCHEME_INHERIT, DisplayCalibration, DisplayMode
from ..models.profile import find_drive_mode

_LOGGER = logging.getLogger(__name__)

_BWRY_IDENTITY: Final = (0, 1, 2, 3)  # black, white, yellow, red: the dither palette's order


_INDEX_TO_ROTATION: dict[int, Rotation] = {
    0: Rotation.ROTATE_0,
    1: Rotation.ROTATE_90,
    2: Rotation.ROTATE_180,
    3: Rotation.ROTATE_270,
}


def _capabilities_rotation(raw: int) -> Rotation:
    """Convert a DeviceCapabilities.rotation int to a Rotation enum.

    Tolerates both degree values (0/90/180/270) stored by current code and
    raw firmware indices (0/1/2/3) that may exist in older serialized data.
    """
    try:
        return Rotation(raw)
    except ValueError:
        return _INDEX_TO_ROTATION.get(raw, Rotation.ROTATE_0)


def _rotate_source_image(image: Image.Image, rotate: Rotation) -> Image.Image:
    """Rotate source image by enum value before fitting.

    Rotation uses clockwise semantics for API ergonomics.
    """
    if not isinstance(rotate, Rotation):
        raise TypeError(f"rotate must be Rotation, got {type(rotate).__name__}")

    if rotate == Rotation.ROTATE_0:
        return image
    if rotate == Rotation.ROTATE_90:
        return image.transpose(Image.Transpose.ROTATE_270)
    if rotate == Rotation.ROTATE_180:
        return image.transpose(Image.Transpose.ROTATE_180)
    if rotate == Rotation.ROTATE_270:
        return image.transpose(Image.Transpose.ROTATE_90)
    return image


def _capabilities_from_config(config: GlobalConfig) -> DeviceCapabilities:
    if not config.displays:
        raise RuntimeError("Config has no display information")

    display = config.displays[0]
    rotation = display.rotation_enum
    color_scheme = ColorScheme.from_value(display.color_scheme)
    panel = next((p for p in config.display_panels if p.instance_number == display.instance_number), None)
    return DeviceCapabilities(
        width=display.pixel_width,
        height=display.pixel_height,
        color_scheme=color_scheme,
        rotation=rotation.value if isinstance(rotation, Rotation) else 0,
        bwry_codes=panel.code_map if panel is not None else None,
        gray4_codes=panel.code_map if panel is not None and panel.gray4_map else None,
        frame_layout=display.frame_layout,
    )


def _checked(codes: tuple[int, int, int, int]) -> tuple[int, int, int, int]:
    if sorted(codes) != [0, 1, 2, 3]:
        raise ImageEncodingError(f"The device's code_map {codes} is not a permutation of 0..3; refusing to guess")
    return codes


def _bwry_codes(capabilities: DeviceCapabilities) -> tuple[int, int, int, int]:
    """The device's code_map when it has one (od-v3.js ``wireMapFromCodeMap``), else identity (§ 11.6).

    Raises:
        ImageEncodingError: The code_map is not a permutation of 0..3.
    """
    return _BWRY_IDENTITY if capabilities.bwry_codes is None else _checked(capabilities.bwry_codes)


def _gray4_codes(capabilities: DeviceCapabilities, panel_ic_type: int | None) -> tuple[int, int, int, int]:
    """The code_map when the 0xB1 sets GRAY4_MAP, else the built-in per-panel table (§ 11.6).

    Raises:
        ImageEncodingError: The code_map is not a permutation of 0..3.
    """
    if capabilities.gray4_codes is None:
        return get_gray4_codes(panel_ic_type)
    return _checked(capabilities.gray4_codes)


# pixels-per-byte for each direct-write color scheme. GRAYSCALE_4 is omitted:
# firmware row-pads its upload, so a non-aligned width is safe there.
_DIRECT_WRITE_PIXELS_PER_BYTE: dict[ColorScheme, int] = {
    ColorScheme.MONO: 8,
    ColorScheme.BWR: 8,
    ColorScheme.BWY: 8,
    ColorScheme.BWRY: 4,
    ColorScheme.BWGBRY: 2,
    ColorScheme.SEVEN_COLOR: 2,
    ColorScheme.GRAYSCALE_16: 2,
}


#: The firmware release that fixed C1 and C2 (Firmware #82, #87).
_FIRMWARE_UPLOAD_FIXES: Final = (2, 10)


def _warn_firmware_upload_limitations(color_scheme: ColorScheme, width: int, firmware: FirmwareVersion | None) -> None:
    """Warn about device-firmware upload bugs that firmware before 2.10 has.

    - BWR/BWY direct write drops the red/yellow plane (C1, fixed in 2.10).
    - Widths not aligned to the scheme's byte boundary are truncated because the
      firmware sizes the upload from the raw pixel count (C2, fixed in 2.10).
      GRAYSCALE_4 is exempt because firmware row-pads it.

    Says nothing when the firmware is unknown or 2.10 and later, firmware 3.x included.
    """
    if firmware is None or (firmware["major"], firmware["minor"]) >= _FIRMWARE_UPLOAD_FIXES:
        return
    if color_scheme in (ColorScheme.BWR, ColorScheme.BWY):
        _LOGGER.warning(
            "Color scheme %s (BWR/BWY direct write) is not reliably supported by firmware "
            "before 2.10: it stores only one plane, so the red/yellow layer is discarded and "
            "the black/white layer renders over stale color RAM. Update the firmware.",
            color_scheme.name,
        )

    ppb = _DIRECT_WRITE_PIXELS_PER_BYTE.get(color_scheme)
    if ppb is not None and width % ppb != 0:
        _LOGGER.warning(
            "Panel width %d is not a multiple of %d for color scheme %s; firmware before 2.10 "
            "sizes the upload from the raw pixel count and will truncate the last rows on "
            "the device. A byte-aligned width or a firmware update avoids this.",
            width,
            ppb,
            color_scheme.name,
        )


def _resolve_dbs(dbs: DbsParams | bool | None, display: DisplayConfig | None) -> DbsParams | None:
    """Turn the caller's ``dbs`` argument into DBS parameters for ``dither_image``.

    ``True`` fills in the panel's real pixel density from its physical size, so
    the eye model matches the hardware; explicit ``DbsParams`` are used as-is.
    """
    if dbs is None or dbs is False:
        return None
    if dbs is True:
        ppi = display.ppi if display is not None else None
        return DbsParams(ppi=ppi) if ppi is not None else DbsParams()
    return dbs


def _fit_for_display(
    image: Image.Image, capabilities: DeviceCapabilities, rotate: Rotation, fit: FitMode
) -> Image.Image:
    """Normalise, rotate and fit a source image to the display, as every upload does."""
    target_size = (capabilities.width, capabilities.height)
    base = _capabilities_rotation(capabilities.rotation)
    effective = Rotation((base.value + rotate.value) % 360)
    image = _rotate_source_image(normalize_source_image(image), effective)
    if image.size != target_size:
        _LOGGER.info(
            "Fitting image %dx%d -> %dx%d (mode: %s)",
            image.width,
            image.height,
            capabilities.width,
            capabilities.height,
            fit.name,
        )
        image = fit_image(image, target_size, fit)
    return image


def prepare_image(
    image: Image.Image,
    config: GlobalConfig | None = None,
    capabilities: DeviceCapabilities | None = None,
    use_measured_palettes: bool = True,
    panel_ic_type: int | None = None,
    dither_mode: DitherMode = DitherMode.BURKES,
    compress: bool = True,
    serpentine: bool = True,
    exposure: float = 1.0,
    saturation: float = 1.0,
    shadows: float = 0.0,
    highlights: float = 0.0,
    tone: float = 0.0,
    gamut: float = 0.0,
    fit: FitMode = FitMode.CONTAIN,
    rotate: Rotation = Rotation.ROTATE_0,
    dbs: DbsParams | bool | None = None,
    palette: Palette | None = None,
) -> tuple[bytes, bytes | None, Image.Image]:
    """Prepare image for display without requiring a BLE connection.

    Standalone function that processes an image (rotate, fit, dither, encode)
    using only the device configuration. No device instance or BLE connection
    needed. Transparency in the source is resolved to white, and an embedded
    colour profile other than sRGB is converted to sRGB first.

    Args:
        image: PIL Image to prepare
        config: Device configuration (GlobalConfig from interrogation)
        capabilities: Optional explicit capabilities. If None, extracted
            from config.
        use_measured_palettes: Use measured color palettes when available
        panel_ic_type: Panel IC type for palette lookup. If None, extracted
            from config.
        dither_mode: Dithering algorithm to use (default: BURKES)
        compress: Whether to compress the image data (default: True)
        serpentine: Alternate scan direction each row to reduce artifacts (default: True)
        exposure: Exposure multiplier, >1.0 brightens (default: 1.0)
        saturation: Saturation multiplier, >1.0 boosts (default: 1.0)
        shadows: Shadow lift in [0.0, 1.0] (default: 0.0)
        highlights: Highlight rolloff in [0.0, 1.0] (default: 0.0)
        tone: Black-point lift, 0.0–1.0 (default: 0.0)
        gamut: Gamut compression, 0.0–1.0 (default: 0.0)
        fit: How to map the image to display dimensions (default: CONTAIN)
        rotate: Source image rotation enum (0/90/180/270)
        dbs: Direct Binary Search refinement after dithering — ``None``/``False``
            = off (default), ``True`` = on with the panel's pixel density taken
            from its physical size, or explicit ``DbsParams``. Slow: seconds on
            a full panel.
        palette: The palette to dither to, entry i encoded as the scheme's colour i. ``None``
            (default) = the panel's measured palette or the scheme's ideal one, by
            ``use_measured_palettes``.

    Returns:
        Tuple of (uncompressed_data, compressed_data or None, processed_image). The data is laid
        out by the display's frame layout (``capabilities.frame_layout``), so its size is the
        laid-out frame size.

    Raises:
        RuntimeError: If config has no display information
        FrameLayoutError: A frame layout the scheme cannot take
        ValueError: If ``dither_mode`` is unknown, or ``tone``/``gamut`` is outside 0.0–1.0
        TypeError: If ``tone`` or ``gamut`` is not a number (e.g. the 6.x ``"auto"``)
    """
    if capabilities is None:
        if config is None:
            raise RuntimeError("Config has no display information")
        capabilities = _capabilities_from_config(config)

    if panel_ic_type is None and config is not None and config.displays:
        panel_ic_type = config.displays[0].panel_ic_type

    # Scheme 8 (2.x, Firmware_Unified 3.0/3.1) packs as BWGBRY in two halves.
    scheme, layout = normalize_split_scheme(capabilities.color_scheme, capabilities.frame_layout)
    color_scheme = ColorScheme(scheme)
    # Refuse a layout before the (slow) dither, not after it.
    scheme_geometry(layout, color_scheme, capabilities.width, capabilities.height)
    image = _fit_for_display(image, capabilities, rotate, fit)

    # PANELS_4GRAY is 2.x's list of panels whose display can be set to 4-gray. A drive mode that
    # renders 4-gray on another panel (Firmware_Unified's gray4 on 0x003B) is the config's own
    # declaration, so only a 4-gray scheme that is the display's is checked against it.
    display_scheme = config.displays[0].color_scheme if config is not None and config.displays else None
    if (
        color_scheme == ColorScheme.GRAYSCALE_4
        and panel_ic_type is not None
        and panel_ic_type not in PANELS_4GRAY
        and display_scheme in (None, ColorScheme.GRAYSCALE_4)
    ):
        _LOGGER.warning(
            "Panel IC 0x%04x is not a known 4-gray panel. GRAYSCALE_4 encoding may not display correctly.",
            panel_ic_type,
        )

    display_cfg = config.displays[0] if config is not None and config.displays else None
    if palette is None:
        palette = get_palette_for_display(
            panel_ic_type,
            color_scheme,
            use_measured_palettes,
            size_mm=(display_cfg.active_width_mm, display_cfg.active_height_mm) if display_cfg is not None else None,
        )
    dithered = dither_image(
        image,
        palette,
        DitherOptions(
            mode=dither_mode,
            serpentine=serpentine,
            exposure=exposure,
            saturation=saturation,
            shadows=shadows,
            highlights=highlights,
            tone=tone,
            gamut=gamut,
            dbs=_resolve_dbs(dbs, display_cfg),
        ),
    )

    # Encode to device format
    if color_scheme in (ColorScheme.BWR, ColorScheme.BWY):
        plane1, plane2 = encode_bitplanes(dithered, color_scheme, layout)
        image_data = plane1 + plane2
    elif color_scheme == ColorScheme.GRAYSCALE_4:
        # Two pre-split 1-bit planes concatenated; firmware streams the halves to PLANE_0/PLANE_1.
        image_data = b"".join(encode_gray4_bitplanes(dithered, _gray4_codes(capabilities, panel_ic_type), layout))
    elif color_scheme == ColorScheme.BWRY:
        image_data = encode_2bpp(dithered, codes=_bwry_codes(capabilities), layout=layout)
    else:
        image_data = encode_image(dithered, color_scheme, layout)

    # Optionally compress
    compressed_data = None
    if compress:
        # Current firmware compiles uzlib with a 9-bit window and hard-rejects any
        # zlib header advertising more, so always compress with a 9-bit window
        # regardless of transmission_modes: a 9-bit stream decodes fine on any firmware whose
        # window is >= 9 (the firmware check is <=).
        compressed_data = compress_image_data(image_data, level=6, window_bits=FIRMWARE_ZLIB_WINDOW_BITS)

    return image_data, compressed_data, dithered


def preview_image(
    processed: Image.Image,
    config: GlobalConfig | None = None,
    capabilities: DeviceCapabilities | None = None,
    rotate: Rotation = Rotation.ROTATE_0,
) -> Image.Image:
    """Turn ``prepare_image``'s processed image into an RGB preview facing like the source.

    The processed image is in the panel's native orientation, rotated by the display's
    rotation plus ``rotate``; this undoes that rotation. Its colours are each palette
    entry's appearance, so the preview shows what the panel shows. Pass the same
    ``config``/``capabilities`` and ``rotate`` given to ``prepare_image``.

    Raises:
        RuntimeError: If config has no display information
    """
    if capabilities is None:
        if config is None:
            raise RuntimeError("Config has no display information")
        capabilities = _capabilities_from_config(config)
    effective = (_capabilities_rotation(capabilities.rotation).value + rotate.value) % 360
    return _rotate_source_image(processed.convert("RGB"), Rotation((360 - effective) % 360))


def _prepare_single_pass(  # pylint: disable=too-many-arguments
    image: Image.Image,
    config: GlobalConfig,
    mode: DisplayMode,
    calibration: DisplayCalibration | None,
    *,
    use_measured_palettes: bool,
    dither_mode: DitherMode,
    serpentine: bool,
    exposure: float,
    saturation: float,
    fit: FitMode,
    rotate: Rotation,
) -> tuple[bytes, Image.Image]:
    """A single-pass mode's frame: packed at the mode's scheme, dithered to its 0xB0 when that fits."""
    scheme = config.displays[0].color_scheme if mode.color_scheme == COLOR_SCHEME_INHERIT else mode.color_scheme
    try:
        color_scheme = ColorScheme.from_value(scheme)
    except ValueError as err:
        raise ImageEncodingError(f"Drive mode '{mode.name}' renders scheme {scheme}, which cannot be encoded") from err
    capabilities = dataclasses.replace(_capabilities_from_config(config), color_scheme=color_scheme)
    palette = None
    if use_measured_palettes and calibration is not None:
        palette = single_pass_palette(calibration, color_scheme)
    data, _, preview = prepare_image(
        image,
        config=config,
        capabilities=capabilities,
        use_measured_palettes=use_measured_palettes,
        dither_mode=dither_mode,
        compress=False,
        serpentine=serpentine,
        exposure=exposure,
        saturation=saturation,
        fit=fit,
        rotate=rotate,
        palette=palette,
    )
    return data, preview


def prepare_multipass(  # pylint: disable=too-many-arguments
    image: Image.Image,
    config: GlobalConfig,
    mode: DisplayMode,
    *,
    use_measured_palettes: bool = True,
    dither_mode: DitherMode = DitherMode.BURKES,
    serpentine: bool = True,
    exposure: float = 1.0,
    saturation: float = 1.0,
    fit: FitMode = FitMode.CONTAIN,
    rotate: Rotation = Rotation.ROTATE_0,
) -> tuple[bytes, Image.Image]:
    """Encode an image for a named drive mode: rotate -> fit -> dither -> one frame per pass. No I/O.

    A multi-pass mode is dithered against its calibration palette (0xB0) and encoded pass by pass
    (``encoding.multipass``). A single-pass mode is the normal frame (``prepare_image``) of its own
    scheme, or of the display's when it inherits, so a 1-bit display can also run 16-gray modes.
    With ``use_measured_palettes`` it dithers to the mode's own 0xB0 palette when that palette's
    entries are exactly the frame's codes in order (``encoding.multipass.single_pass_palette``).

    Returns:
        The uncompressed frames, concatenated, and the dithered preview. Each pass frame is laid
        out by the display's frame layout before the frames are concatenated.

    A multi-pass mode's pass frames are packed at the mode's scheme, or the display's when it
    inherits. Two kinds are defined: BWRY16 (scheme 10) with 2-bit codes in 2 bpp frames, and
    Spectra 6 (a BWGBRY display) with 3-bit codes in the display's own 4 bpp frames.

    Raises:
        FrameLayoutError: A frame layout the frames cannot take.
        ImageEncodingError: A multi-pass mode without a 0xB0 calibration packet, with cal_flags
            this library does not know, or whose scheme and code width are not one of the two
            kinds above; or a single-pass mode whose scheme is not a known one.
    """
    calibration = next(
        (
            c
            for c in config.display_calibrations
            if c.mode_index == mode.mode_index and c.instance_number == mode.instance_number
        ),
        None,
    )
    if mode.passes <= 1:
        return _prepare_single_pass(
            image,
            config,
            mode,
            calibration,
            use_measured_palettes=use_measured_palettes,
            dither_mode=dither_mode,
            serpentine=serpentine,
            exposure=exposure,
            saturation=saturation,
            fit=fit,
            rotate=rotate,
        )
    if calibration is None:
        raise ImageEncodingError(
            f"Drive mode '{mode.name}' has {mode.passes} passes but the config has no 0xB0 calibration "
            "packet for it, so its colours are unknown"
        )
    capabilities = _capabilities_from_config(config)
    bits, layout, white = _multipass_frame(mode, calibration, capabilities)
    resolve_layout(layout, bits, capabilities.width, capabilities.height)
    image = _fit_for_display(image, capabilities, rotate, fit)
    dithered = dither_image(
        image,
        mode_palette(calibration),
        DitherOptions(mode=dither_mode, serpentine=serpentine, exposure=exposure, saturation=saturation),
    )
    frames = encode_multipass(np.asarray(dithered), calibration, mode.passes, bits=bits, layout=layout, white=white)
    return frames, dithered


def _multipass_frame(
    mode: DisplayMode, calibration: DisplayCalibration, capabilities: DeviceCapabilities
) -> tuple[int, FrameLayout, int]:
    """Bits per pixel, frame layout and edge white of a multi-pass mode's pass frames.

    Raises:
        ImageEncodingError: Unknown cal_flags, or a scheme and code width that are not BWRY16 with
            2-bit codes or a BWGBRY display with 3-bit codes.
    """
    code_bits = calibration.code_bits
    if code_bits is None:
        raise ImageEncodingError(
            f"Drive mode '{mode.name}' has a calibration with cal_flags 0x{calibration.flags:02x}, "
            "which this library does not know; its palette must not be used"
        )
    inherits = mode.color_scheme == COLOR_SCHEME_INHERIT
    frame_scheme = int(capabilities.color_scheme) if inherits else mode.color_scheme
    # Scheme 8 (BWGBRY_SPLIT, firmware 3.0/3.1) packs as BWGBRY with frame_split HALVES.
    scheme, layout = normalize_split_scheme(frame_scheme, capabilities.frame_layout)
    if scheme == SCHEME_BWRY16 and code_bits == 2:
        # Columns past the panel's edge get the BWRY white of the panel's code_map.
        return 2, layout, _bwry_codes(capabilities)[1]
    if scheme == ColorScheme.BWGBRY and code_bits == 3:
        return 4, layout, 1  # BWGBRY white
    raise ImageEncodingError(
        f"Drive mode '{mode.name}' has {mode.passes} passes with {code_bits}-bit codes and frames of scheme "
        f"{frame_scheme}; only BWRY16 (scheme {SCHEME_BWRY16}) with 2-bit codes and a Spectra 6 (BWGBRY) "
        "display with 3-bit codes can be encoded"
    )


@dataclasses.dataclass(frozen=True)
class DriveModeImage:
    """An image encoded for one drive mode, ready for ``DisplayView.show_prepared``.

    Attributes:
        mode: The drive mode the frames are encoded for, as the config declared it.
        frames: The uncompressed frames, one per pass, concatenated.
        processed: The dithered image in the panel's orientation; ``preview_image`` turns it into
            a preview, given the same config and ``rotate``.
    """

    mode: DisplayMode
    frames: bytes
    processed: Image.Image


def prepare_drive_mode(  # pylint: disable=too-many-arguments
    image: Image.Image,
    config: GlobalConfig,
    mode: str,
    *,
    use_measured_palettes: bool = True,
    dither_mode: DitherMode = DitherMode.BURKES,
    serpentine: bool = True,
    exposure: float = 1.0,
    saturation: float = 1.0,
    fit: FitMode = FitMode.CONTAIN,
    rotate: Rotation = Rotation.ROTATE_0,
) -> DriveModeImage:
    """Encode an image for the drive mode ``config`` declares as ``mode`` (case-insensitive). No I/O.

    The encoding half of ``DisplayView.show(mode=...)``, for a caller that encodes once and sends
    later, or on another thread: ``DisplayView.show_prepared`` sends the result. See
    ``prepare_multipass`` for how each kind of mode is encoded.

    Raises:
        ValueError: ``mode`` is "fast" or "partial", or a name the config does not declare.
        FrameLayoutError: A frame layout the frames cannot take.
        ImageEncodingError: A mode whose frames cannot be encoded (see ``prepare_multipass``).
    """
    drive_mode = find_drive_mode(config, mode)
    frames, processed = prepare_multipass(
        image,
        config,
        drive_mode,
        use_measured_palettes=use_measured_palettes,
        dither_mode=dither_mode,
        serpentine=serpentine,
        exposure=exposure,
        saturation=saturation,
        fit=fit,
        rotate=rotate,
    )
    return DriveModeImage(drive_mode, frames, processed)


class _ImagePreparation:  # pylint: disable=too-few-public-methods
    """Prepare an image using the device's current capabilities and configuration."""

    if TYPE_CHECKING:
        _capabilities: DeviceCapabilities | None
        _config: GlobalConfig | None
        _fw_version: FirmwareVersion | None
        _use_measured_palettes: bool

        @property
        def _third_party(self) -> bool: ...

    def _ensure_capabilities(self) -> DeviceCapabilities:
        """Ensure device capabilities are available.

        Returns:
            DeviceCapabilities instance

        Raises:
            RuntimeError: If device not interrogated/configured
        """
        if not self._capabilities:
            raise RuntimeError("Device capabilities unknown - interrogate first or provide config/capabilities")
        return self._capabilities

    def _prepare_image(
        self,
        image: Image.Image,
        dither_mode: DitherMode,
        compress: bool,
        serpentine: bool = True,
        exposure: float = 1.0,
        saturation: float = 1.0,
        shadows: float = 0.0,
        highlights: float = 0.0,
        tone: float = 0.0,
        gamut: float = 0.0,
        fit: FitMode = FitMode.CONTAIN,
        rotate: Rotation = Rotation.ROTATE_0,
        dbs: DbsParams | bool | None = None,
    ) -> tuple[bytes, bytes | None, Image.Image]:
        """Prepare image for upload. Internal wrapper for the module-level prepare_image()."""
        capabilities = self._ensure_capabilities()
        # A third-party display's 0x0043 is its own version: the 2.x upload bugs say nothing about it.
        firmware = None if self._third_party else self._fw_version
        _warn_firmware_upload_limitations(capabilities.color_scheme, capabilities.width, firmware)
        return prepare_image(
            image,
            config=self._config,
            capabilities=capabilities,
            use_measured_palettes=self._use_measured_palettes,
            dither_mode=dither_mode,
            compress=compress,
            serpentine=serpentine,
            exposure=exposure,
            saturation=saturation,
            shadows=shadows,
            highlights=highlights,
            tone=tone,
            gamut=gamut,
            fit=fit,
            rotate=rotate,
            dbs=dbs,
        )
