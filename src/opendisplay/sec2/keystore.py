"""Where SEC2 device keys live: the caller's ``KeyStore`` (SECURITY_V2.md § 8.8).

Per device (full UID for new claims, advertised name for legacy records) a store
keeps one **confirmed** key and a list of **candidates**. The rules, mirrored from the website's
od-keystore.js:

- a key is removed only by :meth:`KeyStore.forget` (an explicit user action, or an authenticated
  unclaim) or when another key has completed an authenticated handshake (:meth:`promote`);
  a refusal, silence or any unauthenticated reply never removes a key;
- :meth:`stage` stores a key that is about to become the device's only key (rotation) and
  proves it is stored before the caller lets the device take it;
- :meth:`keys_to_try` returns at most three keys, the confirmed one first.

Two stores ship: :class:`MemoryKeyStore`, and :class:`JsonFileKeyStore` for the CLI
(``~/.config/opendisplay/keys.json``, mode 0600 on POSIX). Home Assistant implements the protocol on its
config entry.
"""

from __future__ import annotations

import contextlib
import copy
import hashlib
import json
import os
import sys
import tempfile
import time
from collections.abc import Callable, Iterator
from contextvars import ContextVar
from dataclasses import dataclass, field
from pathlib import Path
from threading import Lock
from typing import Any, Final, Protocol, runtime_checkable

from .errors import Sec2StorageError

KEY_LEN: Final = 16
MAX_TRY: Final = 3
FORMAT: Final = 1
DEFAULT_PATH: Final = Path("~/.config/opendisplay/keys.json")


class KeyStore(Protocol):
    """The storage a caller provides for SEC2 device keys."""

    def keys_to_try(self, name: str) -> list[bytes]:
        """At most three keys for ``name``: the confirmed one first, then candidates newest first."""

    def uid(self, name: str) -> bytes | None:
        """The uid stored with the confirmed key (every later handshake uses it, § 4.3)."""

    def add_candidate(self, name: str, key: bytes, source: str) -> None:
        """Remember a key that might work (typed by the user, carried over from 2.x)."""

    def stage(self, name: str, key: bytes, kind: str) -> None:
        """Store a key the device may now hold, and prove it is stored.

        Raises:
            Sec2StorageError: The key is not durably stored; do not confirm the claim or rotation.
        """

    def promote(self, name: str, key: bytes, *, uid: bytes | None = None) -> None:
        """``key`` opened an authenticated session: it is confirmed, and every other key goes."""

    def forget(self, name: str) -> None:
        """Remove every key for ``name`` (explicit user action, or an authenticated unclaim)."""


def owner_slot(uid: bytes) -> str:
    """Reserved device index for a verified full UID."""
    if len(uid) != 8:
        raise ValueError("An owner UID must be eight bytes")
    return "uid:" + uid.hex()


@dataclass(frozen=True)
class PendingClaim:
    """A recoverable credential. Never store the code or PAKE state."""

    uid: bytes
    transaction: bytes = field(repr=False)
    key: bytes = field(repr=False)
    revision: int = field(default=0, compare=False)
    # Direct callers can keep the input object instead of the readback copy.
    # Keep its selection local to the file and out of credential identity.
    _staged: dict[Path, int] = field(default_factory=dict, init=False, repr=False, compare=False)

    def bind(self, path: Path, revision: int) -> None:
        """Associate this input with the revision observed at successful staging."""
        # Restaging produces a fresh readback token. A delayed callback holding
        # this object must retain its first selection for this file.
        self._staged.setdefault(path, revision)

    def selected_revision(self, path: Path) -> int:
        """Return the revision captured at staging or on readback."""
        if not self._staged:
            return self.revision
        try:
            return self._staged[path.resolve()]
        except KeyError as exc:
            raise Sec2StorageError("Claim selected in a different store") from exc

    def __post_init__(self) -> None:
        owner_slot(self.uid)
        _check_key(self.key)
        if len(self.transaction) != 28 or self.transaction[:4] == bytes(4):
            raise ValueError("Invalid claim transaction")


@dataclass(frozen=True)
class RecoveryStep:
    """One selection from the durable pass. The active owner has neither a transaction nor a source."""

    uid: bytes
    revision: int
    key: bytes = field(repr=False)
    transaction: bytes | None = field(repr=False)
    source: str | None = None


