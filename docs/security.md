# Security: firmware 2.x encryption and firmware 3.0 claiming

Two security schemes exist:

- **Firmware 2.x**: a 16-byte AES-128 master key set in the Config Builder, passed as
  `encryption_key=`.
- **Firmware 3.0**: the display generates its own key when **claimed**; keys live in a local key
  store. `opendisplay.connect()` reads the display's security state before any handshake and picks
  the scheme itself.

## Firmware 3.0 security (claiming a display)

Firmware 3.0 replaces the 2.x key with a key the display generates itself. A display without a key
is open, as before. Claiming gives it a key that only you hold:

1. Put the display in claim mode: switch it off and on, wait about 5 seconds, switch it off and on
   again. It shows SETUP MODE. Leave it off for at least 2 seconds each time.
2. Run `opendisplay claim --device OD4064C9`. The display draws a 6-digit code (a colour panel can
   take a minute); type it in. **If a code was already showing before you started, stop: someone
   else is claiming the display.**
3. The new key is saved in the key store. Every later connect opens an encrypted session with it.

**A display with a button** (firmware 3.5; `dev.security.status.button_claim`) is claimed without
the power switch. `opendisplay claim` asks you to hold the button for about 5 seconds while it is
connected; the display restarts into claim mode and draws the code straight away. After you type
the code, it asks you to hold the button again to accept the claim. The power-cycle gesture still
works on such a display.

Firmware 3.5 also changes two things around the claim:

- **Updates need a claim.** An unclaimed display refuses firmware updates (`[FF][51][FC]`,
  `ClaimFirstError`); `update()` refuses before sending anything. Claim it, then update.
- **A failed claim quarantines the display for 10 minutes.** When claim mode ends without a claim,
  the unclaimed display refuses drawing and config writes (`[FF][cmd][FB]`, `QuarantinedError`)
  for 10 minutes, or until it is power-cycled.

A wrong code is never sent to the display, and nothing is kept. If the key is lost, factory-reset
the display with five quick power cycles. A config can turn that pattern off (0x27 flags bit 6,
`SecurityConfig.no_reset_pattern`; `info` shows it as "Reset pattern"). Without a reset pin as well,
a lost key then needs a wired reflash, so `dev.config.write()` and `write-config` warn before writing
such a config to a claimed display.

In Python, pass a key store; `connect()` picks the scheme itself (2.x, firmware 3.0 unclaimed, or
firmware 3.0 claimed). A 3.0 build without the security module (nRF52811) connects open, and a 2.x
BG22 with encryption on gets its 2.x handshake before the firmware version read, which it otherwise
refuses. A display that does not answer READ_IDENT is treated as open unless a key was passed, as
the OpenDisplay standard says: a display that is not open still refuses the commands that follow, and
those refusals raise `AuthenticationRequiredError` (needs a session) or `ClaimModeError` (setup in
progress):

```python
import opendisplay
from opendisplay.sec2.keystore import JsonFileKeyStore

store = JsonFileKeyStore()   # ~/.config/opendisplay/keys.json, mode 0600

async with opendisplay.connect(name="OD4064C9", key_store=store) as dev:
    if dev.security.status.claim_mode:
        flow = await dev.security.claim()
        await flow.begin()
        code = await flow.exchange_nonces()     # the display now draws the code
        await flow.confirm(                     # checked here before anything is sent
            input("Code: "),
            on_accept_pending=lambda: print("Hold the button again"),  # button claims only
        )
    await dev.display.show(image)               # sealed in the session
```

- **Keys.** `encryption_key=` takes a `DeviceKey` (firmware 3.0), a `LegacyKey` (2.x) or plain
  bytes, tried with whichever scheme the display speaks. A key is stored as confirmed only after it
  opens a session, and a key the display refuses is never deleted. At most three keys are tried.
- **A key migrated from 2.x** is replaced by a display-generated one right after the first session.
  Pass `rotate_legacy_key=False` to keep it.
- **`dev.security`**: `status`, `claim()`, `rotate_key()`, `unclaim()`, `use_without_key()` (leave
  claim mode and use the display open), `wait_for_button_hold()` (wait while the user holds the
  button; the display then resets into claim mode and the connection drops: reconnect).
- **Button claims** (`flow.accept_hold`): `confirm()` repeats CONFIRM while the display waits for
  the second hold, calls `on_accept_pending` once, and raises `ClaimNotAcceptedError` when the
  hold does not come within a minute. The staged key stays a candidate either way.
- **Several clients** (Home Assistant, the web tool, another computer) share one key per display.
  Move it with `opendisplay key export` / `opendisplay key import` (hex, or an
  `opendisplay.org/l/` link that carries the key). Anyone with the key can change the display,
  update its firmware, and read its WiFi password and FindMy keys (a display with READ_IDENT level
  11 does not give those two out). After `rotate-key`, every other client needs the new key.
- **Where to claim.** Claim a display in a place you trust. If somebody may have recorded the claim,
  change the WiFi password.
- **Errors** say what to do: `NotInClaimModeError` (power-cycle twice, or hold the button), `Sec2KeyRequiredError` (no
  key opened a session; import it, or factory-reset), `Sec2CodeMismatchError`, `DeviceLockedError`,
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

Other three-byte refusals are not about keys: `ClaimModeError` (`[FF][cmd][FD]`, the display is
in claim mode: try again later, or claim it), `ClaimFirstError` (`[FF][51][FC]`, an unclaimed
firmware 3.5 display refuses an update: claim it), `QuarantinedError` (`[FF][cmd][FB]`, a claim
failed less than 10 minutes ago: wait, power-cycle, or claim) and `FrameTooLongError`
(`[FF][cmd][FE]`, a frame over the display's 244-byte limit, a library bug worth reporting). All
are `ProtocolError`s.
