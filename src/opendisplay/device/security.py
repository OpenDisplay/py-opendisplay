"""Device security on the new surface: ``Device.security`` and the scheme choice at connect.

On entry, ``establish`` reads the firmware version and, on firmware 3.0, READ_IDENT and SEC_STATUS
**before any handshake**, then picks the scheme (pieces 2b/3 findings):

- firmware 2.x with a key: the 2.x handshake, as ``OpenDisplayDevice`` always did. Firmware_Silabs
  2.x with encryption on answers even the version read only inside a session, so there the
  handshake runs first (``open_legacy_session``);
- firmware 3.0 without the SEC2 module (READ_IDENT SEC_V2 = 0, § 13.6): no SEC_STATUS, which such
  a build does not know; the device is open;
- firmware 3.0, claimed: SEC2 with the given key and the store's keys, at most three (§ 8.8);
- firmware 3.0, unclaimed: no handshake; the device is open.

A migrated 2.x key (``dflags.KEY_LEGACY``) is rotated to a device-generated key right after the
first session when a key store can keep the new key, unless the caller opts out (§ 10.5).
"""

from __future__ import annotations

import logging
from collections.abc import Iterator
from contextlib import contextmanager
from threading import Event
from typing import TYPE_CHECKING, Final, Literal

from .. import redraw
from ..credentials import DeviceKey, LegacyKey
from ..sec2 import claim as claim_protocol
from ..sec2 import wire
from ..sec2.claim import ClaimFlow, OwnershipUnconfirmed
from ..sec2.errors import (
    DeviceLockedError,
    Sec2AuthFailedError,
    Sec2Error,
    Sec2KeyRequiredError,
    Sec2UidRequiredError,
    Sec2UncorrelatedRefusal,
    SecErr,
)
from ..sec2.kdf import key_hierarchy
from ..sec2.keys import rotate_key, unclaim
from ..sec2.keystore import (
    MAX_TRY,
    ClaimStore,
    JsonFileKeyStore,
    KeyStore,
    OwnerStore,
    PendingClaim,
    owner_slot,
    prepare_owner_update,
    promotion_check,
)
from ..sec2.session import Sec2Session, authenticate
from ..sec2.wire import SecState, SecStatus
from ..transport import TcpTransport
from ..transport.connection import disconnect_link

if TYPE_CHECKING:
    from ..models.ident import DeviceIdent
    from ..transport import Transport
    from .api import ConfigView
    from .channel import SecureChannel
    from .facade import OpenDisplayDevice

_LOGGER = logging.getLogger(__name__)
_SEC2_MIN_MAJOR: Final = 3


def _owner_record(store: KeyStore, uid: bytes) -> str | None:
    """The store index of the verified owner record for ``uid``, if there is one."""
    bound = store.owner_index(uid) if isinstance(store, JsonFileKeyStore) else None
    slot = owner_slot(uid)
    if bound is None and isinstance(store, OwnerStore) and store.uid(slot) == uid:
        bound = slot
    return bound


def lan_psk(credential: bytes | None, store: KeyStore | None, uid: bytes | None, mac: str | None) -> bytes | None:
    """The TLS-PSK of a claimed firmware 3.0 display: K_lan, from its device key and its UID.

    The UID is ``uid``, or the one stored with the owner key under ``mac``. A key of unknown
    scheme is a device key only when the UID is known. ``None`` means a 2.x key, whose PSK
    ``OpenDisplayDevice`` derives.

    Raises:
        Sec2UidRequiredError: No UID is available.
        Sec2Error: ``uid`` is not the one in the stored record.
        Sec2KeyRequiredError: There is no device key for the display.
    """
    if isinstance(credential, LegacyKey):
        return None
    index = None
    if store is not None and mac:
        # mDNS gives the address in lower case, BLE backends in upper case.
        names = (mac, mac.upper(), mac.lower())
        index = next((name for name in names if store.uid(name) or store.keys_to_try(name)), None)
    stored = store.uid(index) if store is not None and index else None
    if uid is not None and stored not in (None, uid):
        raise Sec2Error(f"The given UID is not the UID stored with the key for {mac}. Check which display this is")
    uid = uid if uid is not None else stored
    if uid is None:
        if credential is not None and not isinstance(credential, DeviceKey):
            return None
        raise Sec2UidRequiredError(
            "TLS to a claimed display needs its 8-byte UID. Pass uid= (dev.security.status.uid over Bluetooth), "
            "or key_store= and mac= if the store keeps its key under that address"
        )
    keys = [bytes(credential)] if credential is not None else []
    if store is not None and not keys:
        for name in filter(None, (_owner_record(store, uid), index)):
            keys.extend(store.keys_to_try(name))
    if not keys:
        raise Sec2KeyRequiredError(0)
    return key_hierarchy(keys[0], uid).k_lan


