"""Exceptions for opendisplay package."""

from __future__ import annotations

from enum import IntEnum
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .models.stores import StoreCommand


class OpenDisplayError(Exception):
    """Base exception for all opendisplay errors."""

    pass


class OpenDisplayConnectionError(OpenDisplayError):
    """Transport-neutral connection failure.

    Superclass for connection errors on any transport (BLE or TCP/LAN). Callers
    that don't care which transport failed should catch this; BLE-specific code
    can still catch the ``BLEConnectionError`` subclass. Named to avoid shadowing
    the builtin ``ConnectionError``.
    """

    pass


class OpenDisplayTimeoutError(OpenDisplayError):
    """Transport-neutral operation timeout.

    Superclass for read/connect timeouts on any transport. Named to avoid
    shadowing the builtin ``TimeoutError``.
    """

    pass


class BLEConnectionError(OpenDisplayConnectionError):
    """BLE connection failed."""

    pass


class BLETimeoutError(OpenDisplayTimeoutError):
    """Operation timed out."""

    pass


class ProtocolError(OpenDisplayError):
    """Protocol communication error."""

    pass


class RefreshTimeoutError(ProtocolError):
    """Display refresh timed out (device sent 0x74) after the image was delivered.

    Distinct from other ProtocolErrors because it fires *after* the transfer
    completed: the device already cleared its displayed etag, so callers must
    not treat it as a cleanly-aborted transfer (e.g. the pipe-partial path
    re-raises instead of falling back to a full upload).
    """

    pass


class ConfigParseError(ProtocolError):
    """Failed to parse device configuration."""

    pass


class NoStoredConfigError(ProtocolError):
    """The device has no configuration stored (READ_CONFIG answered with an error frame).

    Normal for a freshly flashed device, and for firmware 3.0 after an install that erased
    the config: the device is reachable but cannot drive a display until a config is written.
    """

    def __init__(
        self, message: str = "Device has no stored configuration (READ_CONFIG returned an error frame)"
    ) -> None:
        super().__init__(message)


class TruncatedConfigError(ConfigParseError):
    """Device stopped sending config chunks before the advertised length.

    Raised during interrogate() when a config-read transfer stalls — a chunk
    read times out mid-transfer, or the device sends an empty chunk making no
    progress toward the total length — instead of hanging or returning a
    partial config.
    """

    pass


class InvalidResponseError(ProtocolError):
    """Device returned invalid response."""

    pass


class AuthenticationError(ProtocolError):
    """Base class for authentication errors."""

    pass


class AuthenticationFailedError(AuthenticationError):
    """Authentication was attempted but rejected by the device.

    Raised when the device returns a bad-key or rate-limit status during the
    challenge-response handshake. The configured key is likely wrong.
    """

    pass


class AuthenticationSessionExistsError(AuthenticationError):
    """Device still has an active session from a previous connection.

    Raised when the device returns status 0x02 in the step-1 challenge response.
    The caller should retry the authentication request to get a fresh challenge.
    """

    pass


class AuthenticationRequiredError(AuthenticationError):
    """Command rejected because no authenticated session exists.

    Raised when the device returns 0xFE — encryption is enabled but no session
    has been established. Either no key was provided or the session expired.
    """

    pass


class IntegrityCheckError(ProtocolError):
    """Device rejected a command because its decrypt/integrity check failed.

    Raised when the firmware returns the 3-byte frame ``{0x00, cmd, 0xFF}``.
    The encrypted command was received but failed AES-GCM decryption or tag
    verification (e.g. a dropped/corrupted packet), so the firmware did NOT
    execute it. The command must be retried, not treated as acknowledged.
    """

    pass


class ClaimModeError(ProtocolError):
    """The display is in claim mode and refused the command: ``[FF][cmd][FD]``.

    Setup is in progress (a first flash, or the claim gesture): the display takes no upload until
    it is claimed or claim mode times out (up to 10 minutes). Try again later, or claim it.
    """

    def __init__(self, command: int) -> None:
        super().__init__(
            f"The display is in claim mode (setup in progress) and refused command 0x{command:04x}; "
            "try again later, or claim it"
        )
        self.command = command


class FrameTooLongError(ProtocolError):
    """The display refused a frame over its size limit: ``[FF][cmd][FE]`` (a client bug).

    A display takes frames up to 244 bytes over BLE (opendisplay_protocol.h § 11.1(2)).
    """

    def __init__(self, command: int) -> None:
        super().__init__(f"The display refused command 0x{command:04x}: the frame was longer than it takes")
        self.command = command