def _revision(document: dict[str, Any], slot: str) -> int:
    return int(document.get("revisions", {}).get(slot, 0))


def _owner_revision(document: dict[str, Any], slot: str) -> int:
    return int(document.get("owner_revisions", {}).get(slot, 0))


def _invalidate_pass(document: dict[str, Any], slot: str, *, owner_changed: bool = True) -> None:
    # Appends leave existing selections intact. Replacing an owner also invalidates
    # the active entry of any frozen pass, even if the same key is later restored.
    document.setdefault("revisions", {})[slot] = _revision(document, slot) + 1
    if owner_changed:
        # A cursor move must not suppress a verified rotation or release.
        document.setdefault("owner_revisions", {})[slot] = _revision(document, slot)
    document.get("recovery", {}).pop(slot, None)


@runtime_checkable
class OwnerStore(KeyStore, Protocol):
    """UID-indexed owners and atomic updates, independent of claim recovery."""

    def owner_update(self, name: str, uid: bytes | None) -> OwnerUpdate:
        """Return an atomic update conditional on the current selection still matching."""


@runtime_checkable
class ClaimStore(OwnerStore, Protocol):
    """Additional durable operations for hosts supporting new claims."""

    def check_claim_storage(self) -> None:
        """Fail before START if durable storage is unavailable."""

    def pending_claims(self, uid: bytes) -> list[PendingClaim]:
        """All pending transactions for this UID, newest first."""

    def recovery_step(self, uid: bytes, *, restart: bool = False, paused_only: bool = False) -> RecoveryStep | None:
        """Resume a durable pass. A paused-only lookup never creates or restarts it."""

    def pause_recovery(self, step: RecoveryStep) -> None:
        """Allow one explicit skip after an uncorrelated ordinary FINISH refusal."""

    def advance_recovery(self, step: RecoveryStep) -> None:
        """Persist one cursor advance after checking the selection and revision."""

    def confirm_recovery(self, step: RecoveryStep) -> str:
        """Atomically retire the pass and return the verified owner record index."""

    def stage_claim(self, claim: PendingClaim) -> PendingClaim | None:
        """Atomically retain and read back the exact credential before commit."""

    def promote_claim(self, claim: PendingClaim) -> None:
        """After mutual authentication only, confirm and retire only this transaction."""

    def discard_claim(self, claim: PendingClaim, *, accept_loss_of_access: bool) -> None:
        """Discard exactly one transaction after an explicit warning."""


def _check_key(key: bytes) -> str:
    if len(key) != KEY_LEN:
        raise ValueError(f"A device key is {KEY_LEN} bytes, got {len(key)}")
    return key.hex()


type OwnerUpdate = Callable[[str, bytes | None], None]


def prepare_owner_update(store: KeyStore, name: str, uid: bytes | None) -> OwnerUpdate:
    """Bind a successful handshake, rotation or release to the selected credentials."""
    if isinstance(store, OwnerStore):
        return store.owner_update(name, uid)

    def update(index: str, key: bytes | None) -> None:
        if key is None:
            store.forget(index)
        else:
            store.promote(index, key, uid=uid)

    return update


# asyncio.to_thread copies the calling context. A timed-out worker must recheck
# the live promotion deadline before writing or retiring a recoverable credential.
promotion_check: ContextVar[Callable[[], None]] = ContextVar("promotion_check", default=lambda: None)


class PromotionSnapshot:
    """Share the unpublished path with CLI retirement. Never hold the lock across filesystem I/O."""

    def __init__(self) -> None:
        self._lock = Lock()
        self._path: str | None = None

    def create(self, directory: Path) -> int:
        """Register the private file before any credentials are written."""
        fd, path = tempfile.mkstemp(dir=directory)
        with self._lock:
            self._path = path
        return fd

    def publish(self, destination: Path) -> None:
        """Retirement can occur while syncing the temporary file."""
        with self._lock:
            path = self._path
        if path is None:
            raise Sec2StorageError("Claim promotion retired")
        promotion_check.get()()
        # Replace and unlink compete for the same name. If retirement wins,
        # a delayed replace fails without changing the canonical store.
        os.replace(path, destination)
        with self._lock:
            self._path = None

    def cleanup(self) -> None:
        """On POSIX unlink even while the worker still has the file open."""
        with self._lock:
            path = self._path
        if path is not None:
            # Keep the name available to the retiring CLI if the worker pauses here.
            with contextlib.suppress(FileNotFoundError):
                os.unlink(path)
            with self._lock:
                if self._path == path:
                    self._path = None


