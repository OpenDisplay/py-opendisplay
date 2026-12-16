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
(``~/.config/opendisplay/keys.json``, mode 0600). Home Assistant implements the protocol on its
config entry.
"""

from __future__ import annotations

import contextlib
import copy
import json
import os
import stat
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
    transaction: bytes
    key: bytes = field(repr=False)

    def __post_init__(self) -> None:
        owner_slot(self.uid)
        _check_key(self.key)
        if len(self.transaction) != 28 or self.transaction[:4] == bytes(4):
            raise ValueError("Invalid claim transaction")


@runtime_checkable
class ClaimStore(KeyStore, Protocol):
    """Additional durable operations for hosts supporting new claims."""

    def owner_update(self, name: str, uid: bytes | None) -> OwnerUpdate:
        """Return an atomic update conditional on the current selection still matching."""

    def check_claim_storage(self) -> None:
        """Fail before Start if durable, account-private storage is unavailable."""

    def pending_claims(self, uid: bytes) -> list[PendingClaim]:
        """All pending transactions for this UID, newest first."""

    def stage_claim(self, claim: PendingClaim) -> None:
        """Atomically retain and read back the exact credential before commit."""

    def promote_claim(self, claim: PendingClaim) -> None:
        """After mutual authentication only, confirm and retire this and older transactions."""

    def discard_claim(self, claim: PendingClaim, *, accept_loss_of_access: bool) -> None:
        """Discard exactly one transaction after an explicit warning."""


def _check_key(key: bytes) -> str:
    if len(key) != KEY_LEN:
        raise ValueError(f"A device key is {KEY_LEN} bytes, got {len(key)}")
    return key.hex()


type OwnerUpdate = Callable[[str, bytes | None], None]


def prepare_owner_update(store: KeyStore, name: str, uid: bytes | None) -> OwnerUpdate:
    """Bind a successful handshake, rotation or release to the selected credentials."""
    if isinstance(store, (_DocumentKeyStore, ClaimStore)):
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
        """Retirement can occur while syncing either temporary file."""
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

    def _update_locked(self, name: str, change: Any) -> None:
        if not name:
            raise ValueError("device name required")
        document = self._document()
        record = document["devices"].get(name) or {"name": name, "uid": None, "confirmed": None, "candidates": []}
        change(record)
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

        selected = self._document()["devices"]
        verified = owners(selected)

        def update(index: str, key: bytes | None) -> None:
            confirmed = _check_key(key) if key is not None else None
            if confirmed and verified.get(index) == (binding, confirmed):
                return
            previous = {c["key"]: c for c in selected.get(index, {}).get("candidates", [])}
            with self._locked():
                document = self._document()
                devices = document["devices"]
                if verified != owners(devices):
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

        self._update_locked(name, change)

    def forget(self, name: str) -> None:
        """See :class:`KeyStore`."""
        with self._locked():
            self._forget_locked(name)

    def _forget_locked(self, name: str) -> None:
        document = self._document()
        if document["devices"].pop(name, None) is not None:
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


class JsonFileKeyStore(_DocumentKeyStore):
    """Keys in a JSON file, mode 0600, replaced atomically and fsynced on every change."""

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
            dir_fd = os.open(self.path.parent, os.O_RDONLY)
            try:
                os.fsync(dir_fd)
            finally:
                os.close(dir_fd)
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

    def _private(self) -> None:
        if os.name != "posix":
            raise Sec2StorageError("Claim storage requires account access controls")
        directory = self.path.parent.lstat()
        if not stat.S_ISDIR(directory.st_mode) or directory.st_uid != os.getuid() or directory.st_mode & 0o022:
            raise Sec2StorageError("Claim storage needs a directory writable only by its owner")
        if self.path.is_symlink():
            raise Sec2StorageError("Claim storage cannot be a symbolic link")
        if self.path.exists():
            info = self.path.stat()
            if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
                raise Sec2StorageError("Claim storage needs a private file (mode 0600)")

    def check_claim_storage(self) -> None:
        """Exercise the full durable write path before Start."""
        with self._locked(wait=False):
            self._private()
            document = self._document()
            if not isinstance(document.get("devices"), dict) or not isinstance(
                document.get("pending_claims", {}), dict
            ):
                raise Sec2StorageError("Invalid claim store")
            self._save(document)
            self._private()

    def owner_index(self, uid: bytes) -> str | None:
        """Find a verified UID even if its original named record predates UID indexing."""
        slot = owner_slot(uid)
        devices = self._document()["devices"]
        if devices.get(slot, {}).get("uid") == uid.hex():
            return slot
        for name, record in devices.items():
            if not name.startswith("uid:") and record.get("uid") == uid.hex():
                return str(name)
        return None

    def pending_claims(self, uid: bytes) -> list[PendingClaim]:
        """Return all pending transactions for one full UID, including after a restart."""
        rows = self._document().get("pending_claims", {}).get(owner_slot(uid), [])
        return [
            PendingClaim(uid, bytes.fromhex(row["transaction"]), bytes.fromhex(row["key"])) for row in reversed(rows)
        ]

    def stage_claim(self, claim: PendingClaim) -> None:
        """Append without evicting another possibly committed key."""
        with self._locked(wait=False):
            self._private()
            document = self._document()
            rows = document.setdefault("pending_claims", {}).setdefault(owner_slot(claim.uid), [])
            if any(row["transaction"] == claim.transaction.hex() for row in rows):
                raise Sec2StorageError("Duplicate claim transaction")
            rows.append({"transaction": claim.transaction.hex(), "key": claim.key.hex()})
            self._save(document)
            if claim not in self.pending_claims(claim.uid):
                raise Sec2StorageError("Staged claim did not read back")

    def promote_claim(self, claim: PendingClaim) -> None:
        """Keep pending through durable owner readback. A later transaction stays pending."""
        with self._locked(wait=False):
            self._private()
            slot = owner_slot(claim.uid)
            pending = self.pending_claims(claim.uid)
            if claim not in pending:
                raise Sec2StorageError("Stale claim promotion")
            document = self._document()
            check = promotion_check.get()
            check()
            document["devices"][slot] = {
                "name": slot,
                "uid": claim.uid.hex(),
                "confirmed": claim.key.hex(),
                "candidates": [],
            }
            self._save(document)
            if self.uid(slot) != claim.uid or self.confirmed(slot) != claim.key:
                raise Sec2StorageError("Verified owner did not read back")
            check()
            document["pending_claims"][slot] = document["pending_claims"][slot][len(pending) - pending.index(claim) :]
            self._save(document)

    def discard_claim(self, claim: PendingClaim, *, accept_loss_of_access: bool) -> None:
        """Explicit removal may permanently lose access to this display."""
        if not accept_loss_of_access:
            raise Sec2StorageError("Discarding this key may permanently lose access to the display")
        with self._locked(wait=False):
            self._private()
            document = self._document()
            rows = document.get("pending_claims", {}).get(owner_slot(claim.uid), [])
            row = {"transaction": claim.transaction.hex(), "key": claim.key.hex()}
            if row in rows:
                rows.remove(row)
                self._save(document)
