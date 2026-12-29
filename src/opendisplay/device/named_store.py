"""Planning and verification for stored multi-pass playback."""

from __future__ import annotations

import logging
import zlib
from dataclasses import dataclass
from functools import partial

from PIL import Image

from ..encoding.compression import FIRMWARE_ZLIB_WINDOW_BITS, compress_image_data, zlib_window_bits
from ..encoding.layout import frame_size
from ..encoding.multipass import SCHEME_BWRY16
from ..exceptions import (
    ConfigParseError,
    FrameLayoutError,
    ImageEncodingError,
    ProtocolError,
)
from ..models.config import DisplayConfig, GlobalConfig
from ..models.enums import ColorScheme
from ..models.firmware_form import honours_frame_layout
from ..models.ident import DeviceIdent, FirmwareTarget
from ..models.panel_drive import (
    LUT_SLOT_ID_MASK,
    LUT_SLOT_NONE,
    PACKET_TYPE_DISPLAY_ALT,
    PACKET_TYPE_DISPLAY_CANDIDATE,
    PACKET_TYPE_DISPLAY_LUT,
    PACKET_TYPE_DISPLAY_MODE,
    PACKET_TYPE_DISPLAY_PANEL,
    DisplayMode,
    DriveModeFlags,
)
from ..models.profile import find_drive_mode
from ..models.slots import (
    FlashSlotAvailability,
    FlashSlotDetail,
    FlashSlotRole,
    FlashSlotState,
    FlashTemperatureSource,
)
from ..models.stores import StoreBackend, StoreInfo
from ..protocol.config_crc import config_crc_matches
from ..protocol.config_parser import iter_config_packets, parse_config_response
from .drive_write import mode_scheme
from .imaging import _bwry_codes, _capabilities_from_config, _gray4_codes

_LOGGER = logging.getLogger(__name__)
NAMED_STORE_ACK_TIMEOUT = 90.0
NAMED_STORE_COMMIT_TIMEOUT = 130.0


@dataclass(frozen=True)
class NamedStoreResult:
    """Device-confirmed stored metadata and the corresponding processed image."""

    detail: FlashSlotDetail
    processed: Image.Image


@dataclass(frozen=True)
class NamedStoreIdentity:
    """Expected metadata for reconciling an attempt whose completion is unknown."""

    slot: int
    mode: int
    passes: int
    scheme: int
    digest: int
    store_id: int | None = None

    def matches(self, detail: FlashSlotDetail) -> bool:
        """Check occupant metadata. A match alone cannot confirm the attempt."""
        return (
            detail.state == FlashSlotState.VALID
            and detail.role == FlashSlotRole.HEAD
            and detail.index == detail.head == self.slot
            and (detail.mode, detail.passes, detail.scheme, detail.digest)
            == (self.mode, self.passes, self.scheme, self.digest)
            and detail.availability
            in (
                FlashSlotAvailability.ELIGIBLE,
                FlashSlotAvailability.OUTSIDE_WINDOW,
                FlashSlotAvailability.SAMPLE_UNKNOWN,
                FlashSlotAvailability.IDENTIFICATION,
                FlashSlotAvailability.INSUFFICIENT_MEMORY,
            )
        )


class NamedStoreVerificationError(ProtocolError):
    """The device confirmed commit, but the host could not verify the metadata."""

    def __init__(self, message: str, expected: NamedStoreIdentity, *, detail: FlashSlotDetail | None = None) -> None:
        self.expected = expected
        self.slot = expected.slot
        self.detail = detail
        super().__init__(f"Device confirmed commit at slot {expected.slot}; host verification {message}")