promotion_snapshot: ContextVar[PromotionSnapshot | None] = ContextVar("promotion_snapshot", default=None)


class _DocumentKeyStore:
    """The retention rules over one JSON-shaped document; subclasses load and save it."""

    def _load(self) -> dict[str, Any] | None:
        """The stored document, ``None`` when there is none yet."""
        raise NotImplementedError

    def _save(self, document: dict[str, Any]) -> None:
        raise NotImplementedError

    def _document(self) -> dict[str, Any]:
        document = self._load()
        return document if document is not None else {"format": FORMAT, "devices": {}}

    def _record(self, name: str) -> dict[str, Any] | None:
        record = self._document()["devices"].get(name)
        return copy.deepcopy(record) if record is not None else None

    @contextlib.contextmanager
    def _locked(self) -> Iterator[None]:
        yield

    def _update(self, name: str, change: Any) -> None:
        with self._locked():
            self._update_locked(name, change)

    def _update_locked(self, name: str, change: Any, *, owner_change: bool = False) -> None:
        if not name:
            raise ValueError("device name required")
        document = self._document()
        record = document["devices"].get(name) or {"name": name, "uid": None, "confirmed": None, "candidates": []}
        previous = record.get("uid")
        change(record)
        if owner_change:
            for binding in {previous, record.get("uid")} - {None}:
                _invalidate_pass(document, f"uid:{binding}")
        document["devices"][name] = record
        self._save(document)

    def keys_to_try(self, name: str) -> list[bytes]:
        """See :class:`KeyStore`."""
        record = self._record(name)
        if record is None:
            return []
        hexes = ([record["confirmed"]] if record["confirmed"] else []) + [
            c["key"] for c in sorted(record["candidates"], key=lambda c: c["added"], reverse=True)
        ]
        unique = list(dict.fromkeys(hexes))
        return [bytes.fromhex(k) for k in unique[:MAX_TRY]]

    def confirmed(self, name: str) -> bytes | None:
        """The key that last opened a session with ``name``, or ``None``. Not in :class:`KeyStore`."""
        record = self._record(name)
        return bytes.fromhex(record["confirmed"]) if record and record.get("confirmed") else None

    def uid(self, name: str) -> bytes | None:
        """See :class:`KeyStore`."""
        record = self._record(name)
        return bytes.fromhex(record["uid"]) if record and record.get("uid") else None

    def add_candidate(self, name: str, key: bytes, source: str) -> None:
        """See :class:`KeyStore`."""
        hex_key = _check_key(key)

        def change(record: dict[str, Any]) -> None:
            if record["confirmed"] != hex_key and all(c["key"] != hex_key for c in record["candidates"]):
                record["candidates"].append({"key": hex_key, "source": source, "added": time.time_ns()})

        self._update(name, change)

    def stage(self, name: str, key: bytes, kind: str) -> None:
        """See :class:`KeyStore`."""
        hex_key = _check_key(key)

        def change(record: dict[str, Any]) -> None:
            record["candidates"] = [c for c in record["candidates"] if c["key"] != hex_key]
            record["candidates"].append({"key": hex_key, "source": f"pending-{kind}", "added": time.time_ns()})

        self._update(name, change)
        record = self._record(name)
        if record is None or all(c["key"] != hex_key for c in record["candidates"]):
            raise Sec2StorageError("the staged key did not read back")

    def owner_update(self, name: str, uid: bytes | None) -> OwnerUpdate:
        """Guard the verified owner and selected candidate, preserving concurrent imports."""
        slot = owner_slot(uid) if uid is not None else None
        binding = uid.hex() if uid is not None else None

        def owners(devices: dict[str, Any]) -> dict[str, tuple[str | None, str | None]]:
            return {
                index: (record.get("uid"), record.get("confirmed"))
                for index, record in devices.items()
                if (index in (slot, name) or (binding and record.get("uid") == binding))
                and (record.get("uid") or record.get("confirmed"))
            }

        snapshot = self._document()
        selected = snapshot["devices"]
        verified = owners(selected)

        def update(index: str, key: bytes | None) -> None:
            confirmed = _check_key(key) if key is not None else None
            if confirmed and verified.get(index) == (binding, confirmed):
                return
            previous = {c["key"]: c for c in selected.get(index, {}).get("candidates", [])}
            with self._locked():
                document = self._document()
                devices = document["devices"]
                if verified != owners(devices) or (
                    slot and _owner_revision(snapshot, slot) != _owner_revision(document, slot)
                ):
                    return
                record = devices.get(index, {"name": index, "uid": None, "candidates": []})
                current = record["candidates"]
                if confirmed in previous and previous[confirmed] not in current:
                    return
                # Only retire candidates known when the operation began.
                remaining = [c for c in current if previous.get(c["key"]) != c and c["key"] != confirmed]
                if confirmed is None and not remaining:
                    devices.pop(index, None)
                else:
                    record.update(confirmed=confirmed, candidates=remaining)
                    if binding:
                        record["uid"] = binding
                    devices[index] = record
                if slot:
                    _invalidate_pass(document, slot)
                self._save(document)

        return update

    def promote(self, name: str, key: bytes, *, uid: bytes | None = None) -> None:
        """See :class:`KeyStore`."""
        with self._locked():
            self._promote_locked(name, key, uid)

    def _promote_locked(self, name: str, key: bytes, uid: bytes | None) -> None:
        hex_key = _check_key(key)

        def change(record: dict[str, Any]) -> None:
            record["confirmed"] = hex_key
            record["candidates"] = []
            if uid is not None:
                record["uid"] = uid.hex()

        self._update_locked(name, change, owner_change=True)

    def forget(self, name: str) -> None:
        """See :class:`KeyStore`."""
        with self._locked():
            self._forget_locked(name)

    def _forget_locked(self, name: str) -> None:
        document = self._document()
        record = document["devices"].pop(name, None)
        if record is not None:
            if record.get("uid"):
                _invalidate_pass(document, "uid:" + record["uid"])
            self._save(document)

    def __repr__(self) -> str:
        return f"{type(self).__name__}({len(self._document()['devices'])} devices)"


