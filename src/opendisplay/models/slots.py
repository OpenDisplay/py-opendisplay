"""Image slot store metadata."""

from dataclasses import dataclass
from enum import IntEnum


class FlashSlotState(IntEnum):
    """Slot states defined by the wire protocol. Only VALID is displayable."""

    FREE = 0xFF
    WRITING = 0xFE
    VALID = 0xFC
    BAD = 0x00
    MEMBER = 0xF8


@dataclass(frozen=True)
class FlashInfo:
    """Store geometry in bytes. Geometry fields are meaningful only when mounted.

    Backend None means raw flash, 1 means SD card, and other bytes are retained.
    """

    mounted: bool
    slot_count: int
    slot_stride: int
    capacity: int
    backend: int | None


@dataclass(frozen=True)
class FlashSlot:
    """One slot. Unknown states retain their wire byte. Only VALID has a digest."""

    index: int
    state: FlashSlotState | int
    digest: int | None


class FlashSlotRole(IntEnum):
    """A detail record's role in a stored image."""

    UNGROUPED = 0
    HEAD = 1
    MEMBER = 2


class FlashTemperatureSource(IntEnum):
    """Usability of the configured sensor sample when reading slot detail."""

    FRESH = 0
    UNKNOWN_OR_STALE = 1
    ABSENT = 2
    RESERVED = 3


class FlashSlotAvailability(IntEnum):
    """Availability of the image at the head index when detail was read."""

    ELIGIBLE = 0
    INVALID = 1
    INCOMPATIBLE = 2
    OUTSIDE_WINDOW = 3
    SAMPLE_UNKNOWN = 4
    IDENTIFICATION = 5
    INSUFFICIENT_MEMORY = 6
    SD_RESERVATION = 7
    READ_ONLY = 8


class FlashStoreStatus(IntEnum):
    """Reason reported by the backend diagnostic."""

    NORMAL = 0
    LEGACY_READ_ONLY = 1
    MAP_ONLY_CHANGE = 2
    IDENTITY_UNCERTAIN = 3
    RECOVERY_BLOCKED = 4
    RESET_INCOMPLETE = 5
    UNAVAILABLE = 6
    NAMED_UNSUPPORTED = 7
    UNKNOWN_VERSION = 8


@dataclass(frozen=True)
class FlashSlotDetail:
    """Indexed metadata and availability snapshot, without scanning the stored image.

    Members carry the head's mode, pass count, scheme and stored CRC values.
    The fingerprint is the device's replay identity. Sensor bounds, when
    present, are inclusive and expressed in signed whole degrees Celsius.
    """

    index: int
    state: FlashSlotState | int
    role: FlashSlotRole
    temperature_source: FlashTemperatureSource
    head: int
    mode: int
    passes: int
    scheme: int
    availability: FlashSlotAvailability
    digest: int
    fingerprint: int
    sensor_min_c: int | None
    sensor_max_c: int | None


@dataclass(frozen=True)
class FlashStoreDiagnostic:
    """Evaluated backend status and its reason-specific argument."""

    status: FlashStoreStatus
    arg: int
