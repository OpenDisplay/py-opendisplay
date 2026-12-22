"""The secure channel: every command frame goes through here on its way to the transport.

A :class:`SecureChannel` exists once per connection and holds an optional :class:`Session`.
Without a session, frames pass through in plaintext. :class:`LegacySession` is the
challenge-response scheme of firmware 2.x (``CMD_AUTHENTICATE`` 0x0050, AES-CCM frames).
"""

from __future__ import annotations

import asyncio
import hmac
import logging
import time
from collections.abc import Awaitable, Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from enum import Enum
from typing import Protocol

from ..crypto import (
    compute_challenge_response,
    compute_server_proof,
    decrypt_response,
    derive_session_id,
    derive_session_key,
    encrypt_command,
    generate_client_nonce,
)
from ..exceptions import (
    AuthenticationFailedError,
    AuthenticationRequiredError,
    AuthenticationSessionExistsError,
    ClaimFirstError,
    ClaimModeError,
    FrameTooLongError,
    IntegrityCheckError,
    InvalidResponseError,
    OpenDisplayConnectionError,
    OpenDisplayTimeoutError,
    ProtocolError,
)
from ..protocol import (
    CHUNK_SIZE,
    DEFAULT_MAX_FRAME,
    ENCRYPTED_CHUNK_SIZE,
    MAX_START_PAYLOAD,
    PIPE_FRAME_OVERHEAD,
    CommandCode,
    build_authenticate_step1,
    build_authenticate_step2,
)
from ..protocol.responses import (
    is_authenticate_challenge_frame,
    parse_authenticate_challenge,
    parse_authenticate_success,
)
from ..protocol.slots import FLASH_ERASE_ALL
from ..sec2.errors import ClaimQuarantinedError, Sec2RecordError
from ..sec2.session import D2H_OVERHEAD, Sec2Session
from ..sec2.wire import Refusal
from ..transport import Transport

_LOGGER = logging.getLogger(__name__)

# Step-1 challenge frames tolerated while waiting for the step-2 auth response.
MAX_STRAY_AUTH_FRAMES = 4

# Timeout for each handshake reply (seconds).
# How long a command that makes the device reset, sleep or cut its power waits for its write to
# be confirmed. The device may be gone before it confirms, and not every Bluetooth stack then
# fails the write: CoreBluetooth leaves it pending for good.
LAST_WRITE_TIMEOUT = 5.0

TIMEOUT_AUTH = 5.0

# Frames a session may discard while one answer is awaited.
_MAX_DISCARDED_FRAMES = 8
_SEC2_RECORD_REFUSALS = (Refusal.ENGINE_FAULT, Refusal.RECORD, Refusal.REPLAY, Refusal.INTEGRITY)
_FLASH_ERASE_ALL_ACK = bytes([0, CommandCode.FLASH_ERASE, FLASH_ERASE_ALL])
_CONFIG_OR_BOOT_WRITES = frozenset(
    int(command).to_bytes(2, "big")
    for command in (
        CommandCode.WRITE_CONFIG,
        CommandCode.WRITE_CONFIG_CHUNK,
        CommandCode.CONFIG_CLEAR,
        CommandCode.REBOOT,
    )
)


# What a caller needs after opening a session and before START: discovery, rendering, compression.
_SESSION_SETUP_SECONDS = 60.0


class SessionFit(Enum):
    """Whether work that cannot renew its session fits in it."""

    FITS = "fits"
    AGED = "aged"
    """Too little time is left, but a new session would have enough."""
    TOO_SHORT = "too short"
    """Not even a new session would have enough time."""


class Session(Protocol):
    """An established security session: how frames are wrapped and what that costs."""

    direct_chunk_size: int
    """Data bytes per 0x71 DIRECT_WRITE chunk inside this session."""

    established_at: float
    """``time.monotonic()`` of the handshake that created the session."""

    def seal(self, frame: bytes) -> bytes:
        """Wrap one plaintext command frame (opcode + payload) for the wire."""

    def is_sealed(self, raw: bytes) -> bool:
        """Whether a received frame is wrapped by this session (some replies are not)."""

    def open(self, raw: bytes) -> bytes:
        """Unwrap a received frame for which :meth:`is_sealed` is true."""

    def pipe_data_size(self, frame_eff: int) -> int:
        """Chunk data capacity of a PIPE_WRITE frame of ``frame_eff`` bytes."""

    def allows_plaintext(self, raw: bytes) -> bool:
        """Whether an unsealed frame may be accepted while this session is live."""