class MemoryKeyStore(_DocumentKeyStore):
    """Keys in memory only: for tests and callers that persist keys themselves."""

    def __init__(self) -> None:
        self._data: dict[str, Any] | None = None

    def _load(self) -> dict[str, Any] | None:
        return copy.deepcopy(self._data)

    def _save(self, document: dict[str, Any]) -> None:
        self._data = copy.deepcopy(document)


def _fsync_directory(path: Path) -> None:
    """Flush ``path`` so that a rename just made in it survives a crash.

    Skipped on Windows, which cannot open a directory with ``os.open`` (it fails with EACCES) and
    has no directory fsync; the file itself has been fsynced before the replace. Elsewhere any
    error propagates.
    """
    if sys.platform == "win32":
        return
    dir_fd = os.open(path, os.O_RDONLY)
    try:
        os.fsync(dir_fd)
    finally:
        os.close(dir_fd)


class JsonFileKeyStore(_DocumentKeyStore):
    """Keys in a JSON file, fsynced and replaced atomically on every change."""

    def __init__(self, path: Path | str = DEFAULT_PATH) -> None:
        self.path = Path(path).expanduser()

    def _load(self) -> dict[str, Any] | None:
        try:
            text = self.path.read_text(encoding="utf-8")
        except FileNotFoundError:
            return None
        except OSError as err:
            raise Sec2StorageError(f"the key store {self.path} is unreadable: {err}") from err
        try:
            document = json.loads(text)
        except ValueError as err:
            raise Sec2StorageError(f"the key store {self.path} is unreadable; refusing to overwrite it") from err
        if not isinstance(document, dict) or document.get("format") != FORMAT:
            raise Sec2StorageError(f"the key store {self.path} has an unknown format; refusing to overwrite it")
        return document

    def _save(self, document: dict[str, Any]) -> None:
        text = json.dumps(document, indent=2, sort_keys=True)
        snapshot = promotion_snapshot.get() or PromotionSnapshot()
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            fd = snapshot.create(self.path.parent)
            with os.fdopen(fd, "w", encoding="utf-8") as file:
                # Retirement may have run before mkstemp returned a path to register.
                promotion_check.get()()
                file.write(text)
                file.flush()
                os.fsync(file.fileno())
            snapshot.publish(self.path)
            _fsync_directory(self.path.parent)
        except OSError as err:
            raise Sec2StorageError(f"the key store {self.path} could not be written: {err}") from err
        finally:
            with contextlib.suppress(OSError):
                snapshot.cleanup()
        if self.path.read_text(encoding="utf-8") != text:
            raise Sec2StorageError(f"the key store {self.path} did not read back")

    @contextlib.contextmanager
    def _locked(self, *, wait: bool = True) -> Iterator[None]:
        # Serialize the entire read-modify-replace cycle, including ordinary rotation.
        # The inode of the JSON file changes on each atomic replace.
        if os.name != "posix":
            yield
            return
        import fcntl

        try:
            self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            fd = os.open(self.path.parent, os.O_RDONLY)
            try:
                fcntl.flock(fd, fcntl.LOCK_EX if wait else fcntl.LOCK_EX | fcntl.LOCK_NB)
                yield
            finally:
                os.close(fd)
        except OSError as exc:
            raise Sec2StorageError("Could not lock or update the credential store") from exc

    def check_claim_storage(self) -> None:
        """Exercise the full durable write path before Start."""
        with self._locked(wait=False):
            document = self._document()
            if not isinstance(document.get("devices"), dict) or not isinstance(
                document.get("pending_claims", {}), dict
            ):
                raise Sec2StorageError("Invalid claim store")
            self._save(document)

    def has_credentials(self) -> bool:
        """Before UID discovery an existing owner or candidate may match the selection."""
        document = self._document()
        return bool(document["devices"] or any(document.get("pending_claims", {}).values()))

    def owner_index(self, uid: bytes) -> str | None:
        """Find a verified UID even if its original named record predates UID indexing."""
        return self._owner_index(self._document(), uid, include_imports=True)

    @staticmethod
    def _owner_index(document: dict[str, Any], uid: bytes, *, include_imports: bool = False) -> str | None:
        slot = owner_slot(uid)
        devices = document["devices"]

        def matches(record: dict[str, Any]) -> bool:
            return record.get("uid") == uid.hex() and (include_imports or bool(record.get("confirmed")))

        if matches(devices.get(slot, {})):
            return slot
        for name, record in devices.items():
            if not name.startswith("uid:") and matches(record):
                return str(name)
        return None

    def pending_claims(self, uid: bytes) -> list[PendingClaim]:
        """Return all pending transactions for one full UID, including after a restart."""
        document = self._document()
        slot = owner_slot(uid)
        rows = document.get("pending_claims", {}).get(slot, [])
        revision = _revision(document, slot)
        pending = [
            PendingClaim(uid, bytes.fromhex(row["transaction"]), bytes.fromhex(row["key"]), revision)
            for row in reversed(rows)
        ]
        path = self.path.resolve()
        for claim in pending:
            claim.bind(path, revision)
        return pending

    def stage_claim(self, claim: PendingClaim) -> PendingClaim:
        """Append without evicting another possibly committed key and bind the live selection."""
        with self._locked(wait=False):
            document = self._document()
            rows = document.setdefault("pending_claims", {}).setdefault(owner_slot(claim.uid), [])
            if any(row["transaction"] == claim.transaction.hex() for row in rows):
                raise Sec2StorageError("Duplicate claim transaction")
            rows.append({"transaction": claim.transaction.hex(), "key": claim.key.hex()})
            self._save(document)
            pending = self.pending_claims(claim.uid)
            if not pending or pending[0] != claim:
                raise Sec2StorageError("Staged claim did not read back")
            claim.bind(self.path.resolve(), pending[0].revision)
            return pending[0]

    def _active(self, document: dict[str, Any], uid: bytes) -> str | None:
        index = self._owner_index(document, uid)
        return document["devices"][index].get("confirmed") if index else None

    def _saved_keys(
        self, document: dict[str, Any], uid: bytes, name: str | None
    ) -> Iterator[tuple[dict[str, Any], bytes]]:
        """Continue beyond the frozen owner and claims, including imports made after exhaustion."""
        slot = owner_slot(uid)
        rows = document.get("pending_claims", {}).get(slot, [])
        if not rows:
            return
        covered = {row["key"] for row in rows}
        covered.add(self._active(document, uid))
        refused = set(document["recovery"][slot].get("refused", []))
        devices = document["devices"]
        # UID slot first, then legacy records bound to this UID, then an unbound label.
        indices = [slot, *(i for i, r in devices.items() if not i.startswith("uid:") and r.get("uid") == uid.hex())]
        if name and not name.startswith("uid:") and name not in indices:
            indices.append(name)
        for index in indices:
            record = devices.get(index)
            if not record or record.get("uid") not in (None, uid.hex()):
                continue
            candidates = sorted(record["candidates"], key=lambda c: c["added"], reverse=True)
            if record.get("confirmed"):
                candidates.insert(0, {"key": record["confirmed"], "added": None})
            for candidate in candidates:
                if candidate["key"] in covered:
                    continue
                key = bytes.fromhex(candidate["key"])
                # Keep a stable identity across imports and aliases without retaining a
                # copy of the key after the user forgets the source record.
                tag = hashlib.sha256(key).hexdigest()
                if tag not in refused:
                    yield {"index": index, "added": candidate["added"], "tag": tag}, key

    def _step(self, document: dict[str, Any], uid: bytes) -> RecoveryStep | None:
        slot = owner_slot(uid)
        frozen = document.get("recovery", {}).get(slot)
        if frozen is None:
            raise Sec2StorageError("Missing recovery pass")
        ids, cursor = frozen["ids"], frozen["cursor"]
        if not isinstance(cursor, int) or not 0 <= cursor <= len(ids):
            raise Sec2StorageError("Invalid recovery cursor")
        if cursor == len(ids):
            saved = frozen.get("saved")
            if saved:
                # Revalidate the original source even when this link uses a different label.
                for selection, saved_key in self._saved_keys(document, uid, saved["index"]):
                    if selection == saved:
                        return RecoveryStep(uid, _revision(document, slot), saved_key, None, saved["index"])
            return None
        transaction = ids[cursor]
        if transaction is None:
            key = self._active(document, uid)
        else:
            rows = document.get("pending_claims", {}).get(slot, [])
            key = next((row["key"] for row in rows if row["transaction"] == transaction), None)
        if not key:
            raise Sec2StorageError("Missing recovery credential")
        return RecoveryStep(
            uid, _revision(document, slot), bytes.fromhex(key), bytes.fromhex(transaction) if transaction else None
        )

    def recovery_step(
        self, uid: bytes, *, restart: bool = False, paused_only: bool = False, name: str | None = None
    ) -> RecoveryStep | None:
        """Resume at the saved cursor. Only explicit recovery can restart an exhausted pass."""
        with self._locked(wait=False):
            slot = owner_slot(uid)
            document = self._document()
            passes = document.setdefault("recovery", {})
            if paused_only:
                if passes.get(slot, {}).get("paused") is True:
                    current = self._step(document, uid)
                    if current is not None:
                        return current
                raise Sec2StorageError("No paused FINISH refusal for this display")
            if slot in passes:
                current = self._step(document, uid)
                if current is not None:
                    return current
                saved = next(self._saved_keys(document, uid, name), None)
                if saved is not None:
                    selection, key = saved
                    passes[slot]["saved"] = selection
                    passes[slot].pop("paused", None)
                    document["revisions"][slot] += 1
                    self._save(document)
                    return RecoveryStep(uid, _revision(document, slot), key, None, selection["index"])
                if not restart:
                    return None
            rows = document.get("pending_claims", {}).get(slot, [])
            ids = [row["transaction"] for row in reversed(rows)]
            if self._active(document, uid):
                ids.insert(0, None)
            if not ids:
                return None
            _invalidate_pass(document, slot, owner_changed=False)
            passes[slot] = {"ids": ids, "cursor": 0}
            step = self._step(document, uid)
            self._save(document)
            return step

    def pause_recovery(self, step: RecoveryStep) -> None:
        """Keep the cursor on the candidate whose FINISH refusal was ambiguous."""
        self._move_cursor(step, pause=True)

    def advance_recovery(self, step: RecoveryStep) -> None:
        """Advance once on a correlated FINISH refusal or explicit user choice."""
        self._move_cursor(step, pause=False)

    def _move_cursor(self, step: RecoveryStep, *, pause: bool) -> None:
        with self._locked(wait=False):
            slot = owner_slot(step.uid)
            document = self._document()
            if self._step(document, step.uid) != step:
                raise Sec2StorageError("Stale recovery step")
            promotion_check.get()()
            frozen = document["recovery"][slot]
            if pause:
                frozen["paused"] = True
            else:
                frozen.pop("paused", None)
                frozen.setdefault("refused", []).append(hashlib.sha256(step.key).hexdigest())
                if step.source is not None:
                    frozen.pop("saved")
                else:
                    # Keep duplicate transactions selectable until a refusal, so an
                    # explicit discard can still leave the other copy in the pass.
                    cursor = frozen["cursor"] + 1
                    frozen["cursor"] = cursor
                    rows = document.get("pending_claims", {}).get(slot, [])
                    duplicates = {row["transaction"] for row in rows if row["key"] == step.key.hex()}
                    ids = frozen["ids"]
                    ids[cursor:] = [transaction for transaction in ids[cursor:] if transaction not in duplicates]
            document["revisions"][slot] += 1
            self._save(document)

    def promote_claim(self, claim: PendingClaim) -> None:
        """Confirm the staged transaction and retire only its matching copy."""
        self._confirm(
            RecoveryStep(claim.uid, claim.selected_revision(self.path), claim.key, claim.transaction), recovery=False
        )

    def confirm_recovery(self, step: RecoveryStep) -> str:
        """Confirm the selected owner, pending claim or saved key after ordinary authentication."""
        return self._confirm(step, recovery=True)

    def _confirm(self, step: RecoveryStep, *, recovery: bool) -> str:
        with self._locked(wait=False):
            slot = owner_slot(step.uid)
            document = self._document()
            check = promotion_check.get()
            check()
            if step.revision != _revision(document, slot) or (recovery and self._step(document, step.uid) != step):
                raise Sec2StorageError("Stale claim promotion")
            index = self._owner_index(document, step.uid)
            if step.transaction is not None:
                rows = document.get("pending_claims", {}).get(slot, [])
                row = {"transaction": step.transaction.hex(), "key": step.key.hex()}
                if row not in rows:
                    raise Sec2StorageError("Stale claim promotion")
                rows.remove(row)
                devices = document["devices"]
                if index and index != slot:
                    devices[index]["confirmed"] = None
                record = devices.setdefault(slot, {"name": slot, "candidates": []})
                record.update(uid=step.uid.hex(), confirmed=step.key.hex())
                index = slot
            if step.source is not None:
                index = index or slot
                devices = document["devices"]
                record = devices.setdefault(index, {"name": index, "candidates": []})
                record.update(uid=step.uid.hex(), confirmed=step.key.hex())
                source = devices[step.source]
                source["candidates"] = [c for c in source["candidates"] if c["key"] != step.key.hex()]
            _invalidate_pass(document, slot, owner_changed=step.transaction is not None or step.source is not None)
            self._save(document)
            if not index or self.uid(index) != step.uid or self.confirmed(index) != step.key:
                raise Sec2StorageError("Verified owner did not read back")
            check()
            return index

    def discard_claim(self, claim: PendingClaim, *, accept_loss_of_access: bool) -> None:
        """Explicit removal may permanently lose access to this display."""
        if not accept_loss_of_access:
            raise Sec2StorageError("Discarding this key may permanently lose access to the display")
        with self._locked(wait=False):
            document = self._document()
            slot = owner_slot(claim.uid)
            rows = document.get("pending_claims", {}).get(slot, [])
            row = {"transaction": claim.transaction.hex(), "key": claim.key.hex()}
            if row in rows:
                if claim.selected_revision(self.path) != _revision(document, slot):
                    raise Sec2StorageError("Stale claim removal")
                rows.remove(row)
                frozen = document.get("recovery", {}).get(slot)
                if frozen and row["transaction"] in frozen["ids"]:
                    position = frozen["ids"].index(row["transaction"])
                    frozen["ids"].pop(position)
                    if position == frozen["cursor"]:
                        frozen.pop("paused", None)
                    if position < frozen["cursor"]:
                        frozen["cursor"] -= 1
                document.setdefault("revisions", {})[slot] = _revision(document, slot) + 1
                self._save(document)