class SecurityView:
    """The device's security state and the operations on it (claim, rotate, unclaim)."""

    def __init__(
        self,
        legacy: OpenDisplayDevice,
        *,
        credential: bytes | None = None,
        key_store: KeyStore | None = None,
        pending_claim: PendingClaim | None = None,
        rotate_legacy_key: bool = True,
    ) -> None:
        self._legacy = legacy
        if pending_claim and (credential is not None or not isinstance(key_store, ClaimStore)):
            raise ValueError("Recovery requires the original claim store without an explicit key")
        self._pending_claim = pending_claim
        self._credential = credential
        self._store = key_store
        self._rotate_legacy_key = rotate_legacy_key
        self._status: SecStatus | None = None
        self._key: bytes | None = None
        self._uid: bytes | None = None
        self._legacy_session_open = False
        self._claim_flow: ClaimFlow | None = None
        self._claim_opening = False
        self._selected_at: float | None = None
        self._expected_uid: bytes | None = None
        self._slot: str | None = None
        #: The device's ``ConfigView`` (set by ``Device``): whether the panel shows the key.
        self.config_view: ConfigView | None = None

    # ── state ────────────────────────────────────────────────────────────────

    @property
    def status(self) -> SecStatus | None:
        """The last SEC_STATUS read (firmware 3.0), ``None`` on 2.x. Advisory: unauthenticated."""
        return self._status

    @property
    def sec2_session_open(self) -> bool:
        """Whether a SEC2 session is open on this connection."""
        return isinstance(self._channel().session, Sec2Session)

    @property
    def over_lan(self) -> bool:
        """Whether this is a LAN connection: claiming and key changes run over Bluetooth only."""
        return isinstance(self._transport(), TcpTransport)

    @property
    def connected_as_owner(self) -> bool:
        """Whether the display is claimed and this connection proved its key: in a SEC2 session, or by LAN TLS.

        The reported state alone is not enough: anything on plain LAN can report a claimed display,
        and the WiFi password and FindMy keys go only to a connection that is encrypted to the owner.
        """
        if self.sec2_session_open:
            return True
        claimed = self._status is not None and self._status.state == SecState.CLAIMED
        transport = self._transport()
        return claimed and isinstance(transport, TcpTransport) and transport.tls

    async def refresh_status(self) -> SecStatus:
        """Read SEC_STATUS again."""
        self._status = await self._legacy.read_sec_status()
        if self._status.eligibility == wire.Eligibility.CHECKING_STORAGE:
            raise Sec2Error("Checking storage. Reconnect later to resume recovery")
        return self._status

    # Device wraps OpenDisplayDevice until piece 7 inverts the two; these are its internals.
    def _channel(self) -> SecureChannel:
        return self._legacy._channel  # pylint: disable=protected-access

    def _transport(self) -> Transport:
        return self._legacy._conn  # pylint: disable=protected-access

    def _name(self) -> str:
        return self._legacy.device_name or self._legacy.mac_address

    async def _authenticate(self, key: bytes, uid: bytes) -> Sec2Session:
        """HELLO/FINISH, retried after a display pass that answers BUSY."""
        keys = self._legacy._redraw_keys()  # pylint: disable=protected-access
        check = promotion_check.get()
        return await redraw.retry_busy(lambda: authenticate(self._transport(), key, uid, require_link=check), *keys)

    def _note_redraw(self) -> None:
        redraw.mark_redrawing(*self._legacy._redraw_keys())  # pylint: disable=protected-access

    def _key_shown(self) -> bool:
        config = self.config_view.cached if self.config_view is not None else None
        security = getattr(config, "security_config", None)
        return bool(security is not None and security.show_key_on_screen)

    # ── connect ──────────────────────────────────────────────────────────────

    async def open_legacy_session(self) -> bool:
        """Run the 2.x handshake with the given key; ``False`` when there is no 2.x key to use.

        Never over LAN: the device trusts frames there by origin (TLS or plaintext), and the
        handshake would encrypt them a second time.
        """
        if self._credential is None or isinstance(self._credential, DeviceKey):
            return False
        if isinstance(self._transport(), TcpTransport):
            return False
        await self._legacy.authenticate(bytes(self._credential))
        self._legacy_session_open = True
        return True

    async def establish(self, firmware_major: int, ident: DeviceIdent | None = None) -> None:
        """Pick and open the security scheme for this connection (called on entry).

        ``ident`` is the READ_IDENT answer on firmware 3.0, ``None`` when the device sent none.

        Without an answer and without a key, the display is treated as open and SEC_STATUS is not
        sent (opendisplay_protocol.h § 11.2(4)): security is signalled by IDENT flags, the
        advertisement and refusal frames, which still stop a command on a display that is not open
        (``AuthenticationRequiredError``, ``ClaimModeError``). A key asks for SEC_STATUS anyway, so a
        claimed display whose answer was lost still gets its session. A third-party display
        (``fw_target`` 0x80) is never given the 2.x handshake: its 0x0043 version is its own.
        """
        self._claim_flow = None
        self._selected_at = None
        self._expected_uid = None
        self._status = None
        self._slot = None
        if self._pending_claim:
            with self._live_operation():
                await self._recover(self._pending_claim)
            return
        third_party = ident is not None and ident.third_party
        if firmware_major < _SEC2_MIN_MAJOR and not third_party:
            if not self._legacy_session_open:
                await self.open_legacy_session()
            return
        if ident is None and self._credential is None:
            _LOGGER.debug("No identity and no key: treating the display as open, not asking SEC_STATUS")
            return
        if ident is not None and ident.sec2 is False:
            if self._credential is not None:
                _LOGGER.warning("The display has no SEC2 module and is open; the key passed to connect() is not used")
            return
        status = await self.refresh_status()
        if status.state == SecState.LOCKED:
            raise DeviceLockedError(
                0x54, 0, int(SecErr.LOCKED), "The display is locked; factory-reset it (five quick power cycles)."
            )
        if status.state != SecState.CLAIMED:
            if self._credential is not None:
                _LOGGER.warning("The display is unclaimed and open; the key passed to connect() is not used")
            return
        transport = self._transport()
        if isinstance(transport, TcpTransport):
            # § 12: SEC2 sessions are BLE only. On LAN the TLS handshake proves the owner's key.
            if not transport.tls:
                _LOGGER.warning(
                    "This claimed display refuses most commands over plain LAN; connect with tls=True and its key"
                )
            return
        await self._open_session(status)
        if status.key_legacy and self._rotate_legacy_key:
            if self._store is None:
                _LOGGER.warning(
                    "The display's key was migrated from firmware 2.x; not rotating it without a key store "
                    "that can keep the new key"
                )
            else:
                await self.rotate_key()

    @contextmanager
    def _live_operation(self) -> Iterator[None]:
        """Retire store operations even when cancellation leaves its worker running."""
        retired = Event()
        channel = self._channel()
        identity = channel.link_identity
        selected = self._selected_at

        def check() -> None:
            if (
                retired.is_set()
                or channel is not self._channel()
                or (selected is not None and claim_protocol.claim_time() >= selected + 180)
            ):
                raise Sec2Error("Recovery operation ended")
            channel.require_link(identity)

        token = promotion_check.set(check)
        try:
            check()
            yield
            check()
        finally:
            retired.set()
            promotion_check.reset(token)

    async def _recover(self, record: PendingClaim) -> None:
        """Explicitly verify even a transaction outside the ordinary three-key budget."""
        store = self._store
        if not isinstance(store, ClaimStore) or getattr(self._transport(), "direct_ble", False) is not True:
            raise Sec2Error("Pending claim recovery needs the original store and BLE")
        channel = self._channel()
        identity = channel.link_identity
        status = await self.refresh_status()
        if (
            status.sec_ver != wire.VERSION
            or status.uid != record.uid
            or status.state != SecState.CLAIMED
            or (selected := next((item for item in store.pending_claims(record.uid) if item == record), None)) is None
        ):
            raise Sec2Error("No matching pending claim on this display")
        channel.require_link(identity)
        session = await self._authenticate(record.key, record.uid)
        channel.require_link(identity)
        await claim_protocol.store_call(store.promote_claim, selected)
        promotion_check.get()()
        self._slot = owner_slot(record.uid)
        self._install(session, record.key, record.uid)

    async def _open_session(self, status: SecStatus) -> None:
        with self._live_operation():
            await self._login(status)

    async def _login(self, status: SecStatus) -> None:
        uid, store = status.uid, self._store
        if isinstance(store, ClaimStore) and self._credential is None and store.pending_claims(uid):
            await self._resume(store, uid)
            return
        name = self._name()
        update = prepare_owner_update(store, name, uid) if store is not None else None
        pending = store.pending_claims(uid) if isinstance(store, ClaimStore) else []
        keys: list[bytes] = []
        if self._credential is not None and not isinstance(self._credential, LegacyKey):
            keys.append(bytes(self._credential))
        if store is not None:
            name, bound_keys, named_keys = self._saved_keys(store, uid)
            keys.extend([*bound_keys, *(record.key for record in pending), *named_keys])
        keys = list(dict.fromkeys(keys))[:MAX_TRY]
        for key in keys:
            try:
                session = await self._authenticate(key, uid)
            except Sec2AuthFailedError:
                continue
            if store is not None:
                record = next((item for item in pending if item.key == key), None)
                if record and isinstance(store, ClaimStore):
                    await claim_protocol.store_call(store.promote_claim, record)
                    name = owner_slot(uid)
                elif update is not None:
                    update(name, key)
                self._slot = name
            promotion_check.get()()
            self._install(session, key, uid)
            return
        raise Sec2KeyRequiredError(len(keys))

    def _saved_keys(self, store: KeyStore, uid: bytes) -> tuple[str, list[bytes], list[bytes]]:
        """The record to update for ``uid``, its keys, and the keys under the display's name.

        A named legacy record may have been bound to a different display. It is never used or
        overwritten on a label collision.
        """
        name = self._name()
        bound = _owner_record(store, uid)
        named: list[bytes] = []
        if name != bound and not name.startswith("uid:") and store.uid(name) in (None, uid):
            named = store.keys_to_try(name)
        elif not bound:
            name = owner_slot(uid)
        return bound or name, store.keys_to_try(bound) if bound else [], named

    def _keys_outside_pass(self, store: ClaimStore, uid: bytes) -> tuple[str, list[bytes]]:
        """Saved keys that a recovery pass never holds: an unfinished rotation or an import.

        The pass covers the confirmed owner and the pending claims. Repeating those needs an
        explicit restart.
        """
        index, bound_keys, named_keys = self._saved_keys(store, uid)
        covered = {record.key for record in store.pending_claims(uid)}
        if isinstance(store, JsonFileKeyStore):
            covered.add(store.confirmed(index) or b"")
        return index, [key for key in dict.fromkeys(bound_keys + named_keys) if key not in covered][:MAX_TRY]

    async def _resume(self, store: ClaimStore, uid: bytes) -> None:
        update = prepare_owner_update(store, self._name(), uid)
        channel = self._channel()
        identity = channel.link_identity
        tried = 0
        refused: set[bytes] = set()
        while tried < MAX_TRY:
            step = await claim_protocol.store_call(store.recovery_step, uid)
            if step is None:
                break
            channel.require_link(identity)
            tried += 1
            try:
                session = await authenticate(self._transport(), step.key, uid, require_link=promotion_check.get())
            except Sec2UncorrelatedRefusal:
                promotion_check.get()()
                await claim_protocol.store_call(store.pause_recovery, step)
                raise
            except Sec2AuthFailedError:
                channel.require_link(identity)
                await claim_protocol.store_call(store.advance_recovery, step)
                refused.add(step.key)
                continue
            channel.require_link(identity)
            index = await claim_protocol.store_call(store.confirm_recovery, step)
            promotion_check.get()()
            if not index or store.uid(index) != uid:
                raise Sec2Error("Recovery did not identify the verified owner record")
            self._slot = index
            self._install(session, step.key, uid)
            return
        if tried == MAX_TRY and await claim_protocol.store_call(store.recovery_step, uid) is not None:
            raise OwnershipUnconfirmed("Ownership unconfirmed. Reconnect to continue recovery")
        # The pass is exhausted. Spend what is left of the budget on the other saved keys.
        index, keys = self._keys_outside_pass(store, uid)
        keys = [key for key in keys if key not in refused]
        for key in keys[: MAX_TRY - tried]:
            try:
                session = await self._authenticate(key, uid)
            except Sec2AuthFailedError:
                continue
            update(index, key)
            promotion_check.get()()
            self._slot = index
            self._install(session, key, uid)
            return
        if len(keys) > MAX_TRY - tried:
            raise OwnershipUnconfirmed("Ownership unconfirmed. Reconnect to try the other saved keys")
        raise OwnershipUnconfirmed("Ownership unconfirmed. Explicit recovery required for another pass")

    def _install(self, session: Sec2Session, key: bytes, uid: bytes) -> None:
        channel = self._channel()
        channel.session = session
        self._key, self._uid = key, uid

        async def renew() -> None:
            channel.session = await self._authenticate(key, uid)

        channel.renew = renew

    # ── operations ───────────────────────────────────────────────────────────

    def _known(self, uid: bytes | None) -> bool:
        store = self._store
        if self._credential is not None:
            return True
        if not isinstance(store, OwnerStore):
            return False
        if uid is None:
            return (
                store.has_credentials()
                if isinstance(store, JsonFileKeyStore)
                else bool(store.keys_to_try(self._name()))
            )
        slot = owner_slot(uid)
        if store.keys_to_try(slot) or (isinstance(store, ClaimStore) and store.pending_claims(uid)):
            return True
        if isinstance(store, JsonFileKeyStore) and store.owner_index(uid):
            return True
        return store.uid(self._name()) == uid and bool(store.keys_to_try(self._name()))

    async def prepare_selection(
        self, selected_at: float, uid: bytes | None = None, recovery: Literal["restart", "next"] | None = None
    ) -> None:
        """Check only the selected UID when the caller already knows it."""
        self._claim_flow = None
        self._selected_at = selected_at
        self._expected_uid = uid
        self._status = None
        if getattr(self._transport(), "direct_ble", False) is not True:
            raise Sec2Error("Claiming requires a BLE connection")
        if not recovery and not self._known(uid):
            return
        status = await self.refresh_status()
        if uid is not None and uid != status.uid:
            raise Sec2Error("Selected display changed")
        if status.state == SecState.LOCKED:
            raise DeviceLockedError(0x54, 0, int(SecErr.LOCKED), "Display locked")
        if recovery:
            store = self._store
            if (
                status.state != SecState.CLAIMED
                or not isinstance(store, ClaimStore)
                or self._credential is not None
                or not store.pending_claims(status.uid)
            ):
                raise Sec2Error("Recovery needs a claimed display and saved candidates")
            with self._live_operation():
                step = await claim_protocol.store_call(
                    store.recovery_step, status.uid, restart=recovery == "restart", paused_only=recovery == "next"
                )
                if recovery == "next":
                    if step is None:
                        raise Sec2Error("No paused recovery candidate")
                    promotion_check.get()()
                    await claim_protocol.store_call(store.advance_recovery, step)
                await self._resume(store, status.uid)
        elif status.state == SecState.CLAIMED:
            await self._open_session(status)

    async def claim(self, *, selected_at: float, expected_uid: bytes | None = None) -> ClaimFlow:
        """Select once. Supply claim_time() captured before opening the link."""
        if not isinstance(self._store, ClaimStore):
            raise ValueError("Claiming needs a durable key store")
        if self._selected_at is not None and selected_at != self._selected_at:
            raise Sec2Error("The original selection time cannot change")
        if self._claim_opening or self._claim_flow is not None:
            raise Sec2Error("A claim flow already owns this link")
        transport = self._transport()
        channel = self._channel()
        identity = channel.link_identity

        def check() -> None:
            channel.require_link(identity)
            if (
                self._channel() is not channel
                or channel.session is not None
                or getattr(transport, "direct_ble", False) is not True
            ):
                raise Sec2Error("Claiming requires an unencrypted BLE connection")

        check()
        self._claim_opening = True
        try:
            if self._expected_uid is not None:
                if expected_uid is not None and self._expected_uid != expected_uid:
                    raise Sec2Error("Selected display changed")
                expected_uid = self._expected_uid
            if self._status is None and expected_uid is not None and self._known(expected_uid):
                await self.prepare_selection(selected_at, expected_uid)
                if self.sec2_session_open:
                    raise Sec2Error("Ownership verified. This display is already claimed")
            status = self._status
            check()
            if status is not None:
                if expected_uid is not None and status.uid != expected_uid:
                    raise Sec2Error("Selected display changed")
                if (
                    status.sec_ver != wire.VERSION
                    or status.eligibility != wire.Eligibility.ELIGIBLE
                    or status.session_active
                ):
                    raise Sec2Error("Claiming needs an eligible unclaimed R13 display")
                expected_uid = status.uid

            def install(session: Sec2Session, key: bytes, uid: bytes) -> None:
                check()
                self._slot = owner_slot(uid)
                self._install(session, key, uid)

            flow = ClaimFlow(
                transport,
                self._store,
                expected_uid,
                require_link=check,
                transaction=self._legacy._transaction,  # pylint: disable=protected-access
                on_session=install,
                selected_at=selected_at,
            )
            self._claim_flow = flow
            return flow
        finally:
            self._claim_opening = False

    async def abort_claim(self) -> None:
        """Cancel a selection if input ends without a submission."""
        if self._claim_flow is not None:
            await self._claim_flow.abort()

    async def close_claim(self) -> bool:
        """Retire a selected link once, including failed preflight and ordinary recovery."""
        flow = self._claim_flow
        if flow is not None and flow.phase != claim_protocol.Phase.VERIFIED:
            await flow.abort()
            return True
        if flow is not None:
            remaining = flow.remaining
        elif self._selected_at is not None:
            remaining = max(0.0, self._selected_at + 180 - claim_protocol.claim_time())
        else:
            return False
        self._channel().reset()
        await disconnect_link(self._transport(), remaining)
        return True

    def _refuse_over_lan(self, operation: str) -> None:
        if self.over_lan:
            raise Sec2Error(f"{operation} runs over Bluetooth only. Connect to the display over Bluetooth")

    async def rotate_key(self) -> bytes:
        """Replace the device key with a new device-generated one (needs a SEC2 session and a store)."""
        self._refuse_over_lan("Rotating the key")
        if self._store is None or self._key is None or self._uid is None:
            raise ValueError("Rotating a key needs an open SEC2 session and a key store")
        uid = self._uid

        async def reauthenticate(key: bytes) -> Sec2Session:
            session = await self._authenticate(key, uid)
            promotion_check.get()()
            self._install(session, key, uid)
            return session

        new_key = await rotate_key(
            self._channel(), self._store, self._slot or self._name(), uid, reauthenticate=reauthenticate
        )
        if self._key_shown():
            self._note_redraw()  # the boot screen is redrawn with the new key (SECURITY_V2 § 10.7)
        _LOGGER.warning("The key of %s was rotated; other clients that use this display need the new key", self._name())
        return new_key

    async def unclaim(self) -> None:
        """Remove the device's key: it becomes unclaimed and open (needs a SEC2 session)."""
        self._refuse_over_lan("Unclaiming")
        if self._store is None:
            raise ValueError("Unclaiming needs the key store that holds the key")
        await unclaim(self._channel(), self._store, self._slot or self._name())
        self._key = self._uid = None

    async def use_without_key(self) -> None:
        """End claim mode and use the display without a key (it reboots into normal mode)."""
        transport = self._transport()
        await transport.write_command(wire.value(0x55, 5, b""), response=True)
        wire.reply(await transport.read_response(), 0x55, {5: 0})
        self._note_redraw()  # claim mode ends: the device reboots into normal mode
