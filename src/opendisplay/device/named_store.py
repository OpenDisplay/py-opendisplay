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
    SlotStoreNotSupportedError,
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
    FlashInfo,
    FlashSlotAvailability,
    FlashSlotDetail,
    FlashSlotRole,
    FlashSlotState,
    FlashStoreDiagnostic,
    FlashStoreStatus,
    FlashTemperatureSource,
)
from ..protocol.config_parser import iter_config_packets, parse_config_response
from ..protocol.config_serializer import calculate_config_crc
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


class NamedStoreUnavailableError(SlotStoreNotSupportedError):
    """Discovery could not establish writable storage for multi-pass images."""

    def __init__(self, message: str, diagnostic: FlashStoreDiagnostic | None = None) -> None:
        self.diagnostic = diagnostic
        super().__init__(message)


@dataclass(frozen=True)
class NamedStoreIdentity:
    """Expected metadata for reconciling an attempt whose completion is unknown."""

    slot: int
    mode: int
    passes: int
    scheme: int
    digest: int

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


class NamedStoreUnconfirmedError(ProtocolError):
    """END was sent and the device's verified completion is unknown."""

    def __init__(self, expected: NamedStoreIdentity) -> None:
        self.expected = expected
        super().__init__(
            f"Multi-pass image storage is unconfirmed at slot {expected.slot}. Rediscover with INFO and indexed detail."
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
        info: FlashInfo,
        name: str,
        *,
        compress: bool,
        allow_experimental: bool,
    ) -> NamedStorePlan:
        """Reject unsupported modes and sizes before rendering for the legacy store."""
        mode = find_drive_mode(config, name)
        plan = cls.from_mode(config, ident, mode, compress=compress, allow_experimental=allow_experimental)
        cls._check_capacity(info, ident, plan.total // mode.passes, plan.total)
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

    @staticmethod
    def _check_capacity(info: FlashInfo, ident: DeviceIdent, size: int, total: int) -> None:
        if info.backend == 1:
            if total + 40 > info.capacity:
                raise ImageEncodingError("Multi-pass image exceeds the SD store capacity")
        else:
            header = 256 if ident.fw_target == FirmwareTarget.NRF52840 else 32
            if size > info.slot_stride - header:
                raise ImageEncodingError("One pass exceeds the raw store slot payload size")

    def warn_temperature(self, detail: FlashSlotDetail) -> None:
        """Explain playback restrictions before arming without gating uploads on temperature."""
        mode = self.mode
        if mode.temp_policy and (mode.temp_min_c, mode.temp_max_c) != (0, 0):
            if detail.temperature_source != FlashTemperatureSource.FRESH:
                _LOGGER.warning(
                    "Mode '%s' has a restrictive temperature window and no fresh drive temperature. "
                    "The image can be stored. Playback waits for a usable reading inside its qualified range.",
                    mode.name,
                )


def parse_named_store_config(raw_config: bytes) -> GlobalConfig:
    """Require a complete stored configuration before planning a named write."""
    config = parse_config_response(raw_config)
    packets = raw_config[3:-2]
    if (
        calculate_config_crc(raw_config[:-2]) != int.from_bytes(raw_config[-2:], "little")
        or config.unparsed_tail
        or sum(len(packet) for _, packet in iter_config_packets(packets)) != len(packets)
    ):
        raise ConfigParseError("Multi-pass image storage requires a complete stored config with valid CRC")
    return config


@dataclass(frozen=True)
class NamedStorePayload:
    """All inputs to START and DATA, rendered and checked before PRELOAD."""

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


def check_replacement(details: list[FlashSlotDetail], info: FlashInfo, plan: NamedStorePlan, *, restart: bool) -> None:
    """Validate the full chosen run, without allocating or authorizing an erase."""
    head = details[0]
    if info.backend == 1:
        if restart:
            if (
                head.role == FlashSlotRole.UNGROUPED
                and head.state == FlashSlotState.BAD
                and head.availability == FlashSlotAvailability.SD_RESERVATION
                and (head.mode, head.passes, head.scheme) == (plan.mode.mode_index, plan.mode.passes, plan.scheme)
            ):
                return
            raise ProtocolError(f"Slot {head.index} has no matching unfinished SD reservation")
        if head.role == FlashSlotRole.UNGROUPED and head.state == FlashSlotState.FREE:
            return
        raise ProtocolError(f"SD slot {head.index} is occupied; an explicit erase is required before replacement")
    reusable = (FlashSlotState.FREE, FlashSlotState.WRITING)
    if all(detail.role == FlashSlotRole.UNGROUPED and detail.state in reusable for detail in details):
        return
    if (
        head.role == FlashSlotRole.HEAD
        and head.passes == plan.mode.passes
        and all(
            item.role == FlashSlotRole.MEMBER
            and (item.head, item.mode, item.passes, item.scheme, item.digest, item.fingerprint)
            == (head.index, head.mode, head.passes, head.scheme, head.digest, head.fingerprint)
            for item in details[1:]
        )
    ):
        return
    blockers = [
        str(item.index) for item in details if item.role == FlashSlotRole.UNGROUPED and item.state == FlashSlotState.BAD
    ]
    if blockers:
        raise ProtocolError(
            f"Ungrouped BAD raw slots block reuse: {', '.join(blockers)}. "
            "Confirm each current occupant before an explicit single-slot erase, then rediscover."
        )
    raise ProtocolError(f"The run at slot {head.index} overlaps occupied slots")


def diagnostic_message(diagnostic: FlashStoreDiagnostic, config: GlobalConfig | None) -> str:
    """Explain the firmware's diagnostic while leaving recovery to an explicit action."""
    status, arg = diagnostic.status, diagnostic.arg
    if status == FlashStoreStatus.MAP_ONLY_CHANGE:
        old_map = tuple((arg >> shift) & 3 for shift in range(0, 8, 2))
        current = _installed_map(config.displays[0], config) if config is not None and config.displays else None
        return f"The store reports a possible saved map 0x{arg:02X} {old_map}; installed map {current or 'unavailable'}"
    if status == FlashStoreStatus.RECOVERY_BLOCKED:
        return {
            1: "Correct the key or media access fault, then rediscover",
            2: "Restore a valid matching config, then rediscover",
            3: "Recovery evidence is corrupt or unresolved; preserve the store for inspection",
            4: "Restore the original flash part, selected store and range",
            5: "The raw layout is damaged or unresolved; preserve it and try a valid matching config",
        }[arg]
    if status == FlashStoreStatus.UNKNOWN_VERSION:
        return f"The raw store has version 0x{arg:02X}; use compatible firmware to access it"
    return {
        FlashStoreStatus.NORMAL: "The store is mounted. Indexed detail could not confirm multi-pass image storage",
        FlashStoreStatus.LEGACY_READ_ONLY: "The installed config has a read-only legacy store map",
        FlashStoreStatus.IDENTITY_UNCERTAIN: "Store identity is incomplete or conflicting. Check the config and media",
        FlashStoreStatus.RESET_INCOMPLETE: "Complete the previously authorized factory reset",
        FlashStoreStatus.UNAVAILABLE: "No usable image store is available",
        FlashStoreStatus.NAMED_UNSUPPORTED: (
            "Multi-pass image storage is unavailable with this medium or firmware build"
        ),
    }[status]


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