class Sec2RequiredError(AuthenticationError):
    """A firmware 3.0 device refused the 2.x handshake: it speaks SEC2 (auth status 0x05).

    Connect with ``opendisplay.connect(..., key_store=...)`` or a ``DeviceKey`` instead.
    """

    def __init__(
        self,
        message: str = (
            "This display runs firmware 3.0 and needs a SEC2 session; the 2.x handshake is refused. "
            "Use opendisplay.connect() with its device key or a key store."
        ),
    ) -> None:
        super().__init__(message)


class NeedsMigrationError(ProtocolError):
    """The device refused an upload because it has no usable drive data for its display.

    Firmware 3.0 drives a panel from data in the config. A config written by a client that
    does not know those packets leaves the device unable to draw until one that includes
    them is written.
    """

    def __init__(
        self,
        message: str = (
            "The device has no drive data for its display (firmware 3.0 needs a migrated config); "
            "write a config that includes the panel's drive packets."
        ),
    ) -> None:
        super().__init__(message)


class PanelBusyError(ProtocolError):
    """The device refused an upload because the panel was still busy. Transient: retry."""

    def __init__(
        self, message: str = "The panel was still busy when the upload started; retry in a few seconds."
    ) -> None:
        super().__init__(message)


class SlotStoreNotSupportedError(ProtocolError):
    """The device does not implement the requested image slot store feature."""


class ActionRunnerNotSupportedError(ProtocolError):
    """The device does not implement the action runner."""


class SlotStoreStartError(ProtocolError):
    """An armed START could not open its slot or spent an invalidated arm."""


class DriveModeUnavailableError(InvalidResponseError):
    """The requested mode index is absent from the device's active drive set (START code 0x03).

    The stored config may have changed since the host read it.
    """

    def __init__(self, mode: str | int) -> None:
        self.mode = mode
        super().__init__(
            f"The device has no drive mode '{mode}' for the fitted panel (0x03); "
            "the stored config may have changed since it was read."
        )


class DriveModeSubstitutedError(ProtocolError):
    """The device runs another drive mode than the one asked for, so the encoded frames do not fit.

    Nothing was sent after the START. The caller decides what to upload instead.
    """

    def __init__(self, requested: str, actual: int, temp_c: int | None) -> None:
        self.requested = requested
        self.actual = actual
        self.temp_c = temp_c
        at = f" at {temp_c} °C" if temp_c is not None else ""
        super().__init__(f"The device runs drive mode {actual} instead of '{requested}'{at}; nothing was uploaded.")


class DriveModeTemperatureError(ProtocolError):
    """The device refused a drive mode because the panel temperature is outside the mode's window."""

    def __init__(self, mode: str | int, temp_min_c: int | None = None, temp_max_c: int | None = None) -> None:
        self.mode = mode
        self.temp_min_c = temp_min_c
        self.temp_max_c = temp_max_c
        window = f" ({temp_min_c} to {temp_max_c} °C)" if temp_min_c is not None and temp_max_c is not None else ""
        super().__init__(f"The panel temperature is outside drive mode '{mode}''s window{window}.")


class DriveEtagMismatchError(InvalidResponseError):
    """The device refused a drive write whose etag claim is not what the panel shows (0x09).

    Nothing was drawn and the device cleared its etag, so a write without a claim goes through.
    """


class DriveSequenceUnsupportedError(ProtocolError):
    """The drive mode's sequence uses an escape this firmware does not implement (refused at START)."""

    def __init__(
        self, message: str = "This firmware cannot run the drive mode's sequence (unsupported escape)."
    ) -> None:
        super().__init__(message)


class ConfigWriteBusyError(ProtocolError):
    """The device did not store a config because a display pass was running. Transient: retry."""

    def __init__(
        self,
        message: str = "The device is refreshing its display and did not store the config; retry after the refresh.",
    ) -> None:
        super().__init__(message)


class ConfigClearError(ProtocolError):
    """The device refused or failed to erase its stored config (CONFIG_CLEAR 0x0045 NACK).

    A display whose config is read-only answers CONFIG_CLEAR this way too (protocol 2.9).
    """

    def __init__(
        self, message: str = "The device did not erase its config (it may be read-only, or the erase failed)."
    ) -> None:
        super().__init__(message)


class NotPermittedError(OpenDisplayError):
    """The display's firmware does not allow this (opendisplay_protocol.h § 11.7); nothing was sent.

    A third-party display takes plain config packets only, and no presets, drive data or
    OpenDisplay firmware; a read-only OpenDisplay config takes no presets either.
    """


