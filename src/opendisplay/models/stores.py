"""Metadata and identifiers for qualified image stores."""

from dataclasses import dataclass
from enum import IntEnum, IntFlag
from functools import cached_property

PACKET_TYPE_STORE_BINDINGS = 0xB6
_STORE_ID_END = 0xFF
STORE_BINDING_SIZE = 8
SLIDESHOW_SOURCE_MAX = 8
ZERO_STORE_BINDING = bytes(STORE_BINDING_SIZE)


class StoreCommand(IntEnum):
    """Subcommands of CMD_STORE (0x0058)."""

    LIST = 0x01
    INFO = 0x02
    SLOT_LIST = 0x03
    SLOT_DETAIL = 0x04
    ADOPT = 0x05
    INITIALIZE_PREPARE = 0x06
    INITIALIZE_CONFIRM = 0x07
    WRITE_START = 0x08
    DISPLAY = 0x09
    ERASE = 0x0A
    ERASE_ALL = 0x0B
    RESET_REPORT = 0x0C
    RESET_RETRY = 0x0D
    RETIRE = 0x0E
    SLIDESHOW_INFO = 0x0F
    SLIDESHOW_CONFIG = 0x10


class StoreCapability(IntFlag):
    """Device-wide capabilities published by STORE LIST."""

    RESET_REPORT = 0x0001
    RESET_RETRY = 0x0002
    RETIRE = 0x0004
    SLIDESHOW = 0x0008
    BINDINGS = 0x0010
    ACTION = 0x0020


class SlideshowMode(IntEnum):
    """Selection of the legacy source or an explicit playback order."""

    LEGACY = 0
    ORDERED = 1


@dataclass(frozen=True)
class SlideshowPreference:
    """An owner preference made up of stable store IDs in playback order."""

    mode: SlideshowMode
    ids: tuple[int, ...] = ()

    def __post_init__(self) -> None:
        mode = SlideshowMode(self.mode)
        ids = tuple(self.ids)
        if mode is SlideshowMode.LEGACY and ids:
            raise ValueError("Legacy slideshow mode takes no source IDs")
        if mode is SlideshowMode.ORDERED and not 1 <= len(ids) <= SLIDESHOW_SOURCE_MAX:
            raise ValueError(f"Ordered slideshow mode takes 1 to {SLIDESHOW_SOURCE_MAX} source IDs")
        if any(not isinstance(store_id, int) or not 0 <= store_id < _STORE_ID_END for store_id in ids):
            raise ValueError("Slideshow source IDs must be integers between 0 and 254")
        if len(set(ids)) != len(ids):
            raise ValueError("Slideshow source IDs must be distinct")
        object.__setattr__(self, "mode", mode)
        object.__setattr__(self, "ids", ids)


class StoreFlag(IntFlag):
    """Per-store flags published by STORE INFO."""

    LEGACY = 0x0001
    SLOT_LIST = 0x0002
    SLOT_DETAIL = 0x0004
    ADOPT = 0x0008
    INITIALIZE = 0x0010
    WRITE_DIRECT = 0x0020
    WRITE_PIPE = 0x0040
    WRITE_NAMED = 0x0080
    DISPLAY = 0x0100
    ERASE = 0x0200
    ERASE_ALL = 0x0400
    ADOPTED = 0x0800


class StoreBackend(IntEnum):
    """Qualified-store backend values."""

    RAW = 0x01
    SD = 0x02


class StoreLocation(IntEnum):
    """Configured physical endpoint."""

    UNKNOWN = 0x00
    INTERNAL = 0x01
    MODULE = 0x02
    CARRIER = 0x03
    REMOVABLE = 0x04


class StoreState(IntEnum):
    """Read-only evaluation of the current medium and layout."""

    ABSENT = 0x00
    BLANK = 0x01
    FOREIGN = 0x02
    INCOMPATIBLE = 0x03
    AVAILABLE = 0x04
    READ_ONLY = 0x05
    QUARANTINED = 0x06
    UNKNOWN = 0x07


class StoreGuard(IntEnum):
    """Destination guard for qualified WRITE_START."""

    EMPTY = 0x00
    EXACT = 0x01
    RESTART = 0x02


class StoreResetFlag(IntFlag):
    """State of the durable factory-reset report."""

    INCOMPLETE = 0x01
    IN_PROGRESS = 0x02


class StoreResetOutcome(IntEnum):
    """Durably recorded factory-reset outcome for one inventoried medium."""

    VERIFIED = 0x00
    PENDING = 0x01
    ABSENT = 0x02
    UNPROVEN = 0x03
    IO = 0x04
    METADATA = 0x05
    RETIRED_UNSANITIZED = 0x06
    VERIFIED_AFTER_INCOMPLETE = 0x07


@dataclass(frozen=True)
class StoreRef:
    """Connection-bound reference to evaluated media at a configured store ID."""

    id: int
    binding: bytes

    def __post_init__(self) -> None:
        if not 0 <= self.id < _STORE_ID_END:
            raise ValueError("Store ID must be between 0 and 254")
        if (
            not isinstance(self.binding, bytes)
            or len(self.binding) != STORE_BINDING_SIZE
            or self.binding == ZERO_STORE_BINDING
        ):
            raise ValueError("Store binding must be a nonzero eight-byte value")


@dataclass(frozen=True)
class SlideshowCursor:
    """A qualified slot accepted for playback, which may still be pending."""

    ref: StoreRef
    slot: int


@dataclass(frozen=True)
class SlideshowGlass:
    """The qualified image the device reports having drawn completely."""

    ref: StoreRef
    slot: int
    digest: int
    fingerprint: int


@dataclass(frozen=True)
class SlideshowStatus:
    """The persisted preference and independently known cursor and glass identities."""

    preference: SlideshowPreference
    cursor: SlideshowCursor | None = None
    glass: SlideshowGlass | None = None


@dataclass(frozen=True)
class StoreInfo:
    """Evaluated store information. Geometry fields are byte counts."""

    id: int
    backend: StoreBackend | int
    location: StoreLocation | int
    state: StoreState | int
    flags: StoreFlag
    slot_count: int
    frame_bytes: int
    stride_bytes: int
    region_bytes: int
    erase_bytes: int
    binding: bytes

    @cached_property
    def ref(self) -> StoreRef | None:
        """Return the current qualified reference when the peer supplies one."""
        if self.binding == ZERO_STORE_BINDING:
            return None
        return StoreRef(self.id, self.binding)

    def supports(self, flag: StoreFlag) -> bool:
        """Check recognized operation flags on an evaluated store."""
        return (
            isinstance(self.backend, StoreBackend)
            and isinstance(self.state, StoreState)
            and flag != 0
            and int(flag) & ~sum(StoreFlag) == 0
            and self.flags & flag == flag
        )


@dataclass(frozen=True)
class StoreListPage:
    """One inventory sample and its continuation cursor (0xFF at end)."""

    capabilities: StoreCapability
    next_start: int
    ids: tuple[int, ...]


@dataclass(frozen=True)
class StoreResetRecord:
    """One durable report entry and its zero-based index in that report."""

    index: int
    id: int
    backend: StoreBackend | int
    outcome: StoreResetOutcome | int


@dataclass(frozen=True)
class StoreResetReportPage:
    """One report page and its continuation cursor (0xFFFF at end)."""

    epoch: int
    flags: StoreResetFlag
    next_start: int
    records: tuple[StoreResetRecord, ...]
