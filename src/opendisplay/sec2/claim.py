"""Direct BLE claim profile 02. Only explicit selection spends a START."""

from __future__ import annotations

import asyncio
import contextlib
import re
import secrets
import sys
import time
from collections.abc import Callable, Coroutine
from concurrent.futures import Future
from contextvars import ContextVar, copy_context
from enum import Enum, auto
from threading import Event, Thread
from typing import TYPE_CHECKING, Any

from ..exceptions import OpenDisplayTimeoutError
from ..transport.connection import disconnect_link
from . import kdf, primitives, wire
from .errors import CONNECTION_UNSUPPORTED, Sec2Error, Sec2FragmentError, Sec2StorageError
from .keystore import ClaimStore, PendingClaim, PromotionSnapshot, promotion_check, promotion_snapshot
from .session import Sec2Session, authenticate
from .wire import Eligibility

if TYPE_CHECKING:
    from ..transport import Transport


defer_cleanup: ContextVar[Callable[[Coroutine[Any, Any, None]], None] | None] = ContextVar(
    "defer_cleanup", default=None
)


async def cleanup(operation: Coroutine[Any, Any, None]) -> None:
    """Library calls wait inline. The CLI reports failures before waiting for cleanup."""
    defer = defer_cleanup.get()
    if defer is None:
        await operation
    else:
        defer(operation)


def claim_time() -> float:
    """Monotonic seconds including suspend, independent of wall-clock changes."""
    try:
        if sys.platform == "win32":
            # Windows QueryPerformanceCounter includes standby and hibernation.
            return time.monotonic()
        if sys.platform == "darwin":
            # Darwin's raw monotonic clock uses mach_continuous_time.
            # Python's monotonic() uses mach_absolute_time, which pauses in sleep.
            return time.clock_gettime(time.CLOCK_MONOTONIC_RAW)
        return time.clock_gettime(time.CLOCK_BOOTTIME)
    except (AttributeError, OSError, ValueError) as exc:
        raise Sec2Error("Claiming requires a sleep-inclusive selection clock") from exc


def _remaining(deadline: float) -> float:
    remaining = deadline - claim_time()
    if remaining <= 0:
        raise OpenDisplayTimeoutError("Claim deadline expired")
    return remaining


async def store_call[T, **P](operation: Callable[P, T], /, *args: P.args, **kwargs: P.kwargs) -> T:
    """A stalled filesystem call cannot hold up asyncio.run's executor shutdown."""
    snapshot = PromotionSnapshot()
    context = copy_context()
    context.run(promotion_snapshot.set, snapshot)
    result: Future[T] = Future()

    def worker() -> None:
        if not result.set_running_or_notify_cancel():
            return
        try:
            result.set_result(context.run(operation, *args, **kwargs))
        except BaseException as exc:
            result.set_exception(exc)

    Thread(target=worker, daemon=True).start()
    try:
        return await asyncio.wrap_future(result)
    finally:
        snapshot.cleanup()


class Phase(Enum):
    """One-way claim progress, except for the two corrections."""

    SELECTED = auto()
    STARTING = auto()
    READY = auto()
    SUBMITTING = auto()
    INSTALLING = auto()
    VERIFIED = auto()
    ENDED = auto()
    UNCONFIRMED = auto()


class InvalidClaimCode(ValueError):
    """Correct the local input without spending an attempt."""


class OwnershipUnconfirmed(Sec2Error):
    """Installation FINISH may have reached the display."""


def _share(point: bytes) -> bytes:
    if point[:1] != b"\x04" or not primitives.is_valid_point(point[1:]):
        raise Sec2FragmentError("Invalid display share")
    return point