@dataclass(frozen=True)
class NamedStorePlan:
    """The replay mode, wire scheme and full frame size from the installed config."""

    mode: DisplayMode
    scheme: int
    total: int
    compress: bool

    @classmethod
    def from_config(
        cls,
        config: GlobalConfig,
        ident: DeviceIdent,
        info: StoreInfo,
        name: str,
        *,
        compress: bool,
        allow_experimental: bool,
    ) -> NamedStorePlan:
        """Reject unsupported modes and sizes before rendering for the selected store."""
        mode = find_drive_mode(config, name)
        plan = cls.from_mode(config, ident, mode, compress=compress, allow_experimental=allow_experimental)
        if info.backend == StoreBackend.RAW:
            header = 256 if ident.fw_target == FirmwareTarget.NRF52840 else 32
            if plan.total // mode.passes > info.stride_bytes - header:
                raise ImageEncodingError("One pass exceeds the raw store slot payload size")
        return plan

    @classmethod
    def from_mode(
        cls,
        config: GlobalConfig,
        ident: DeviceIdent,
        mode: DisplayMode,
        *,
        compress: bool,
        allow_experimental: bool,
    ) -> NamedStorePlan:
        """Validate the installed mode and calculate the complete wire payload size."""
        display = config.displays[0]
        if not 1 <= mode.mode_index <= 255 or not 2 <= mode.passes <= 8:
            raise ValueError("Multi-pass image storage requires a nonzero drive mode with 2 to 8 passes")
        if not mode.sequence or ident.builtin_driver:
            raise ValueError("Multi-pass image storage requires a sequence-driven mode")
        if (ext := mode.ext) is not None:
            if ext.flags & DriveModeFlags.FAST or ext.budget_cost or ext.scrub_before is not None:
                raise ValueError("Multi-pass image storage requires a mode that can replay independently")
            if ext.experimental:
                if not allow_experimental:
                    raise ValueError(f"Drive mode '{mode.name}' is experimental; pass allow_experimental=True")
                _LOGGER.warning("Storing an experimental drive mode '%s'", mode.name)
        if mode.temp_policy not in (0, 1, 2) or mode.temp_min_c > mode.temp_max_c:
            raise ValueError(f"Invalid temperature policy or window in mode '{mode.name}'")
        if display.frame_layout.reorders and not honours_frame_layout(None, ident):
            raise FrameLayoutError("The device does not advertise support for this frame layout")
        scheme = mode_scheme(mode, display)
        if scheme == ColorScheme.BWGBRY_SPLIT:
            raise FrameLayoutError(f"Multi-pass image storage cannot use scheme {scheme}")
        # BWRY16's multi-pass color codes are packed as ordinary 2-bit BWRY on each pass.
        packed_scheme = ColorScheme.BWRY if scheme == SCHEME_BWRY16 else scheme
        size = frame_size(display.frame_layout, packed_scheme, display.pixel_width, display.pixel_height)
        total = mode.passes * size
        if size <= 0 or total > 0xFFFFFFFF:
            raise ImageEncodingError("Multi-pass image exceeds the wire size limit")
        return cls(mode, scheme, total, compress and display.supports_streaming_decompression)

    def warn_temperature(self, detail: FlashSlotDetail) -> None:
        """Explain playback restrictions before writing without gating uploads on temperature."""
        mode = self.mode
        if mode.temp_policy and (mode.temp_min_c, mode.temp_max_c) != (0, 0):
            if detail.temperature_source != FlashTemperatureSource.FRESH:
                _LOGGER.warning(
                    "Mode '%s' has a restrictive temperature window and no fresh drive temperature. "
                    "The image can be stored. Playback waits for a usable reading inside its qualified range.",
                    mode.name,
                )


def parse_named_store_config(raw_config: bytes, uid: bytes | None = None) -> GlobalConfig:
    """Require a complete stored configuration before planning a named write.

    ``uid`` is the display's, needed to check the CRC of a claimed display's config.
    """
    config = parse_config_response(raw_config)
    packets = raw_config[3:-2]
    if (
        not config_crc_matches(raw_config, uid)
        or config.unparsed_tail
        or sum(len(packet) for _, packet in iter_config_packets(packets)) != len(packets)
    ):
        raise ConfigParseError("Multi-pass image storage requires a complete stored config with valid CRC")
    return config


