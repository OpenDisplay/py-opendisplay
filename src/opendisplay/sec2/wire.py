"""SEC2 handshake framing and advisory status."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from enum import IntEnum
from typing import Final

from ..exceptions import InvalidResponseError
from .errors import Sec2FragmentError, SecErr

CMD_SEC_STATUS: Final = 0x0054  # plaintext, always allowed
CMD_SEC_CLAIM: Final = 0x0055  # retired
CMD_SEC_AUTH: Final = 0x0056  # BLE
CMD_SEC_KEY: Final = 0x0057  # sealed only, BLE only
CMD_BLE_CLAIM: Final = 0x005A  # direct BLE, before an owner session
CMD_AUTHENTICATE_V1: Final = 0x0050  # the 2.x handshake; 3.0 answers it with a clean refusal
AUTH_STATUS_V2_REQUIRED: Final = 0x05  # 3.0's answer to the 2.x handshake on a claimed device
VERSION: Final = 0x02
FRAG_MAX_MIN: Final = 20
FRAG_MAX_MAX: Final = 244
CLAIM_WHOLE_SIZE: Final = 101
DFLAG_INSTALL: Final = 0x10
CLAIM_CAPABLE: Final = 0x80


class Eligibility(IntEnum):
    """R13 status and START refusal reasons."""

    ELIGIBLE = 0
    CHECKING_STORAGE = 1
    LOCKED = 2
    CLAIMED = 3
    GENERATION_EXHAUSTED = 4
    BUSY = 5
    CONFIGURE = 6
    UNUSABLE = 7
    RATE_LIMITED = 8
    UNSUPPORTED = 9


class AuthSub(IntEnum):
    """CMD_SEC_AUTH sub-opcodes (§ 9.2)."""

    HELLO = 0x01
    FINISH = 0x02


class KeySub(IntEnum):
    """CMD_SEC_KEY sub-opcodes (§ 11)."""

    ROTATE = 0x01
    ROTATE_CONFIRM = 0x02
    UNCLAIM = 0x03


UNCLAIM_GUARD: Final = bytes([0xA5, 0x5A])


class Refusal(IntEnum):
    """Sealed record NACK codes (§ 9.5) and dispatcher refusals (§ 3.4)."""

    ENGINE_FAULT = 0x00
    RECORD = 0xF1
    REPLAY = 0xF2
    INTEGRITY = 0xF3
    QUARANTINED = 0xFB
    CLAIM_FIRST = 0xFC  # ENTER_DFU on an unclaimed device: claim it first
    CLAIM_MODE = 0xFD
    OVERSIZE = 0xFE


# § 6 rule 1: always plaintext, never sealed, even inside a session.
PLAINTEXT_SET: Final = frozenset({0x0043, 0x0044, 0x0046, 0x0050, 0x0054, 0x0055, 0x0056, 0x005A})


def is_plaintext_opcode(cmd: int) -> bool:
    """Whether ``cmd`` is in the plaintext set (§ 6 rule 1)."""
    masked = cmd & 0xFFFF
    return masked in PLAINTEXT_SET


def value(cmd: int, sub: int, body: bytes) -> bytes:
    """One complete handshake value."""
    return bytes([0, cmd, sub, 0x80]) + body


def frame_limit(max_frame: int) -> int:
    """Clamp the transport value length to the SEC2 handshake range."""
    return max(FRAG_MAX_MIN, min(FRAG_MAX_MAX, max_frame))


def fragments(cmd: int, sub: int, body: bytes, frag_max: int, *, sizes: Sequence[int] | None = None) -> list[bytes]:
    """Frame host writes. By default fill each write, or supply body byte counts in order."""
    if frame_limit(frag_max) != frag_max:
        raise ValueError("Invalid handshake frame limit")
    chunk = frag_max - 4
    if not 1 <= len(body) <= 97:
        raise ValueError("Invalid handshake body length")
    if sizes is None:
        sizes = [min(chunk, len(body) - offset) for offset in range(0, len(body), chunk)]
    if not sizes or sum(sizes) != len(body):
        raise ValueError("Fragment sizes must cover the handshake body")
    frames = []
    offset = 0
    for index, size in enumerate(sizes):
        last = index == len(sizes) - 1
        if not 0 <= size <= chunk or (not last and not size):
            raise ValueError("Invalid host fragment size")
        marker = index | (0x80 if last else 0)
        frames.append(bytes([0, cmd, sub, marker]) + body[offset : offset + size])
        offset += size
    return frames


class Reassembler:  # pylint: disable=too-few-public-methods
    """Accept exactly one fixed-length reply, with deterministic splits and no gaps."""

    def __init__(self, cmd: int, expected: dict[int, int], frag_max: int) -> None:
        if frame_limit(frag_max) != frag_max:
            raise ValueError("Invalid handshake frame limit")
        self.chunk = frag_max - 4
        self.cmd = cmd
        self.expected = expected
        self.body = bytearray()
        self.sub: int | None = None
        self.finished = False

    def feed(self, frame: bytes) -> bytes | None:
        """Return the canonical whole value once the exact final fragment arrives."""
        if not self.finished and len(frame) >= 2 and (frame[0] not in (0, 0xFF) or frame[1] != self.cmd):
            return None
        if self.finished or len(frame) < 5 or frame[0] != 0:
            self.finished = True
            raise Sec2FragmentError("Invalid handshake fragment")
        if self.sub is None:
            self.sub = frame[2]
        left = self.expected.get(self.sub, 0) - len(self.body)
        chunk = self.chunk
        last = left <= chunk
        marker = len(self.body) // chunk | (0x80 if last else 0)
        if left <= 0 or frame[2] != self.sub or frame[3] != marker or len(frame) != 4 + min(chunk, left):
            self.finished = True
            raise Sec2FragmentError("Unexpected handshake fragment")
        self.body.extend(frame[4:])
        self.finished = last
        return value(self.cmd, self.sub, bytes(self.body)) if last else None


def reply(frame: bytes, cmd: int, expected: dict[int, int]) -> tuple[int, bytes]:
    """Accept only the exact expected reply for this round."""
    if len(frame) < 4 or frame[:2] != bytes([0, cmd]) or frame[3] != 0x80 or expected.get(frame[2]) != len(frame) - 4:
        raise Sec2FragmentError("Unexpected handshake reply")
    return frame[2], frame[4:]


def parse_sec_error(frame: bytes) -> tuple[int, int, SecErr | int] | None:
    """``(cmd_lo, sub, err)`` of a 4-byte ``[FF][cmd_lo][sub][err]`` for opcodes 0x54-0x57, else None."""
    if len(frame) != 4 or frame[0] != 0xFF or not 0x54 <= frame[1] <= 0x57:
        return None
    try:
        err: SecErr | int = SecErr(frame[3])
    except ValueError:
        err = frame[3]
    return frame[1], frame[2], err


class SecState(IntEnum):
    """The device's security state in SEC_STATUS (§ 5.1)."""

    UNCLAIMED = 0
    CLAIM_PENDING = 1  # a claim was started on this connection and is not yet confirmed
    CLAIMED = 2
    LOCKED = 3


