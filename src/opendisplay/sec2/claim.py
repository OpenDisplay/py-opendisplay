"""Offline BLE claiming (OpenDisplay 3.0 §15). Only explicit selection spends a Start."""

from __future__ import annotations

import asyncio
import contextlib
import hmac
import re
import secrets
import time
from collections.abc import Callable
from dataclasses import dataclass
from enum import Enum, IntEnum, auto
from threading import Event
from typing import TYPE_CHECKING

from ..exceptions import OpenDisplayConnectionError, OpenDisplayTimeoutError
from . import kdf, primitives, wire
from .errors import Sec2Error, Sec2FragmentError
from .keystore import ClaimStore, PendingClaim, promotion_check
from .session import Sec2Session, authenticate, receive, send_fragments
from .wire import ClaimKind as Kind

if TYPE_CHECKING:
    from ..transport import Transport


def claim_time() -> float:
    """Elapsed seconds including time asleep on the supported Linux host."""
    return time.clock_gettime(time.CLOCK_BOOTTIME) if hasattr(time, "CLOCK_BOOTTIME") else time.monotonic()


def _remaining(deadline: float) -> float:
    remaining = deadline - claim_time()
    if remaining <= 0:
        raise OpenDisplayTimeoutError("Claim deadline expired")
    return remaining


class Eligibility(IntEnum):
    """Advisory eligibility in firmware priority order."""

    ELIGIBLE = 0
    LOCKED = 1
    CHECKING = 2
    CLAIMED = 3
    BUSY = 4
    CONFIGURE = 5
    UNUSABLE = 6
    WAIT = 7


@dataclass(frozen=True)
class Availability:
    """One display snapshot. A failed recovery update requires an explicit new read."""

    reason: Eligibility
    wait_s: int
    auth: int | None  # Refused carries no authentication state.
    recovery_required: bool = False

    @classmethod
    def parse(cls, data: bytes, *, update: bool = False, refused: bool = False) -> Availability:
        """Validate the permitted reason, wait and authentication pairs."""
        reason, wait = data[0], int.from_bytes(data[1:3], "little")
        if reason > 7 or (reason == 7) != bool(wait) or (refused and not reason):
            raise Sec2FragmentError("Invalid claim availability")
        if refused:
            return cls(Eligibility(reason), wait, None)
        auth = data[3]
        if auth not in {2: (1, 4), 3: (1, 2)}.get(reason, (0,)):
            raise Sec2FragmentError("Invalid claim authentication state")
        return cls(Eligibility(reason), wait, auth, update and auth == 4)


class Phase(Enum):
    """Visible states of one selection."""

    DISCOVERY = auto()
    AVAILABLE = auto()
    PREPARING = auto()
    DRAWING = auto()
    READY = auto()
    PROVING = auto()
    COMMITTING = auto()
    VERIFYING = auto()
    VERIFIED = auto()
    ENDED = auto()
    UNCONFIRMED = auto()


class InvalidClaimCode(ValueError):
    """Input can be corrected locally without spending an attempt."""


class ClaimEnded(Sec2Error):
    """Terminal display outcome. The wait applies to a future explicit selection."""

    def __init__(self, cause: int, wait_s: int) -> None:
        self.cause, self.wait_s = cause, wait_s
        super().__init__(f"Claim ended (cause {cause}, wait {wait_s}s)")


class OwnershipUnconfirmed(Sec2Error):
    """A commit may have reached the display. Keep the pending key for recovery."""


