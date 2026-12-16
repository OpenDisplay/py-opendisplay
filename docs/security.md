# Security and BLE claiming

Two security schemes exist:

- **Firmware 2.x**: a 16-byte AES-128 master key set in the Config Builder, passed as
  `encryption_key=`.
- **SEC2** uses a device key kept in a local key
  store. `opendisplay.connect()` reads the display's security state before any handshake and picks
  the scheme itself.

## Claiming a display over BLE

New claims require compatible firmware that reports the OpenDisplay 3.0 §15 claim
profile 01/01 on the connected link. Update older firmware first. If your target has
no compatible build, new claiming is unavailable. Existing owners can continue to
authenticate with their saved SEC2 keys.

Configure the panel over BLE first or use a working factory configuration. Run
`opendisplay claim --device OD4064C9` or `opendisplay setup --device OD4064C9 --claim`.
Press **1** to select the eligible display. When Ready appears, type the six digits
on the panel into the hidden prompt and press Enter. Esc cancels at either prompt.
The display can take a minute to draw.
The first two mismatches allow another entry on the same link and code. A third
ends the attempt. The display grants 120 seconds at Ready. The host reserves two
seconds for delivery and allows at least 30 seconds after each correction prompt.

Both commands wait five seconds from the first possible Commit write for storage
and five more for recovery. These are local timers. **Ownership unconfirmed**
means the key is still pending. Leave the command open to continue checking, or
press Esc to exit and reconnect later with the same key store. Never resend Commit.
A separate ownership check before selection can take up to 364 seconds. If its
update is lost or recovery is required, request a fresh check explicitly.

The built-in file store requires Linux, a private account-owned file and a directory
only its owner can write. The default path is `~/.config/opendisplay/keys.json`.
Owner keys are plaintext. Protect the file and backups. The code is never stored.
On exit the CLI removes any unpublished key snapshot. If the local filesystem
hangs during removal, exit can still block until the filesystem responds.
Use the host's local BlueZ adapter. Proxy and unknown routes are refused.

SPAKE2 uses CFFI in ABI mode with the public OpenSSL 3 API. Linux needs
`libcrypto.so.3`. Windows CPython can use its bundled `DLLs/libcrypto-3.dll` with
local WinRT and a caller-supplied durable, account-private `ClaimStore`. The
built-in file store cannot verify Windows access controls and disables new claims
there. Other providers and macOS are unsupported for new claims. Existing SEC2
sessions do not require this provider. Native timing, host access controls and
connected BLE behavior still require qualification. Python cannot guarantee
erasure of immutable temporary values.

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

### Migrating the Python claim API

Replace `begin()`, `exchange_nonces()` and `confirm()` with `start()` and `submit()`.
Remove button callbacks and claim-mode checks. Only an explicit selection may call
`start()`. If selection precedes connection, take the timestamp before connecting.
Use your trusted UI to collect the code privately.

```python
import opendisplay
from opendisplay.sec2.claim import InvalidClaimCode, claim_time
from opendisplay.sec2.keystore import JsonFileKeyStore

store = JsonFileKeyStore()
selected = claim_time()
async with opendisplay.connect(name="OD4064C9", key_store=store) as dev:
    flow = await dev.security.claim(selected_at=selected)
    try:
        refusal = await flow.start()
        if refusal is None:
            while True:
                code = await private_code_field(flow.remaining)
                try:
                    if await flow.submit(code):
                        break
                except InvalidClaimCode:
                    continue
            await dev.display.show(image)
        else:
            show_availability(refusal.reason, refusal.wait_s)
    finally:
        await flow.abort()
```

`dev.security.claim()` performs discovery only. To display availability before
selection, omit `selected_at` and read `flow.availability`. While the picker is
visible, await `flow.refresh()` for busy, checking, temporarily unavailable or
cooldown results. Stop on `recovery_required` or timeout. A fresh user selection
can start an eligible display. `flow.phase` tracks drawing, input, verification
and completion. `submit()` returns `False` only for a retryable mismatch and
`True` after mutual authentication installs a live SEC2 session. Local input
errors spend no attempt. A refusal or terminal error never starts another claim.

The host atomically stages a credential before commit. After ten seconds without
confirmation, `submit()` raises `OwnershipUnconfirmed`. If `flow.reconciling` is
true, keep the connection open and await `flow.wait_for_verification()` to observe
the final result, or leave the connection context immediately. The original exchange
keeps the command lock and polls until 30 seconds from submission. A handshake
already in progress gets its full window. `flow.recovery_wait` marks the second
five-second wait. `flow.missed_poll_target` flags a Commit send lasting over a second.

With the default `SetupRun` driver, catch `OwnershipUnconfirmed` and check
`run.confirming_claim`. If true, call `run_until_input()` again with the same
device factory to await the live result, or call `await run.abort_claim()` to
close the link. Do not submit another code.

For later verification, reconnect with the same store. For explicit
recovery, choose a record from `store.pending_claims(uid)` and pass it as
`pending_claim=record` to `connect()`. This tries only that transaction for the
original eight-byte UID. A verified replacement can retire older pending copies
for that UID. **Discarding a pending key can permanently lose access.** Only
after an explicit user decision call
`store.discard_claim(record, accept_loss_of_access=True)`.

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
- **LAN**: claiming, sessions and key changes run over Bluetooth only. TLS with a firmware 3.0 key
  is not supported yet.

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

Two other three-byte refusals are not about keys: `ClaimModeError` (`[FF][cmd][FD]`, the display is
in claim mode: try again later, or claim it) and `FrameTooLongError` (`[FF][cmd][FE]`, a frame over
the display's 244-byte limit, a library bug worth reporting). Both are `ProtocolError`s.