_FLAG_CLAIM_MODE: Final = 0x01
_FLAG_SESSION_ACTIVE: Final = 0x02
_FLAG_LEGACY_SECRETS_OPEN: Final = 0x08
_FLAG_ROTATION_SUGGESTED: Final = 0x10
_FLAG_CLAIM_MODE_FRESH: Final = 0x20
_FLAG_CONFIG_LOCKED: Final = 0x40
DFLAG_HAS_PANEL: Final = 0x01
DFLAG_HAS_RESET_PIN: Final = 0x02
DFLAG_KEY_LEGACY: Final = 0x04
DFLAG_CLAIM_MODE_FRESH: Final = 0x08
DFLAG_HOLD: Final = 0x10
_STATUS_LEN: Final = 19


@dataclass(frozen=True)
class SecStatus:  # pylint: disable=too-many-instance-attributes
    """A SEC_STATUS answer. Unauthenticated, so advisory: no key is ever deleted because of it."""

    sec_ver: int
    state: SecState | int
    flags: int
    window_s: int  # R13 wait seconds, legacy claim window otherwise
    uid: bytes
    timeout_s: int  # the lifetime a session opened now gets
    dflags: int
    renders_left: int  # R13 eligibility, legacy render count otherwise

    @property
    def eligibility(self) -> Eligibility | None:
        """The final byte is meaningful for R13 only when advertised."""
        if not self.flags & CLAIM_CAPABLE:
            return None
        return Eligibility(self.renders_left)

    @property
    def claim_mode(self) -> bool:
        """The device is in claim mode."""
        return bool(self.flags & _FLAG_CLAIM_MODE)

    @property
    def session_active(self) -> bool:
        """A session is open on this connection."""
        return bool(self.flags & _FLAG_SESSION_ACTIVE)

    @property
    def legacy_secrets_open(self) -> bool:
        """Unclaimed, but the stored config holds 2.x secrets (§ 10.5)."""
        return bool(self.flags & _FLAG_LEGACY_SECRETS_OPEN)

    @property
    def rotation_suggested(self) -> bool:
        """The device key came from 2.x and should be rotated."""
        return bool(self.flags & _FLAG_ROTATION_SUGGESTED)

    @property
    def claim_mode_fresh(self) -> bool:
        """This claim-mode session is a fresh one (config writes allowed)."""
        return bool(self.flags & _FLAG_CLAIM_MODE_FRESH)

    @property
    def config_locked(self) -> bool:
        """Claim mode refuses config writes now (§ 7.4)."""
        return bool(self.flags & _FLAG_CONFIG_LOCKED)

    @property
    def has_panel(self) -> bool:
        """A drawable display is configured; the device will try to render the code."""
        return bool(self.dflags & DFLAG_HAS_PANEL)

    @property
    def key_legacy(self) -> bool:
        """The device key was migrated from 2.x."""
        return bool(self.dflags & DFLAG_KEY_LEGACY)