class ClaimFlow:
    """One selected display. All transitions run on the owning event loop."""

    def __init__(
        self,
        transport: Transport,
        store: ClaimStore,
        uid: bytes,
        *,
        next_serial: Callable[[], int],
        require_link: Callable[[], None],
        transaction: Callable[[], contextlib.AbstractAsyncContextManager[None]],
        on_session: Callable[[Sec2Session, bytes], None],
        selected_at: float | None = None,
    ) -> None:
        self._transport, self._store, self.uid = transport, store, uid
        self._next_serial, self._require_link, self._on_session = next_serial, require_link, on_session
        self._transaction = transaction
        self._selected = selected_at
        self.phase = Phase.DISCOVERY
        self.availability: Availability | None = None
        self.entry_deadline = 0.0
        self.attempts = 0
        self._serial = 0
        self._challenge: kdf.Challenge | None = None
        self.cleanup_failed = False
        self._reading = False
        self._refresh_at = 0.0
        self.recovery_wait = False
        self.missed_poll_target = False
        self._submission: asyncio.Task[bool] | None = None
        self._active: asyncio.Task[object] | None = None

    @property
    def remaining(self) -> float:
        """Local input time in seconds. The display independently checks its own deadline."""
        return max(0.0, self.entry_deadline - claim_time()) if self.phase is Phase.READY else 0.0

    def check_active(self) -> None:
        """Close an idle selection or entry prompt when its original link is gone."""
        try:
            self._check()
        except OpenDisplayConnectionError as exc:
            raise OpenDisplayConnectionError("Claim connection lost. Select the display again.") from exc

    def _check(self) -> None:
        self._require_link()
        if self.phase in (Phase.ENDED, Phase.UNCONFIRMED, Phase.VERIFIED):
            raise Sec2Error("Claim no longer active")

    async def _send(self, kind: Kind, data: bytes = b"") -> None:
        submission = self.attempts if kind in wire.SUBMISSIONS else 0
        for frame in wire.claim_frames(kind, self._serial, submission, data):
            self._check()
            await self._transport.write_command(frame, response=True, drain_stale=False)

    async def _read(self, deadline: float, *, poll_at: float | None = None) -> tuple[Kind, int, bytes, float]:
        while True:
            self._check()
            timeout = _remaining(deadline)
            if poll_at is not None:
                # At the poll boundary drain already queued signals before another write.
                timeout = min(timeout, max(0.0, poll_at - claim_time()))
            async with asyncio.timeout(timeout):
                frame = await self._transport.read_response(timeout=timeout)
            self._check()
            now = claim_time()
            _remaining(deadline)
            if len(frame) < 10 or frame[:2] != b"\x00\x59":
                continue
            _, raw, fragment, serial, submission = wire.CLAIM_HEADER.unpack_from(frame)
            if serial != self._serial or raw < 0x80:
                continue
            if raw not in Kind:
                raise Sec2FragmentError("Unknown claim response kind")
            kind = Kind(raw)
            if kind in wire.SUBMISSIONS:
                if submission < self.attempts:
                    continue
                if submission != self.attempts or submission == 0:
                    raise Sec2FragmentError("Unexpected claim submission")
            elif submission and (kind != Kind.REJECTED or submission != self.attempts):
                continue
            if kind == Kind.END:
                if fragment != 0x80 or len(frame) != 13:
                    raise Sec2FragmentError("Malformed End")
                raise ClaimEnded(frame[10], int.from_bytes(frame[11:], "little"))
            if kind == Kind.REJECTED:
                if self.phase == Phase.COMMITTING:
                    continue
                raise Sec2Error("Display rejected claim request. Compatible firmware required")
            if kind == Kind.CLEANUP_FAILED:
                if fragment == 0x80 and len(frame) == 10:
                    self.cleanup_failed = True
                continue
            return kind, fragment, frame[10:], getattr(frame, "arrived", now)

    async def _receive(self, deadline: float, *expected: Kind) -> tuple[Kind, bytes, float]:
        message = wire.ClaimAssembly()
        while True:
            kind, fragment, part, arrival = await self._read(min(deadline, message.deadline))
            if kind not in expected:
                completed = {Kind.READY: Kind.ACCEPTED, Kind.CONFIRM_B: Kind.SHARE_B, Kind.RECOVERY: Kind.STATUS}
                if any(completed.get(next_kind) == kind for next_kind in expected):
                    continue
                raise Sec2FragmentError("Out-of-order claim message")
            payload = message.feed(kind, fragment, part, arrival)
            if payload is not None:
                return kind, payload, message.first

    async def discover(self) -> Availability:
        """Read eligibility without starting or resuming a transaction."""
        if self._reading or self.phase not in (Phase.DISCOVERY, Phase.AVAILABLE):
            raise Sec2Error("Claim link is busy")
        self._reading = True
        self._active = asyncio.current_task()
        self.availability = None
        self._serial = self._next_serial()
        try:
            deadline = claim_time() + 5
            async with asyncio.timeout(5), self._transaction():
                await self._send(Kind.DISCOVER, wire.CLAIM_PROFILE)
                _, body, arrival = await self._receive(deadline, Kind.STATUS)
            if body[:10] != wire.CLAIM_PROFILE + self.uid:
                raise Sec2Error("Incompatible claim profile or changed UID")
            return self._snapshot(Availability.parse(body[10:]), arrival)
        except (OpenDisplayTimeoutError, TimeoutError) as exc:
            raise Sec2Error("Compatible claim firmware required. No discovery response") from exc
        finally:
            self._active = None
            self._reading = False

    def _snapshot(self, status: Availability, arrival: float) -> Availability:
        self.availability = status
        self.phase = Phase.AVAILABLE
        self._refresh_at = (
            arrival + 364 if status.reason == Eligibility.CHECKING else claim_time() + (status.wait_s or 1)
        )
        return status

    async def refresh(self) -> Availability:
        """Wait for the next automatic update while the picker is visible. Never Start."""
        status = self.availability
        if self._reading or self.phase != Phase.AVAILABLE or status is None:
            raise Sec2Error("No active availability snapshot")
        if status.reason == Eligibility.CHECKING and not status.recovery_required:
            self._reading = True
            self._active = asyncio.current_task()
            self.availability = None
            try:
                async with self._transaction():
                    _, data, arrival = await self._receive(self._refresh_at, Kind.RECOVERY)
                return self._snapshot(Availability.parse(data, update=True), arrival)
            finally:
                self._active = None
                self._reading = False
        if status.reason == Eligibility.CLAIMED and status.auth is None:
            return await self.discover()
        if status.reason in (Eligibility.BUSY, Eligibility.WAIT) or (
            status.reason == Eligibility.CLAIMED and status.auth == 1
        ):
            self._reading = True
            self._active = asyncio.current_task()
            try:
                await asyncio.sleep(max(0, self._refresh_at - claim_time()))
            finally:
                self._active = None
                self._reading = False
            return await self.discover()
        return status

    async def start(self, *, selected_at: float | None = None) -> Availability | None:
        """Spend one explicit selection. Return a refusal or None when the code is visible."""
        if self._reading or self.phase != Phase.AVAILABLE or not self.availability:
            raise Sec2Error("A fresh eligible selection is required")
        if self.availability.reason != Eligibility.ELIGIBLE:
            self._selected = None
            return self.availability
        selected = self._selected if selected_at is None else selected_at
        selected = claim_time() if selected is None else selected
        self._selected = None
        if not 0 <= selected <= claim_time():
            raise Sec2Error("Invalid selection timestamp")
        self._check()
        self.phase = Phase.PREPARING
        self._active = asyncio.current_task()
        try:
            async with asyncio.timeout(_remaining(selected + 65)), self._transaction():
                return await self._start(selected)
        except BaseException:
            await self.abort()
            raise
        finally:
            self._active = None

    async def _start(self, selected: float) -> Availability | None:
        primitives.check_claim_crypto()
        await asyncio.to_thread(self._store.check_claim_storage)
        self._check()
        _remaining(selected + 65)
        host = secrets.token_bytes(8)
        self._serial = self._next_serial()
        self.phase = Phase.DRAWING
        await self._send(Kind.START, wire.CLAIM_PROFILE + host)
        kind, body, arrival = await self._receive(selected + 65, Kind.ACCEPTED, Kind.REFUSED)
        if kind == Kind.REFUSED:
            return self._snapshot(Availability.parse(body, refused=True), arrival)
        draw = int.from_bytes(body, "little")
        if not 1 <= draw <= 60000:
            raise Sec2FragmentError("Invalid draw duration")
        _, ready, first = await self._receive(selected + 5 + draw / 1000, Kind.READY)
        remaining = int.from_bytes(ready[16:], "little")
        if not 1 <= remaining <= 120000:
            raise Sec2FragmentError("Invalid Ready duration")
        self.entry_deadline = first + remaining / 1000 - 2
        _remaining(self.entry_deadline)
        self._challenge = kdf.Challenge(
            self.uid, self._serial.to_bytes(4, "little"), host, ready[:16], body, ready[16:]
        )
        self.phase = Phase.READY
        return None

    async def abort(self) -> None:
        """Cancel once before the first possible commit write. Never undo a handoff."""
        if self.phase in (Phase.COMMITTING, Phase.VERIFYING, Phase.VERIFIED, Phase.UNCONFIRMED, Phase.ENDED):
            return
        live = self.phase in (Phase.DRAWING, Phase.READY, Phase.PROVING)
        self.phase = Phase.ENDED
        self._challenge = None
        if self._active and self._active is not asyncio.current_task():
            self._active.cancel()
        if live:
            with contextlib.suppress(Exception):
                self._require_link()
                async with asyncio.timeout(1), self._transaction():
                    self._require_link()
                    await self._transport.write_command(
                        wire.claim_frames(Kind.CANCEL, self._serial, 0)[0], drain_stale=False
                    )

    async def _prove(self, digits: bytes, challenge: kdf.Challenge, click: float) -> kdf.Installation | None:
        attempt = bytes([self.attempts])
        submission = self.attempts.to_bytes(2, "little")
        password = challenge.password(digits)
        private = primitives.claim_scalar()
        host = primitives.claim_share(private, password)
        await self._send(Kind.SHARE_A, host)
        _, reply, _ = await self._receive(click + 14, Kind.SHARE_B)
        if reply[:1] != attempt:
            raise Sec2FragmentError("Unexpected claim attempt")
        joint = primitives.claim_joint(private, password, host, reply[1:])
        proof = challenge.proof(submission, attempt, host, reply[1:], joint, password)
        await self._send(Kind.CONFIRM_A, proof.host)
        kind, body, _ = await self._receive(click + 14, Kind.CONFIRM_B, Kind.MISMATCH)
        if body[:1] != attempt:
            raise Sec2FragmentError("Unexpected confirmation attempt")
        if kind == Kind.MISMATCH:
            # Eight seconds to hand off the mismatch, plus one for delivery and editing.
            if self.attempts >= 3 or body[1] != 3 - self.attempts or claim_time() > click + 9:
                raise Sec2FragmentError("Invalid retry response")
            return None
        return proof.verify(body[1:], challenge.serial, submission, attempt)

    async def poll_entry(self) -> None:
        """Consume queued controls between input events, without leaving a reader racing submit."""
        if self._reading or self.phase != Phase.READY:
            raise Sec2Error("Claim input is closed")
        self._reading = True
        try:
            async with self._transaction():
                while True:
                    try:
                        kind, _, _, _ = await self._read(self.entry_deadline, poll_at=0)
                    except (OpenDisplayTimeoutError, TimeoutError):
                        if self.remaining <= 0:
                            raise OpenDisplayTimeoutError("Claim code expired") from None
                        return
                    # Ready and earlier submissions have already completed.
                    if kind not in (Kind.ACCEPTED, Kind.READY) and kind not in wire.SUBMISSIONS:
                        raise Sec2FragmentError("Unexpected message during claim entry")
        except BaseException:
            await self.abort()
            raise
        finally:
            self._reading = False

    async def submit(self, code: str) -> bool:
        """True only after live mutual authentication. False requests correction on this link."""
        if self._reading or self.phase != Phase.READY or self._challenge is None:
            raise Sec2Error("Claim input is closed")
        click = claim_time()
        if click >= self.entry_deadline:
            await self.abort()
            raise OpenDisplayTimeoutError("Claim code expired")
        if not re.fullmatch("[0-9]{3} ?[0-9]{3}", code):
            raise InvalidClaimCode("Enter six ASCII digits, optionally grouped in threes")
        self.phase = Phase.PROVING
        self.attempts += 1
        handoff: asyncio.Future[float] = asyncio.get_running_loop().create_future()
        task = asyncio.create_task(self._exchange(code, click, self._challenge, handoff))
        self._submission = self._active = task
        try:
            await asyncio.wait((task, handoff), return_when=asyncio.FIRST_COMPLETED)
            if not task.done():
                for seconds in (5, 10):
                    self.recovery_wait = seconds == 10
                    # The event loop clock can stop during suspend. Recheck boottime on resume.
                    while not task.done() and (left := handoff.result() + seconds - claim_time()) > 0:
                        await asyncio.wait((task,), timeout=min(left, 0.25))
                    if task.done():
                        break
            if not task.done():
                raise OwnershipUnconfirmed("Ownership unconfirmed. Keep the staged key for recovery")
            return task.result()
        except asyncio.CancelledError:
            await self.abort()
            raise
        finally:
            self.recovery_wait = False

    @property
    def reconciling(self) -> bool:
        """The original transaction still owns the link after possible handoff."""
        return self.phase in (Phase.COMMITTING, Phase.VERIFYING)

    async def wait_for_verification(self) -> bool:
        """Observe a submitted exchange through completion without restarting it."""
        if self._submission is None:
            raise Sec2Error("No claim submitted")
        return await asyncio.shield(self._submission)

    async def close(self) -> None:
        """Retire local work when leaving the connection. Never undo a handoff."""
        await self.abort()
        if self._submission and self._submission is not asyncio.current_task():
            self._submission.cancel()
            await asyncio.gather(self._submission, return_exceptions=True)

    async def _exchange(
        self, code: str, click: float, challenge: kdf.Challenge, handoff: asyncio.Future[float]
    ) -> bool:
        # The same task owns the command lock before and after foreground timeout.
        try:
            async with self._transaction():
                self._check()
                return await self._submit(code, click, challenge, handoff)
        except BaseException:
            await self.abort()
            raise
        finally:
            self._active = None

    async def _submit(self, code: str, click: float, challenge: kdf.Challenge, handoff: asyncio.Future[float]) -> bool:
        async with asyncio.timeout(_remaining(click + 14)):
            result = await self._prove(code.replace(" ", "").encode("ascii"), challenge, click)
            if result is None:
                self.entry_deadline = max(self.entry_deadline, claim_time() + 30)
                self.phase = Phase.READY
                return False
            pending = PendingClaim(self.uid, challenge.transaction, result.owner)
            staged = await asyncio.to_thread(self._store.stage_claim, pending)
            if staged is not None:
                pending = staged
        # No suspension between the final cancellation/link check and handoff.
        self._check()
        _remaining(click + 14)
        self._challenge = None
        self.phase = Phase.COMMITTING
        try:
            handoff.set_result(claim_time())
            await self._commit(result, pending, click, handoff.result())
            self.phase = Phase.VERIFIED
            return True
        except asyncio.CancelledError:
            self.phase = Phase.UNCONFIRMED
            raise
        except Exception as exc:
            self.phase = Phase.UNCONFIRMED
            raise OwnershipUnconfirmed("Ownership unconfirmed. Keep the staged key for recovery") from exc

    async def _commit(self, result: kdf.Installation, pending: PendingClaim, click: float, handoff: float) -> None:
        try:
            async with asyncio.timeout(_remaining(click + 15)):
                await self._send(Kind.COMMIT, result.commit)
        finally:
            self.missed_poll_target = claim_time() > handoff + 1
        _remaining(click + 15)
        ready = await self._ready(result.receipt, handoff, click + 30)
        self.phase = Phase.VERIFYING
        # Exclusive, single reserved HELLO. Ordinary key iteration and BUSY retries
        # would consume the reservation on a different credential.
        self._check()
        limit = ready + 8
        if claim_time() > ready + 2:
            raise OpenDisplayTimeoutError("Claim reservation expired")
        async with asyncio.timeout(_remaining(limit)):
            session = await authenticate(self._transport, pending.key, pending.uid, require_link=self._check)
        self._check()
        if claim_time() > limit:
            raise OpenDisplayTimeoutError("Claim verification expired")
        # The polling cutoff cannot truncate an in-progress reserved handshake.
        # Its success still needs durable local readback within the click budget.
        deadline = click + 30
        retired = Event()

        def check_promotion() -> None:
            if retired.is_set():
                raise OpenDisplayTimeoutError("Claim promotion retired")
            _remaining(deadline)

        token = promotion_check.set(check_promotion)
        try:
            async with asyncio.timeout(_remaining(deadline)):
                await asyncio.to_thread(self._store.promote_claim, pending)
        finally:
            retired.set()
            promotion_check.reset(token)
        _remaining(deadline)
        self._check()
        self._on_session(session, pending.key)

    async def _ready(self, expected: bytes, handoff: float, deadline: float) -> float:
        receipt: wire.ClaimAssembly | None = wire.ClaimAssembly()
        poll = handoff + 1
        while True:
            now = claim_time()
            _remaining(deadline)
            if receipt and now >= receipt.deadline:
                receipt = None
            until = min(deadline, receipt.deadline if receipt else deadline)
            try:
                kind, fragment, data, arrival = await self._read(until, poll_at=poll)
            except (OpenDisplayTimeoutError, TimeoutError):
                now = claim_time()
                _remaining(deadline)
                if now >= poll:
                    poll = now + 1
                    try:
                        async with asyncio.timeout(_remaining(min(poll, deadline))):
                            await self._send(Kind.READINESS)
                    except (OpenDisplayTimeoutError, TimeoutError, OpenDisplayConnectionError):
                        # A lost query cannot invalidate a receipt on the original live link.
                        self._check()
                continue
            except Sec2FragmentError:
                continue
            if kind == Kind.AUTH and fragment == 0x80:
                if data in (b"\x02", b"\x03"):
                    return arrival
                if data == b"\x04":
                    raise Sec2Error("Ownership recovery required")
            if kind == Kind.RECEIPT and receipt:
                try:
                    body = receipt.feed(kind, fragment, data, arrival)
                except Sec2FragmentError:
                    receipt = None
                    continue
                if body is not None:
                    if hmac.compare_digest(body, expected):
                        return receipt.first
                    receipt = None


async def exit_claim_mode(transport: Transport, *, frag_max: int = wire.FRAG_MAX_MIN) -> None:
    """Leave an older display's claim mode without installing a key."""
    await send_fragments(transport, 0x55, wire.ClaimSub.EXIT, b"", frag_max)
    await receive(transport, 0x55, wire.ClaimSub.EXIT, frag_max)