class ClaimFlow:
    """One selection on a single live BLE link."""

    def __init__(
        self,
        transport: Transport,
        store: ClaimStore,
        uid: bytes | None,
        *,
        require_link: Callable[[], None],
        transaction: Callable[[], contextlib.AbstractAsyncContextManager[None]],
        on_session: Callable[[Sec2Session, bytes, bytes], None],
        selected_at: float,
    ) -> None:
        self._transport, self._store, self.uid = transport, store, uid
        self._require_link, self._on_session = require_link, on_session
        self._transaction = transaction
        if not 0 <= selected_at <= claim_time():
            raise Sec2Error("Invalid claim selection time")
        self._deadline = selected_at + 180
        self.phase = Phase.SELECTED
        self.attempts = 0
        self._challenge: kdf.Challenge | None = None
        self._shares: list[bytes] = []
        self._retired = Event()
        self._identity = getattr(transport, "link_identity", transport)
        self._staged: PendingClaim | None = None

    @property
    def remaining(self) -> float:
        """Seconds left on the original selection."""
        return max(0.0, self._deadline - claim_time())

    def _live(self) -> None:
        if self._retired.is_set():
            raise Sec2Error("Claim ended")
        _remaining(self._deadline)

    def check_active(self) -> None:
        """Fence callbacks against cancellation, expiry and disconnection."""
        self._live()
        self._require_link()

    async def abort(self) -> None:
        """Cancellation closes the link and never sends another frame."""
        if self.phase == Phase.VERIFIED or self._retired.is_set():
            return
        self._retired.set()
        self._challenge = None
        self.phase = Phase.UNCONFIRMED if self.phase == Phase.INSTALLING else Phase.ENDED
        await cleanup(self._close_link())

    async def _close_link(self) -> None:
        if self._identity == getattr(self._transport, "link_identity", self._transport):
            await disconnect_link(self._transport, self.remaining)

    async def _discard(self, staged: PendingClaim) -> None:
        # A concurrent store change invalidates the revision. Leave the surviving snapshot alone.
        with contextlib.suppress(Sec2StorageError, TimeoutError):
            async with asyncio.timeout(self.remaining):
                await store_call(self._store.discard_claim, staged, accept_loss_of_access=True)

    async def _round(self, sub: int, body: bytes, expected: dict[int, int]) -> tuple[int, bytes]:
        self.check_active()
        await self._transport.write_command(wire.value(wire.CMD_BLE_CLAIM, sub, body), response=True)
        self.check_active()
        response = await self._transport.read_response(timeout=_remaining(self._deadline))
        self.check_active()
        kind, data = wire.reply(response, wire.CMD_BLE_CLAIM, {**expected, 0x9F: 2})
        if kind == 0x9F:
            if data[0] != sub:
                raise Sec2FragmentError("Uncorrelated claim error")
            raise Sec2Error(f"Claim error {data[1]:02x}")
        return kind, data

    async def start(self) -> None:
        """Invoke START once. Pin the complete UID and validate B before prompting."""
        if self.phase != Phase.SELECTED:
            raise Sec2Error("Select the display again on a new connection")
        self.phase = Phase.STARTING
        try:
            async with asyncio.timeout(_remaining(self._deadline)), self._transaction():
                self.check_active()
                primitives.check_claim_crypto()
                await store_call(self._store.check_claim_storage)
                host = secrets.token_bytes(12)
                while host[:4] == bytes(4):
                    host = secrets.token_bytes(12)
                kind, body = await self._round(0x10, host, {0x90: 93, 0x91: 3})
                if kind == 0x91:
                    wait = int.from_bytes(body[1:], "little")
                    if not 1 <= body[0] <= 9 or bool(wait) != (body[0] == 8):
                        raise Sec2FragmentError("Invalid START refusal")
                    if body[0] == Eligibility.UNSUPPORTED:
                        raise Sec2Error(CONNECTION_UNSUPPORTED)
                    raise Sec2Error(f"Claim refused ({Eligibility(body[0]).name}, wait {wait}s)")
                uid = body[:8]
                if self.uid is not None and self.uid != uid:
                    raise Sec2Error("Selected display changed")
                if not 1 <= int.from_bytes(body[24:28], "little") <= 180000:
                    raise Sec2FragmentError("Invalid READY sample")
                self.uid = uid
                self._shares.append(_share(body[28:]))
                self._challenge = kdf.Challenge(uid, host, body[8:24], body[24:28])
                self.check_active()
                self.phase = Phase.READY
        except BaseException:
            await self.abort()
            raise

    async def submit(self, code: str) -> bool:
        """False requests a correction on this same draw and connection."""
        if self.phase != Phase.READY or self._challenge is None:
            raise Sec2Error("No claim input expected")
        if not re.fullmatch(r"[0-9]{3} ?[0-9]{3}", code):
            raise InvalidClaimCode("Enter six digits with an optional space between triples")
        self.phase = Phase.SUBMITTING
        challenge = self._challenge
        try:
            async with asyncio.timeout(_remaining(self._deadline)), self._transaction():
                self.check_active()
                self.attempts += 1
                i = self.attempts
                password = challenge.password(code.replace(" ", "").encode("ascii"))
                private = primitives.claim_scalar()
                host = primitives.claim_share(private, password)
                display = self._shares[-1]
                joint = primitives.claim_joint(private, password, host, display)
                proof = challenge.proof(bytes([i]), host, display, joint, password)
                kind, data = await self._round(
                    0x10 + i, host + proof.host, {0xA0 + i: 32, 0xB0 + i: 68 if i < 3 else 3}
                )
                if kind == 0xB0 + i:
                    return self._mismatch(data)
                self._challenge = None
                pending = PendingClaim(challenge.uid, challenge.transaction, proof.verify(data))
                await self._install(pending)
                self.phase = Phase.VERIFIED
                return True
        except BaseException as exc:
            await self.abort()
            staged = self._staged
            if self.phase == Phase.ENDED and staged is not None:
                await cleanup(self._discard(staged))
            if self.phase == Phase.UNCONFIRMED:
                raise OwnershipUnconfirmed("Ownership unconfirmed. Keep the staged key for recovery") from exc
            raise

    def _mismatch(self, data: bytes) -> bool:
        wait = int.from_bytes(data[1:3], "little")
        if data[0] != 3 - self.attempts or (self.attempts < 3 and wait):
            raise Sec2FragmentError("Invalid MISMATCH")
        if self.attempts == 3:
            raise Sec2Error(f"No attempts left. Wait {wait}s")
        share = _share(data[3:])
        if share in self._shares:
            raise Sec2FragmentError("Repeated display share")
        self._shares.append(share)
        self.check_active()
        self.phase = Phase.READY
        return False

    def _invoke(self) -> None:
        self.check_active()
        self.phase = Phase.INSTALLING
        self._staged = None

    async def _install(self, pending: PendingClaim) -> None:
        staged = await store_call(self._store.stage_claim, pending)
        if staged is not None and staged != pending:
            raise Sec2StorageError("Staged credential changed")
        self._staged = staged or pending
        self.check_active()
        session = await authenticate(
            self._transport,
            pending.key,
            pending.uid,
            require_link=self.check_active,
            install=self._invoke,
            remaining=lambda: self.remaining,
        )
        self.check_active()
        token = promotion_check.set(self.check_active)
        try:
            await store_call(self._store.promote_claim, staged or pending)
        finally:
            promotion_check.reset(token)
        self.check_active()
        self._on_session(session, pending.key, pending.uid)