def parse_sec_status(frame: bytes) -> SecStatus:
    """Parse ``[00][54][sec_ver][state][flags][window_s:2][uid:8][timeout_s:2][dflags][renders_left]``.

    Raises:
        InvalidResponseError: Not a 19-byte SEC_STATUS answer.
    """
    if len(frame) != _STATUS_LEN or frame[0] != 0x00 or frame[1] != CMD_SEC_STATUS & 0xFF:
        raise InvalidResponseError(f"Not a SEC_STATUS answer: {frame.hex() or '<empty>'}")
    try:
        state: SecState | int = SecState(frame[3])
    except ValueError:
        state = frame[3]
    if frame[4] & CLAIM_CAPABLE:
        reason = frame[18]
        expected = 3 if reason in (1, 2) else 2 if reason == 3 else 0
        if (
            frame[2] != VERSION
            or reason > 8
            or state != expected
            or (frame[5:7] != bytes(2)) != (reason == 8)
            or frame[17] & DFLAG_INSTALL
        ):
            raise InvalidResponseError("Inconsistent claim status")
    return SecStatus(
        sec_ver=frame[2],
        state=state,
        flags=frame[4],
        window_s=int.from_bytes(frame[5:7], "little"),
        uid=bytes(frame[7:15]),
        timeout_s=int.from_bytes(frame[15:17], "little"),
        dflags=frame[17],
        renders_left=frame[18],
    )


DIR_H2D: Final = b"H"
DIR_D2H: Final = b"D"


def record_nonce(direction: bytes, counter: int) -> bytes:
    """The 13-byte record nonce: ``direction || counter:4 LE || 8 zero bytes`` (§ 9.4)."""
    return direction + counter.to_bytes(4, "little") + bytes(8)
