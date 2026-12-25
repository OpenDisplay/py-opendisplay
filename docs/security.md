# Security and BLE claiming

Two security schemes exist:

- **Firmware 2.x**: a 16-byte AES-128 master key set in the Config Builder, passed as
  `encryption_key=`.
- **SEC2** uses a device key kept in a local key
  store. `opendisplay.connect()` reads the display's security state before any handshake and picks
  the scheme itself.

## Claiming a display over BLE

See the [cross-platform acceptance criteria](ble-claim-acceptance.md) for planned platform support.

New claims require profile 02, suite 01 and a BLE connection. Any Bleak adapter
can be used for claiming, recovery and login, including a Bluetooth proxy that
forwards complete GATT writes and notifications. The display checks link capacity. Login
needs an ATT MTU of at least 89 and a claim 104. It refuses a smaller one with an
error that asks you to reconnect or update the firmware. That refusal says nothing
about a key and never changes the saved ones. No reset or reclaim is needed to
update an existing owner.

Configure the panel first. Select by address if names collide.
Setup asks you to select the full UID before connecting to draw a code, including after a restart.
The selection starts a single 180-second countdown before connection. When Ready
appears, use only the newly drawn code. On Windows, Linux and macOS, both
`claim` and `setup` show the time and attempts left at each prompt. Type all
six digits, including leading zeroes, and press Enter. A space between triples
is optional. Your terminal may show the code as you type. The CLI never logs it.
Ctrl+C or end of input cancels the claim. If time runs out or the link drops,
the command exits without waiting for Enter. Restart setup to select the display again.
The first two mismatches allow an immediate correction on the same link and draw.

The built-in JSON store supports Windows, Linux and macOS. The default path
is `~/.config/opendisplay/keys.json`. Owner keys are plaintext. Keep the
directory and backups private. The client does not check existing ownership
or permissions. The code is never stored.

Before START the client verifies that it can save and read back the store.
It syncs each temporary file before atomically replacing the configured path.
If the file is a symbolic link, replacement takes the place of the link.
On Linux and macOS it also locks the directory during updates and syncs it
after replacement. On Windows use one writer at a time.
On exit the CLI removes any unpublished key snapshot. If the local filesystem
hangs during removal, exit can still block until the filesystem responds.

BLE cryptography uses PyCryptodome 4.x (4.8.0 or later). New claims require
its native Nat backend for password reduction. If PyCryptodome selects a Python
integer fallback, the client stops before sending START. This check relies on the
backend module name and does not establish constant-time execution.

The 180-second claim deadline includes sleep. Linux uses `CLOCK_BOOTTIME`,
Windows uses `QueryPerformanceCounter` through Python's `time.monotonic()`,
and macOS uses `clock_gettime(CLOCK_MONOTONIC_RAW)`. If the platform clock is
unavailable, the client stops before START.

Python cannot guarantee erasure of immutable temporary values.

Ordinary UID-based owner login and atomic updates via `owner_update` work
without recovery support. Custom claim stores must persist the recovery pass, cursor and revision through
`recovery_step`, `pause_recovery`, `advance_recovery` and `confirm_recovery`.
The store selects all eligible credentials, including saved rotations and imports.
Login stops when the store reports exhaustion. A paused-only lookup requires
an existing pause on the current record. Advance
clears that pause. Confirmation retires the pass in the same save as the key and
returns the verified record index, including any historical name still in use.

Custom claim stores must implement `owner_update(name, uid)` by taking a snapshot
of the relevant owner and candidate records. Its callback receives the selected
index and a verified key (or `None` for release). Compare and update atomically,
guarding the verified owner and selected candidate while retaining unrelated
concurrent imports. In `promote_claim`, verify the selected record and revision under
the store lock. In one durable replacement set the active key, remove only the matching
pending record and clear that UID's recovery pass. Call
`opendisplay.sec2.keystore.promotion_check.get()()` immediately before publishing
and again after reading back the active UID and key. A timeout must leave the key
recoverable even if the storage worker outlives the caller.