class ConfigReadOnlyError(ProtocolError):
    """The display's config cannot be written: ``[FF][41|42][02][00]`` (protocol 2.9, OD_ERR_CONFIG_READ_ONLY).

    Third-party firmware that does not take config writes, or an OpenDisplay config locked with
    ``firmware_flags`` CONFIG_READ_ONLY (until a factory reset or a reflash). Nothing was stored;
    do not retry.
    """

    def __init__(
        self,
        message: str = (
            "The display's config is read-only (third-party firmware, or a locked config); nothing was stored."
        ),
    ) -> None:
        super().__init__(message)


class ConfigSecretNeedsClaimError(ProtocolError):
    """An unclaimed firmware 3.0 device refused a config that carries a secret; nothing was stored.

    Secrets are a 0x27 key or ``encryption_enabled``, a 0x26 WiFi password, and 0x2D FindMy key
    material (SECURITY_V2.md § 10.4). Claim the device first, or write the config without them.
    """

    def __init__(
        self,
        message: str = (
            "The device is not claimed and does not store secrets (encryption key, WiFi password, "
            "FindMy keys); claim it first, or write the config without them."
        ),
    ) -> None:
        super().__init__(message)


class ConfigKeyMismatchError(ProtocolError):
    """A claimed firmware 3.0 device refused a config whose 0x27 key is neither zero nor its own key."""

    def __init__(
        self,
        message: str = (
            "The config carries an encryption key that is not the device's key; "
            "write it with the key zeroed (the device keeps its own)."
        ),
    ) -> None:
        super().__init__(message)


class NfcWriteError(ProtocolError):
    """Device rejected an NFC_ENDPOINT (0x0083) write with an error frame.

    Raised when the firmware returns ``{0xFF, 0x83, 0xFF, err}``. ``error_code``
    carries the raw firmware error byte (see ``NFC_ERROR_MESSAGES``) so callers
    can distinguish e.g. a too-large record from NFC being disabled in config.
    """

    def __init__(self, message: str, error_code: int | None = None) -> None:
        super().__init__(message)
        self.error_code = error_code


class IdentNotSupportedError(ProtocolError):
    """Device does not implement READ_IDENT (0x0046).

    Firmware before 3.0 (EFR32BG22 before 2.3) does not know the command. Depending on the
    build it stays silent, answers with the 3-byte "session required" frame, or sends a NACK.
    """

    def __init__(
        self,
        message: str = "Device does not answer READ_IDENT (firmware before 3.0 does not implement it)",
        *,
        timed_out: bool = False,
    ) -> None:
        super().__init__(message)
        #: True when the device simply did not answer. Old firmware does that, but so does a
        #: slow or dropping link, so silence alone does not prove the firmware is old.
        self.timed_out = timed_out


class NfcNotSupportedError(ProtocolError):
    """Device did not respond to an NFC_ENDPOINT (0x0083) command.

    Firmware older than the NFC write feature stays silent on unknown opcodes,
    so a missing response is inconclusive rather than a confirmed rejection;
    it could also be a dropped packet. Raised when a write times out waiting
    for any 0x0083 response.
    """

    def __init__(self, message: str = "Device may not support NFC write (no response to NFC command)") -> None:
        super().__init__(message)


class DeepSleepRefusedError(ProtocolError):
    """The device refused CMD_DEEP_SLEEP (0x0053).

    Attributes:
        code: The OD_ERR_DEEP_SLEEP_* code.
        still_awake: True for every code but 0x00 (no deep sleep on this target): the device
            stays awake and reachable, and nothing changed.
    """

    _REASONS = {
        0x00: "deep sleep is not supported on this device",
        0x01: "deep sleep is disabled in its config (deep_sleep_time_seconds is 0)",
        0x02: "it is mains-powered (power_mode is not battery)",
        0x03: "the sleep arguments are out of range",
        0x04: "it could not save the cycle to its config",
    }

    def __init__(self, code: int) -> None:
        self.code = code
        self.still_awake = code != 0x00
        reason = self._REASONS.get(code, f"error 0x{code:02x}")
        awake = "; it is still awake" if self.still_awake else ""
        super().__init__(f"The device refused deep sleep: {reason}{awake}")


class DeepSleepCycleNotSupportedError(OpenDisplayError):
    """The device's firmware has no deep-sleep cycle (the extended CMD_DEEP_SLEEP); nothing was sent.

    Only ESP32 firmware from 3.3.0 on has it. A Silabs BG22 sleeps in EM4 with no timer wake, so
    a cycle there would sleep until someone pressed a button; nRF targets have no deep sleep.
    """


class DeepSleepCycleUnconfirmedError(ProtocolError):
    """An extended CMD_DEEP_SLEEP (0x0053) got no cycle answer.

    A 2-byte ACK means the firmware did not understand the extended form and slept the short
    one-shot; no answer at all can also be an ACK lost as the link dropped. Either way the cycle
    is not known to be in force: read the config (after ``persist``) or watch the next wake.
    """


