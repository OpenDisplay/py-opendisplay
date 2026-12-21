# Acceptance criteria for cross-platform SPAKE2 claiming

A user can claim a compatible display from the native OpenDisplay CLI or Python
API on Windows, Linux and macOS. Every Bluetooth adapter previously usable with
the library remains eligible, including Home Assistant adapters and ESPHome
Bluetooth proxies. The display decides whether the connection can carry the
exchange.

**Status — pending hardware and platform validation.** This document defines
the target for [PR #363](https://github.com/OpenDisplay/py-opendisplay/pull/363).
See [Security and BLE claiming](security.md) for current limitations.

## Release checklist

Record results against the same candidate revision. Each OS needs a passing
native install, automated suite and real display claim. Also complete one
end-to-end run through an ESPHome proxy using the Python API. An adapter
simulation covers routing logic only. A login using an existing key cannot
establish that the host can create a new claim.

| Host and route | Clean install | Automated checks | Real claim | Login after process restart |
| --- | --- | --- | --- | --- |
| Linux x86-64, BlueZ | Pending | Pending | Pending | Pending |
| Windows x64, WinRT | Pending | Pending | Pending | Pending |
| macOS Apple Silicon, CoreBluetooth | Pending | Pending | Pending | Pending |
| Home Assistant with ESPHome Bluetooth proxy | Pending | Pending | Pending | Pending |

These are minimum test configurations. Adapter eligibility is independent of
the OS, CPU architecture and Bleak backend class.

At client revision `1fa57b4`, the Linux development suite passed 4,961 tests,
including simulated adapter coverage. Earlier hardware testing at `815a145`
confirmed login with a saved owner key. The table tracks the complete candidate
validation described above.

## Installation and automated checks

- [ ] Install the released wheel or candidate wheel in a clean environment on
  Python 3.13 and 3.14 on each OS. Install only the declared dependencies and
  the CLI extra for CLI tests. No WSL, browser, compiler, separate OpenSSL
  installation or manual library path configuration is needed.
- [ ] Run the native cryptographic self-test and the repository's
  [claim vectors](../tests/fixtures/ble_claim_vectors.json) on each OS.
  Verify profile 02, suite 01 against the
  [OpenDisplay BLE claim specification](https://github.com/OpenDisplay/opendisplay-protocol/blob/main/docs/BLE_CLAIM.md).
  An unavailable backend fails before START with actionable guidance.
- [ ] Exercise both CLI and API on each OS. The CLI hides input, preserves
  leading zeroes, discards stale keystrokes and restores the terminal after
  success, cancellation or failure. Codes and keys stay out of logs.
- [ ] Start the 180-second deadline at selection. Include time asleep and
  reject late input and callbacks after expiry, cancellation or reconnect.
- [ ] Verify that the built-in store protects credentials with account-level
  permissions, serializes concurrent updates and survives process restart.
  Simulate interrupted writes and confirm recovery preserves unrelated keys.
- [ ] Run the tests on each native runner with `uv sync --all-extras` and
  `uv run pytest`. Record skipped platform cases and their equivalent coverage.
  Run `uv run prek run --all-files` before release.

## Bluetooth compatibility

- [ ] Exercise BlueZ, WinRT, CoreBluetooth, an ESPHome proxy and an unfamiliar
  Bleak backend. TCP and Wi-Fi device commands cannot start a claim.
- [ ] Subscribe before START. Derive the frame limit from ATT MTU minus three
  on each connection, capped at 244. Use 20 when the MTU is unknown. A fresh
  claim sends START directly, appending the limit below 101. HELLO declares
  the limit and splits below 86. Check both thresholds and never retry a
  refused START. Older whole-only firmware may refuse the fallback.
- [ ] Split START, SUBMIT, HELLO and FINISH at uneven boundaries even when
  they fit in one write. Send HELLO's version byte alone. Verify the device
  waits for LAST, including an empty LAST after a complete body. Discard
  partial requests only after more than five seconds of active loop time.
  Reject short non-final replies. Ignore other commands' notifications.
  Check that each reply fragment gets a fresh five-second read timeout
  within the claim deadline. A busy display rejects ordinary login on the
  first HELLO write.
- [ ] At MTU 23 check correction, installation, reconnect and recovery. Reject
  missing, duplicate, out-of-order and truncated fragments. Discard partial
  messages on disconnect. Test protected reads separately on a capable link.
- [ ] Test the display's limits below, at and above the boundary. A refusal
  leaves all saved keys and the recovery cursor unchanged. Reconnecting on a
  capable link succeeds without resetting the display.

| Exchange | Minimum write bytes | Minimum notification bytes | Minimum ATT MTU |
| --- | ---: | ---: | ---: |
| Compact handshake | 20 | 20 | 23 |
| Whole claim through installation | 101 | 97 | 104 |
| Whole login and recovery | 86 | 85 | 89 |

## Real display procedure

1. Use a configured, unclaimed test display running compatible firmware.
   Confirm the selected route, especially for a proxy run where a local
   adapter could otherwise handle the connection.
2. Select the display, confirm its identity and start a fresh claim. Check
   that the entire code is readable. On one run, enter an incorrect code
   once, then enter the correct code during the same attempt.
3. Confirm that the claim succeeds and on a link with room for sealed records, a protected read works on the same
   connection. Disconnect and close the client process.
4. Start a new process using the same store. Reconnect and confirm login, then repeat the
   protected read if supported without entering a code or creating a new claim.
5. In a separate recovery test, interrupt the client after staging the owner
   credential and before local confirmation. Restart with the same store.
   Verify that recovery confirms the installed credential or preserves the
   pending record if ownership remains uncertain.

For each result record the date, client commit, firmware version, OS and CPU,
Python distribution and version, adapter route, test outcome and a sanitized
evidence reference. Keep claim codes, owner keys and key store contents out of
the report. Mark incomplete cases as pending and link any failures to an issue.