Firmware 3.5 and later update only a claimed display. An unclaimed one refuses (`[FF][51][FC]`,
`ClaimFirstError`) and `update()` stops before sending anything.

If the key is lost, factory-reset the display with five quick power cycles. A config can turn that pattern off (0x27 flags bit 6,
`SecurityConfig.no_reset_pattern`; `info` shows it as "Reset pattern"). Without a reset pin as well,
a lost key then needs a wired reflash, so `dev.config.write()` and `write-config` warn before writing
such a config to a claimed display.

In Python, pass a key store; `connect()` picks the scheme itself (2.x, firmware 3.0 unclaimed, or
firmware 3.0 claimed). A 3.0 build without the security module (nRF52811) connects open, and a 2.x
BG22 with encryption on gets its 2.x handshake before the firmware version read, which it otherwise
refuses. A display that does not answer READ_IDENT is treated as open unless a key was passed, as
the OpenDisplay standard says: a display that is not open still refuses the commands that follow, and
those refusals raise `AuthenticationRequiredError` (needs a session) or `ClaimModeError` (setup in
progress).

### Python claim API

Capture the selection once. Pass the same timestamp to both calls. This connection
skips normal profile reads. Known credentials trigger a status check first.
If you know the UID, create the connection without `claim_selected_at` and call
`connection.select_claim(selected, uid)` before entering it. This pins the target
and limits the credential lookup to that UID.

```python
from opendisplay import connect
from opendisplay.sec2.claim import InvalidClaimCode, claim_time

selected = claim_time()
async with connect(transport=adapter, key_store=store, claim_selected_at=selected) as dev:
    if not dev.security.sec2_session_open:
        flow = await dev.security.claim(selected_at=selected)
        await flow.start()
        while True:
            code = await read_code(flow.remaining)
            try:
                if await flow.submit(code):
                    break
            except InvalidClaimCode:
                continue
```

After **Ownership unconfirmed**, reconnect with the same store. Never repeat
installation FINISH. While storage is being checked, wait for a later connection.
On a claimed display the file store tries the active owner, then pending claims
newest first, then saved rotations and imports. It checks the UID record and
eligible display names, skipping names bound to another UID. Each connection
tries at most three keys. Reconnect to continue where the previous connection
stopped. Only a matching FINISH refusal advances the cursor automatically.

After exhaustion, a newly imported key can still be tried on reconnect. Refused
keys stay in the store and require an explicit restart to try again.
Use `opendisplay claim --device ADDRESS --recover UID` to resume or explicitly
restart an exhausted pass. Use `--try-next UID` instead
after an ordinary AUTH_FAILED reply that could not be matched to FINISH. This
requires BLE and skips only the paused credential without deleting
it. UID is the full 16 hex digits.
In Python, after exhaustion explicitly request
`store.recovery_step(uid, restart=True)` before reconnecting. To try one
specific pending record pass `pending_claim=record` to ordinary `connect()`.
A verified installation retires just its matching pending copy.
**Discarding a pending key can permanently lose access.** Only after explicit
confirmation call `store.discard_claim(record, accept_loss_of_access=True)`.

Verified keys use `uid:` followed by the full UID in hexadecimal as their store
index, including for `key export --device uid:000102aabbccddff`. Advertised names
are labels. Existing named owner records remain readable.

- **Keys.** `encryption_key=` takes a `DeviceKey` (firmware 3.0), a `LegacyKey` (2.x) or plain
  bytes, tried with whichever scheme the display speaks. A key is stored as confirmed only after it
  opens a session, and a key the display refuses is never deleted. At most three keys are tried.
- **A key migrated from 2.x** is replaced by a display-generated one right after the first session.
  Pass `rotate_legacy_key=False` to keep it.