@dataclass(frozen=True)
class NamedStorePayload:
    """All inputs to START and DATA, rendered and checked before WRITE_START."""

    data: bytes
    digest: int
    processed: Image.Image

    @classmethod
    def render(
        cls,
        render: partial[tuple[bytes, Image.Image]],
        image: Image.Image,
        config: GlobalConfig,
        plan: NamedStorePlan,
    ) -> NamedStorePayload:
        """Render and validate a single optional zlib stream for the exact output."""
        frames, processed = render(image, config, plan.mode)
        if len(frames) != plan.total:
            raise ImageEncodingError(f"Multi-pass renderer returned {len(frames)} bytes, expected {plan.total}")
        digest = zlib.crc32(frames)
        if not plan.compress:
            return cls(frames, digest, processed)
        compressed = compress_image_data(frames, window_bits=FIRMWARE_ZLIB_WINDOW_BITS)
        window = zlib_window_bits(compressed)
        if window is None or window > FIRMWARE_ZLIB_WINDOW_BITS:
            raise ImageEncodingError("Multi-pass image compression returned an invalid or oversized zlib window")
        inflater = zlib.decompressobj(wbits=FIRMWARE_ZLIB_WINDOW_BITS)
        try:
            decoded = inflater.decompress(compressed, plan.total + 1)
        except zlib.error as err:
            raise ImageEncodingError("Multi-pass image compression returned an invalid zlib stream") from err
        if not inflater.eof or inflater.unused_data or decoded != frames:
            raise ImageEncodingError("Multi-pass image compression did not encode exactly the rendered bytes")
        return cls(compressed, digest, processed)


def _installed_map(display: DisplayConfig, config: GlobalConfig) -> tuple[int, ...] | None:
    capabilities = _capabilities_from_config(config)
    if display.color_scheme == ColorScheme.BWRY:
        return _bwry_codes(capabilities)
    if display.color_scheme == ColorScheme.GRAYSCALE_4:
        return _gray4_codes(capabilities, display.panel_ic_type)
    return None


def _image_store_identity(config: GlobalConfig) -> tuple[object, ...]:
    """Configuration fields that can change which store or base layout is used."""
    display = config.displays[0]
    return (
        display.instance_number,
        display.pixel_width,
        display.pixel_height,
        display.color_scheme,
        display.frame_layout,
        _installed_map(display, config),
        config.flash_configs,
    )


def store_identity_changes(old: GlobalConfig, new: GlobalConfig | None) -> bool:
    """Check for store-wide effects, treating incomplete evidence as uncertain."""
    try:
        return (
            new is None
            or bool(old.unparsed_tail or new.unparsed_tail)
            or (_image_store_identity(old) != _image_store_identity(new))
        )
    except (IndexError, ValueError, ImageEncodingError):
        return True


def replay_config_evidence(config: GlobalConfig, mode: int) -> tuple[object, ...] | None:
    """Collect raw binding evidence and only the default records covered by this mode's K."""
    if not config.displays or config.unparsed_tail:
        return None
    display = config.displays[0]
    records = [p for p in config.length_prefixed_packets if p.body[:1] == bytes([display.instance_number])]
    panel = next((p.body for p in records if p.packet_type == PACKET_TYPE_DISPLAY_PANEL), None)
    mode_body = next(
        (p.body for p in records if p.packet_type == PACKET_TYPE_DISPLAY_MODE and p.body[1:2] == bytes([mode])),
        None,
    )
    if panel is None or mode_body is None:
        return None
    try:
        decoded = DisplayMode.from_body(mode_body)
    except ValueError:
        return None
    lut_ids = {slot & LUT_SLOT_ID_MASK for slot in decoded.lut_slots if slot != LUT_SLOT_NONE}
    luts: dict[int, bytes] = {}
    for packet in records:
        if packet.packet_type == PACKET_TYPE_DISPLAY_LUT and len(packet.body) >= 2:
            slot = packet.body[1] & LUT_SLOT_ID_MASK
            if slot in lut_ids:
                luts.setdefault(slot, packet.body)
    if luts.keys() != lut_ids:
        return None
    alternate = tuple(
        (p.packet_type, p.body)
        for p in records
        if p.packet_type in (PACKET_TYPE_DISPLAY_CANDIDATE, PACKET_TYPE_DISPLAY_ALT)
    )
    return display.panel_ic_type, panel, mode_body, luts, alternate
