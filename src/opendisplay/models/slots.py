"""Image slot store metadata."""

from dataclasses import dataclass
from enum import IntEnum


class FlashSlotState(IntEnum):
    """Slot states defined by the wire protocol. Only VALID is displayable."""

    FREE = 0xFF
    WRITING = 0xFE
    VALID = 0xFC
    BAD = 0x00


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