@dataclass
class LegacySession:
    """A firmware 2.x session: AES-CCM frames under a key derived by challenge-response."""

    session_key: bytes = field(repr=False)
    session_id: bytes = field(repr=False)
    nonce_counter: int = 0
    established_at: float = 0.0
    direct_chunk_size: int = ENCRYPTED_CHUNK_SIZE

    # cmd(2) + nonce(16) + payload(1) + tag(12)
    ENCRYPTED_RESPONSE_MIN_LEN = 31

    @classmethod
    async def establish(cls, transport: Transport, key: bytes) -> LegacySession:
        """Perform two-step challenge-response authentication with the device.

        Args:
            transport: The connected transport; the handshake itself is plaintext
            key: 16-byte AES-128 master key

        Raises:
            AuthenticationFailedError: If the device rejects the key or is rate-limited
            InvalidResponseError: If device sends malformed response
        """
        # Step 1: Request server nonce (retry once if device reports existing session)
        for attempt in range(2):
            await transport.write_command(build_authenticate_step1())
            challenge_data = await transport.read_response(timeout=TIMEOUT_AUTH)
            try:
                server_nonce, device_id = parse_authenticate_challenge(challenge_data)
                break
            except AuthenticationSessionExistsError:
                if attempt == 1:
                    raise
                _LOGGER.debug("Device has active session, retrying for fresh challenge")

        # Step 2: Prove key knowledge, receive server proof
        client_nonce = generate_client_nonce()
        challenge = compute_challenge_response(key, server_nonce, client_nonce, device_id)
        await transport.write_command(build_authenticate_step2(client_nonce, challenge))
        server_proof = parse_authenticate_success(await cls._read_step2(transport))  # raises on wrong key / error

        # Derive session key and ID
        session_key = derive_session_key(key, client_nonce, server_nonce, device_id)

        # Verify the device's mutual-auth proof so we authenticate the device, not
        # just the other way around. A device (or MITM) that returns status OK
        # without knowing the master key cannot produce this CMAC. Constant-time
        # compare to avoid leaking a timing side channel.
        expected_proof = compute_server_proof(session_key, server_nonce, client_nonce, device_id)
        if not hmac.compare_digest(server_proof, expected_proof):
            raise AuthenticationFailedError("Device failed mutual authentication (server proof mismatch)")

        return cls(
            session_key=session_key,
            session_id=derive_session_id(session_key, client_nonce, server_nonce),
            nonce_counter=0,
            established_at=time.monotonic(),
        )

    @staticmethod
    async def _read_step2(transport: Transport) -> bytes:
        """Read the step-2 AUTHENTICATE response, skipping repeated step-1 challenges.

        A challenge and a step-2 success share status 0x00 and differ only in
        length. A challenge frame that arrives twice (the notification queue has
        no request/response correlation) would otherwise be taken for the
        success, its server nonce for the proof, and the handshake would fail
        with a misleading server-proof mismatch.

        Raises:
            ProtocolError: If more than ``MAX_STRAY_AUTH_FRAMES`` challenge
                frames arrive instead of the step-2 response
        """
        for _ in range(MAX_STRAY_AUTH_FRAMES + 1):
            response = await transport.read_response(timeout=TIMEOUT_AUTH)
            if not is_authenticate_challenge_frame(response):
                return response
            _LOGGER.warning("Ignoring a repeated auth challenge frame while waiting for the step-2 response")
        raise ProtocolError(
            f"Authentication aborted: more than {MAX_STRAY_AUTH_FRAMES} challenge frames "
            "arrived instead of the step-2 response"
        )

    def seal(self, frame: bytes) -> bytes:
        """Encrypt one plaintext command frame under this session.

        Advances the nonce counter by one so every transmission — including a
        PIPE_WRITE retransmission — carries a fresh, higher nonce.
        """
        sealed = encrypt_command(self.session_key, self.session_id, self.nonce_counter, frame[:2], frame[2:])
        self.nonce_counter += 1
        return sealed

    def is_sealed(self, raw: bytes) -> bool:
        """Whether ``raw`` is an encrypted frame.

        Encrypted packets are at least cmd(2)+nonce(16)+payload(1)+tag(12)=31 bytes.
        Shorter responses are sent unencrypted by the firmware even during a session:
        direct-write ACKs (0x0070-0x0073) are always 2-byte plaintext; error frames
        like {0xFF, 0xFF} (compressed buffer unavailable) are also unencrypted.
        """
        return len(raw) >= self.ENCRYPTED_RESPONSE_MIN_LEN

    def open(self, raw: bytes) -> bytes:
        """Decrypt a frame and return it as plaintext opcode + payload."""
        cmd_code, payload = decrypt_response(self.session_key, raw)
        return cmd_code.to_bytes(2, "big") + payload

    def pipe_data_size(self, frame_eff: int) -> int:
        """Encrypted: frame_eff - CCM envelope (31) - seq (1) = 212 @ 244."""
        return frame_eff - 31 - 1

    def allows_plaintext(self, raw: bytes) -> bool:  # pylint: disable=unused-argument
        """2.x firmware answers some commands in plaintext during a session (see ``is_sealed``)."""
        return True