- **`dev.security`**: `status`, `claim()`, `rotate_key()`, `unclaim()`, `use_without_key()` (leave
  claim mode and use the display open).
- **Several clients** (Home Assistant, the web tool, another computer) share one key per display.
  Move it with `opendisplay key export` / `opendisplay key import` (hex, or an
  `opendisplay.org/l/` link that carries the key). Anyone with the key can change the display,
  update its firmware, and read its WiFi password and FindMy keys. After `rotate-key`, every other
  client needs the new key.
- **Errors** include `Sec2KeyRequiredError` (no
  key opened a session; import it, or factory-reset), `DeviceLockedError`,
  `RateLimitedError`, `Sec2BusyError`, and `Sec2RequiredError` when a 2.x-only API meets a claimed
  display. `Sec2KeyRequiredError`, `DeviceLockedError` and `Sec2RequiredError` import from
  `opendisplay`; the others from `opendisplay.sec2.errors`.
- **LAN**: claiming, sessions and key changes run over Bluetooth only. The owner of a claimed display
  connects over LAN with TLS; see
  [discovery and connection](discovery-and-connection.md#wifilan-discovery-and-connections).

## Encryption (firmware 2.x)

Firmware 2.x devices with encryption enabled require authentication before accepting any commands
(except `read_firmware_version`). Pass the 16-byte AES-128 master key as a `LegacyKey`;
`connect()` authenticates and sets up the session before it reads the config:

```python
import opendisplay
from opendisplay import LegacyKey

key = LegacyKey(bytes.fromhex("0102030405060708090a0b0c0d0e0f10"))

async with opendisplay.connect(address="AA:BB:CC:DD:EE:FF", encryption_key=key) as dev:
    await dev.display.show(image)
```

All commands are transparently encrypted after authentication. A device without encryption ignores
the key. Plain `bytes` work too; `LegacyKey` says which scheme the key belongs to, so it is never
tried as a firmware 3.0 key. A BG22 moved to firmware 3 keeps its 2.x key as its 3.x key: pass it
as a `DeviceKey` from then on (see [firmware-updates.md](firmware-updates.md)).

### Getting the key

The encryption key is set when configuring the device via the [Open Display Config Builder](https://opendisplay.org/firmware/config/) web tool. It can be read from the device config once authenticated:

```python
async with opendisplay.connect(address="AA:BB:CC:DD:EE:FF", encryption_key=key) as dev:
    sc = dev.config.cached.security_config
    print(sc.encryption_key.hex())         # 32-char hex string
    print(sc.encryption_enabled_flag)      # True
    print(sc.rewrite_allowed)              # True if WRITE_CONFIG works without auth
    print(sc.session_timeout_seconds)      # How long before re-authentication is needed
```

### Error handling

```python
import opendisplay
from opendisplay import AuthenticationFailedError, AuthenticationRequiredError

try:
    async with opendisplay.connect(address="AA:BB:CC:DD:EE:FF") as dev:
        pass
except AuthenticationRequiredError:
    # Device has encryption enabled but no key was provided
    # (or the session expired and re-authentication is needed)
    print("This device requires an encryption key")
except AuthenticationFailedError:
    # A key was provided but the device rejected it (wrong key or rate-limited)
    print("Wrong encryption key")
```

Both exceptions are subclasses of `AuthenticationError`, which can be used as a catch-all when the distinction doesn't matter.

Other three-byte refusals are not about keys: `ClaimModeError` (`[FF][cmd][FD]`, the display is
in claim mode: try again later, or claim it), `ClaimFirstError` (`[FF][51][FC]`, an unclaimed
display on firmware 3.5 or later refuses an update: claim it), `QuarantinedError` (`[FF][cmd][FB]`,
firmware 3.5 left claim mode without a key less than 10 minutes ago: wait, or power-cycle it once)
and `FrameTooLongError` (`[FF][cmd][FE]`, a frame over the display's 244-byte limit, a library bug
worth reporting). All are `ProtocolError`s.