class ImageEncodingError(OpenDisplayError):
    """Failed to encode image."""

    pass


class FrameLayoutError(ImageEncodingError, ValueError):
    """A refused DisplayConfig frame layout: an undefined value, a reserved bit or byte, or a misfit geometry."""


class OTANotSupportedError(OpenDisplayError):
    """OTA firmware update is not supported for this IC type."""

    pass


class OTAError(OpenDisplayError):
    """Firmware update failed."""

    pass


class FlashNamedPreloadReason(IntEnum):
    """Application refusal codes for FLASH_PRELOAD during multi-pass image storage."""

    IDENTIFICATION_PENDING = 1
    IDENTIFICATION_FAILED = 2
    MODE_UNAVAILABLE = 3
    DESTINATION_UNAVAILABLE = 4
    BUSY = 5
    INSUFFICIENT_RESOURCES = 6
    BACKEND_UNAVAILABLE = 7


class FlashNamedPreloadError(ProtocolError):
    """The device returned a recognized refusal echoing the requested slot and mode."""

    _MESSAGES = {
        FlashNamedPreloadReason.IDENTIFICATION_PENDING: (
            "controller identification was requested. Retry explicitly on the same connection after five seconds"
        ),
        FlashNamedPreloadReason.IDENTIFICATION_FAILED: "controller identification failed or could not finish",
        FlashNamedPreloadReason.MODE_UNAVAILABLE: "the mode, recipe or compatible controller set is unavailable",
        FlashNamedPreloadReason.DESTINATION_UNAVAILABLE: "the requested destination is unavailable",
        FlashNamedPreloadReason.BUSY: "the store is busy. Retry explicitly once the busy condition resolves",
        FlashNamedPreloadReason.INSUFFICIENT_RESOURCES: "the store has insufficient space, memory or time",
        FlashNamedPreloadReason.BACKEND_UNAVAILABLE: "the backend is unavailable, read-only or has a read failure",
    }

    def __init__(self, slot: int, mode: int, reason: FlashNamedPreloadReason) -> None:
        self.slot = slot
        self.mode = mode
        self.reason = reason
        super().__init__(
            f"The device refused PRELOAD for multi-pass image storage at slot {slot} in mode {mode} "
            f"because {self._MESSAGES[reason]}."
        )


class NamedStoreStartError(SlotStoreStartError):
    """The device returned an exact marked START refusal for the requested mode."""

    _MESSAGES = {
        0x01: "bad arguments",
        0x02: "missing or unusable configuration",
        0x03: "mode unavailable",
        0x04: "pass count or uncompressed size mismatch",
        0x05: "unqualified mode or unsupported compression",
        0x07: "unusable sequence or insufficient marker budget",
        0x08: "device busy",
        0x0B: "arm or backend refused",
    }

    def __init__(self, code: int, mode: int) -> None:
        self.code = code
        self.mode = mode
        name = self._MESSAGES.get(code, "unrecognized refusal")
        super().__init__(
            f"The device refused START for multi-pass image storage in mode {mode} with 0x{code:02x} ({name})."
        )


class NamedStoreCommitError(ProtocolError):
    """Multi-pass image storage failed after END was acknowledged."""


class DriveRuntimeError(InvalidResponseError):
    """A live drive stopped after attempting panel operations."""

    def __init__(self, mode: int) -> None:
        self.mode = mode
        super().__init__(f"Live drive mode {mode} failed during panel operations (0x0c).")


class StoreErrorCode(IntEnum):
    """Application refusal codes for qualified image stores."""

    MALFORMED = 0x01
    UNSUPPORTED = 0x02
    UNKNOWN_STORE = 0x03
    UNAVAILABLE = 0x04
    STALE = 0x05
    FORBIDDEN = 0x06
    BUSY = 0x07
    CONFLICT = 0x08
    CAPACITY = 0x09
    IO = 0x0A
    RECOVERY = 0x0B
    CONFIRMATION = 0x0C
    MTU = 0x0D


class StoreDiscoveryRequiredError(ProtocolError):
    """The current connection and session require successful qualified store discovery."""


class StoreNotSupportedError(ProtocolError):
    """The peer refused store discovery or did not advertise a qualified capability."""


class StoreRefusedError(ProtocolError):
    """The peer returned an application NACK echoing the requested STORE subcommand."""

    def __init__(self, command: StoreCommand, code: int) -> None:
        self.command = command
        try:
            self.code: StoreErrorCode | int = StoreErrorCode(code)
        except ValueError:
            self.code = code
        reason = self.code.name if isinstance(self.code, StoreErrorCode) else f"0x{code:02x}"
        super().__init__(f"The device refused STORE {command.name} ({reason}).")