class SecureChannel:
    """Writes and reads command frames on one connection, through the session if there is one.

    Args:
        transport: The connected transport.
        reauth_key: Master key used to re-authenticate a session that is about to
            expire. ``None`` disables proactive re-authentication.
        session_timeout: Returns the device's ``session_timeout_seconds``, or 0 when
            it is unknown or the device has no timeout.
    """

    def __init__(
        self,
        transport: Transport,
        *,
        reauth_key: bytes | None = None,
        session_timeout: Callable[[], int] = lambda: 0,
    ) -> None:
        self.transport = transport
        self.session: Session | None = None
        self._reauth_key = reauth_key
        self._session_timeout = session_timeout
        # Set by whoever opens a SEC2 session: runs a fresh handshake with the same key.
        self.renew: Callable[[], Awaitable[None]] | None = None
        self._guard: Callable[[], None] | None = None
        self._generation = 0
        self.configuration_generation = 0
        self._retired = False

    async def authenticate(self, key: bytes) -> None:
        """Establish a 2.x session with ``key``; later frames are encrypted and decrypted.

        The current session, if any, stays in place until the new handshake succeeds.
        """
        self.session = await LegacySession.establish(self.transport, key)
        _LOGGER.info("Authentication successful, session established")

    def reset(self) -> None:
        """Drop the session.

        Called on disconnect so a reused device object does not encrypt against
        a session the firmware has already torn down.
        """
        self.session = None
        self.renew = None
        self._generation += 1

    @property
    def link_identity(self) -> tuple[int, object]:
        """Identify the current link including reconnects on the same transport."""
        return self._generation, getattr(self.transport, "link_identity", self.transport)

    def require_link(self, identity: tuple[int, object]) -> None:
        """Reject a retired or replaced link before another command can use it."""
        if self._retired or not self.transport.is_connected or self.link_identity != identity:
            raise OpenDisplayConnectionError(
                "The connection changed during multi-pass image storage. Start a fresh attempt"
            )

    async def retire(self, identity: tuple[int, object]) -> None:
        """Retire the original connection after an ambiguous mutation."""
        if self.link_identity == identity:
            # The next facade attachment creates a new channel.
            self._retired = True
            try:
                await self.transport.disconnect()
            finally:
                self.reset()

    @contextmanager
    def pin_session(
        self, require_owner: Callable[[], None], legacy_timeout: Callable[[], int | None]
    ) -> Iterator[None]:
        """Check the original owner, link and session before every exchange."""
        session = self.session

        def check() -> None:
            require_owner()
            if self.session is not session:
                raise AuthenticationRequiredError(
                    "The session changed during multi-pass image storage. Start a fresh attempt"
                )
            self.require_session_budget(0, legacy_timeout=legacy_timeout())

        check()
        self._guard = check
        try:
            yield
        finally:
            self._guard = None

    async def prepare_session(self) -> None:
        """Renew a session if needed before beginning a pinned transaction."""
        await self._reauthenticate_if_needed()

    def _session_lifetime(self, legacy_timeout: int | None = None) -> int:
        """Seconds the current session lives from its handshake, or 0 without a limit."""
        lifetime: int | None = getattr(self.session, "timeout_s", None)
        if lifetime is None:
            lifetime = self._session_timeout() if legacy_timeout is None else legacy_timeout
        return lifetime

    def session_fit(self, needed: float, *, setup: float = _SESSION_SETUP_SECONDS) -> SessionFit:
        """Compare ``needed`` seconds with the time before the proactive renewal boundary.

        ``setup`` is what the caller may spend in a new session before that work starts.
        """
        session, lifetime = self.session, self._session_lifetime()
        if session is None or not lifetime:
            return SessionFit.FITS
        usable = lifetime * 0.9
        if session.established_at + usable - time.monotonic() > needed:
            return SessionFit.FITS
        return SessionFit.AGED if needed + setup < usable else SessionFit.TOO_SHORT

    def require_session_budget(self, needed: float, *, legacy_timeout: int | None = None) -> None:
        """Require enough session lifetime before the proactive renewal boundary."""
        session = self.session
        if session is None:
            return
        lifetime = self._session_lifetime(legacy_timeout)
        if lifetime and session.established_at + lifetime * 0.9 - time.monotonic() <= needed:
            raise AuthenticationRequiredError(
                "The session has insufficient time for multi-pass image storage. Start a fresh authenticated attempt"
            )

    def _check_guard(self) -> None:
        if self._retired:
            raise OpenDisplayConnectionError("The connection was retired; reconnect before sending commands")
        if self._guard is not None:
            self._guard()

    def _seal(self, frame: bytes) -> bytes:
        """Wrap ``frame`` under the active session, or return it unchanged without one.

        Does NOT re-authenticate (callers handle re-auth once before a stream,
        never mid-stream).
        """
        return self.session.seal(frame) if self.session is not None else frame

    async def write(self, frame: bytes, response: bool = True) -> None:
        """Write a command, encrypting it if an active session exists.

        Args:
            frame: Plaintext command frame (opcode + payload).
            response: Passed through to the transport. False requests a BLE Write
                Without Response (used for 0x71 data chunks); applies whether or not
                the frame is encrypted.
        """
        self._check_guard()
        if self.session is not None and self._guard is None:
            await self._reauthenticate_if_needed()
        if frame[:2] in _CONFIG_OR_BOOT_WRITES:
            # A lost write acknowledgement can still mean a new config or boot.
            self.configuration_generation += 1
        await self.transport.write_command(self._seal(frame), response=response)
        self._check_guard()

    async def write_last(self, frame: bytes) -> None:
        """Write a command after which the device resets, sleeps or cuts its power.

        Such a device may drop the link before it confirms the write. Some Bluetooth stacks
        report that as a failed write; others never complete it. So the write is given
        ``LAST_WRITE_TIMEOUT`` seconds, and the caller decides what an unconfirmed write means.

        Raises:
            OpenDisplayTimeoutError: The write was not confirmed in time.
            OpenDisplayConnectionError: The write failed.
        """
        try:
            async with asyncio.timeout(LAST_WRITE_TIMEOUT):
                await self.write(frame)
        except TimeoutError as err:
            raise OpenDisplayTimeoutError(
                f"The write was not confirmed within {LAST_WRITE_TIMEOUT:g} s; the device may have dropped the link"
            ) from err

    async def write_stream_frame(self, frame: bytes, *, response: bool) -> None:
        """Encrypt (no re-auth) and write a live PIPE_WRITE stream frame.

        Passes ``drain_stale=False`` so queued sliding-window ACKs are preserved.
        Used for every 0x0081 DATA frame (response=False) and the 0x0082 END
        (response=True). Re-authentication is intentionally skipped: it runs once
        before 0x0080 and never mid-stream (Part 1 §1.6).
        """
        self._check_guard()
        await self.transport.write_command(self._seal(frame), response=response, drain_stale=False)
        self._check_guard()

    async def _reauthenticate_if_needed(self) -> None:
        """Re-authenticate proactively at 90% of the session's lifetime.

        A SEC2 session renews through ``renew`` (a new HELLO with the same key) at 90 % of the
        ``timeout_s`` the device reported for it; a 2.x session re-runs the 2.x handshake.
        """
        if self.session is None:
            return
        if self.renew is not None:
            lifetime = getattr(self.session, "timeout_s", 0)
            if lifetime and time.monotonic() - self.session.established_at >= lifetime * 0.9:
                _LOGGER.info("SEC2 session approaching its %ds lifetime, renewing", lifetime)
                await self.renew()
            return
        if self._reauth_key is None:
            return
        timeout = self._session_timeout()
        if timeout == 0:
            return
        elapsed = time.monotonic() - self.session.established_at
        if elapsed >= timeout * 0.9:
            _LOGGER.info(
                "Session approaching timeout (%.0fs / %ds), re-authenticating",
                elapsed,
                timeout,
            )
            await self.authenticate(self._reauth_key)

    @property
    def can_renew(self) -> bool:
        """Whether :meth:`renew_session` has a key to open a new session with."""
        return self.renew is not None or self._reauth_key is not None

    async def renew_session(self) -> None:
        """Replace the session now, whatever its age. Not for use while it is pinned."""
        if self.renew is not None:
            await self.renew()
        elif self._reauth_key is not None:
            await self.authenticate(self._reauth_key)

    async def read(self, timeout: float) -> bytes:
        """Read a response, decrypting it if an active session exists.

        Raises:
            AuthenticationRequiredError: A plaintext reply reports that a session is required.
            ClaimFirstError: The unclaimed device takes firmware updates only once it is claimed.
            ClaimModeError: The device refused the command in claim mode.
            ClaimQuarantinedError: The unclaimed device is temporarily refusing writes.
            FrameTooLongError: The device refused a frame over its limit.
            IntegrityCheckError: A plaintext reply reports legacy decryption failure.
            Sec2RecordError: A sealed SEC2 reply reports that the device rejected the command record.
        """
        raw, opened = await self._read_session_frame(timeout)
        if len(raw) != 3:
            return raw
        status, command, code = raw
        if status == 0xFF:
            # The dispatcher uses the same refusal bytes in plaintext and sealed replies (header § 10).
            if code == Refusal.QUARANTINED and self.session is None:
                raise ClaimQuarantinedError()
            if code == Refusal.CLAIM_MODE:
                raise ClaimModeError(command)
            if code == Refusal.CLAIM_FIRST:
                raise ClaimFirstError(command)
            if code == Refusal.OVERSIZE:
                raise FrameTooLongError(command)
            if opened and isinstance(self.session, Sec2Session) and code in _SEC2_RECORD_REFUSALS:
                raise Sec2RecordError(f"Device rejected sealed command 0x{command:04x}: record error 0x{code:02x}")
        elif status == 0x00 and not opened:
            # The session gate sends these ACK-shaped statuses in plaintext.
            if code == 0xFE:
                raise AuthenticationRequiredError(
                    "Device requires an encryption key — pass encryption_key=bytes.fromhex('...') to OpenDisplayDevice"
                )
            if code == 0xFF:
                if raw == _FLASH_ERASE_ALL_ACK and self.session is None:
                    return raw
                raise IntegrityCheckError(
                    f"Device rejected command 0x{command:04x}: "
                    "decryption/integrity check failed (command not executed) — likely a dropped or corrupted packet"
                )
        return raw

    async def read_store_reply(self, timeout: float) -> bytes:
        """Read a qualified reply with its application sealing enforced."""
        raw, opened = await self._read_session_frame(timeout)
        if self.session is not None and not opened and raw != bytes([0, CommandCode.STORE, 0xFE]):
            raise InvalidResponseError("Qualified store reply was not sealed by the active session")
        return raw

    async def _read_session_frame(self, timeout: float) -> tuple[bytes, bool]:
        """The next frame the session accepts, and whether it was opened (unsealed) by the session.

        Without a session every frame is accepted as it is.

        Inside a SEC2 session an unsealed frame outside the plaintext set, and a sealed frame
        with a stale counter or a bad tag, are discarded (SECURITY_V2.md § 9.5); the third bad
        tag raises ``Sec2SessionLostError`` from the session.

        Firmware_Unified before 6ad0ee0 sent a handler's refusal (``[FF][cmd][err]...``: a
        config write with the wrong key, BUSY, a refused upload START) unsealed inside a session.
        Such a frame is still discarded, since nothing proves the device sent it, but a timeout
        that follows names it so the caller can tell a refusal from a silent device.
        """
        discarded_refusal: bytes | None = None
        for _ in range(_MAX_DISCARDED_FRAMES + 1):
            self._check_guard()
            try:
                raw = await self.transport.read_response(timeout=timeout)
            except OpenDisplayTimeoutError as err:
                if discarded_refusal is None:
                    raise
                raise type(err)(
                    f"{err}; the device sent an unsealed refusal {discarded_refusal.hex()} that the session "
                    "discarded (firmware before Firmware_Unified 6ad0ee0 does not seal refusals; update it "
                    "to see the reason)"
                ) from err
            self._check_guard()
            session = self.session
            if session is None:
                return raw, False
            if session.is_sealed(raw):
                try:
                    return session.open(raw), True
                except Sec2RecordError as err:
                    _LOGGER.warning("Discarding a sealed frame: %s", err)
                    continue
            if session.allows_plaintext(raw):
                return raw, False
            _LOGGER.warning("Discarding an unsealed %d-byte frame the session does not allow", len(raw))
            if len(raw) >= 3 and raw[0] == 0xFF:
                discarded_refusal = raw[:8]
        raise ProtocolError(f"More than {_MAX_DISCARDED_FRAMES} frames were discarded while waiting for an answer")

    def response_overhead(self) -> int:
        """Number of envelope bytes added to an encrypted application response."""
        if isinstance(self.session, Sec2Session):
            return D2H_OVERHEAD
        if isinstance(self.session, LegacySession):
            # Legacy CCM keeps the two-byte opcode and adds nonce, length and tag.
            return LegacySession.ENCRYPTED_RESPONSE_MIN_LEN - 2
        return 0

    def start_payload_limit(self) -> int:
        """The largest plaintext START command (opcode included) the current session can carry.

        Inside a session it is the session's encrypted chunk budget, which depends on the scheme
        (2.x and SEC2 both 154 today); without one, ``MAX_START_PAYLOAD``.
        """
        return self.session.direct_chunk_size if self.session is not None else MAX_START_PAYLOAD

    def direct_chunk_size(self, max_frame: int | None = None) -> int:
        """Data bytes per 0x71 DIRECT_WRITE chunk for the current session and transport.

        Encrypted BLE session -> ENCRYPTED_CHUNK_SIZE (154); plain BLE ->
        CHUNK_SIZE (230); a large-frame LAN transport -> ``max_frame - 2`` (the
        2-byte opcode header), e.g. 4092 for a 4094-byte payload / 4096-byte
        wire frame.
        """
        if self.session is not None:
            size = self.session.direct_chunk_size
        elif self.transport.max_frame > DEFAULT_MAX_FRAME:
            size = self.transport.max_frame - 2
        else:
            size = CHUNK_SIZE
        # DIRECT DATA has one fewer header byte than PIPE DATA.
        return size if max_frame is None else min(size, self.pipe_data_size(max_frame) + 1)

    def pipe_data_size(self, frame_eff: int) -> int:
        """Chunk data capacity for a pipe frame at ``frame_eff`` bytes.

        Encrypted: frame_eff - CCM envelope (31) - seq (1) = 212 @ 244.
        Plaintext: frame_eff - PIPE_FRAME_OVERHEAD (cmd 2 + seq 1) = 241 @ 244.
        """
        if self.session is not None:
            return self.session.pipe_data_size(frame_eff)
        return frame_eff - PIPE_FRAME_OVERHEAD
