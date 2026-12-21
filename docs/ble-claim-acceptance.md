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

The local PyCryptodome 4.8.0 checks on Linux and Windows exercised native
password reduction and P-256 scalar multiplication on Python 3.13 and 3.14.
The [platform tests](../tests/unit/sec2/test_claim_platform.py) exercise the
host clock and simulate suspend across the deadline. A real sleep and resume
cycle remains to be tested. Both macOS wheel architectures contain the native
functions. The built-in JSON store supports claims on all three platforms.
Earlier hardware testing at `815a145` confirmed login with a saved owner key.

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
- [ ] Exercise the API and both CLI claim paths on each OS. Each prompt shows
  time and attempts left. Normal line input may echo and preserves leading
  zeroes. Codes and keys stay out of logs. Ctrl+C and end of input cancel.
- [ ] Leave the code prompt unanswered. Expiry or a dropped link must end
  either command without Enter. Setup must stop on failure and leave the next
  answer untouched after success.
- [ ] Start the 180-second deadline at selection. Include time asleep and
  reject late input and callbacks after expiry, cancellation or reconnect.
- [ ] Verify that the built-in JSON store can claim and recover across process
  restarts on each OS without requiring Unix ownership or permission checks.
  Test concurrent updates on POSIX. Simulate interrupted writes and confirm
  recovery preserves unrelated keys.
- [ ] Run the tests on each native runner with `uv sync --all-extras` and
  `uv run pytest`. Record skipped platform cases and their equivalent coverage.
  Run `uv run prek run --all-files` before release.

## Bluetooth compatibility

- [ ] Exercise BlueZ, WinRT, CoreBluetooth, an ESPHome proxy and an unfamiliar
  Bleak backend. Backend class names and missing host MTU reports never block
  an otherwise usable link. TCP and Wi-Fi device commands cannot start a claim.
- [ ] Subscribe before START. Send each request in one acknowledged GATT write
  and receive each reply in one notification. Never split or retry a claim
  message to work around a capacity refusal.
- [ ] Test the display's limits below, at and above the boundary. A refusal
  leaves all saved keys and the recovery cursor unchanged. Reconnecting on a
  capable link succeeds without resetting the display.

| Exchange | Minimum write bytes | Minimum notification bytes | Minimum ATT MTU |
| --- | ---: | ---: | ---: |
| Claim through installation | 101 | 97 | 104 |
| Login and recovery | 86 | 85 | 89 |

## Real display procedure

1. Use a configured, unclaimed test display running compatible firmware.
   Confirm the selected route, especially for a proxy run where a local
   adapter could otherwise handle the connection.
2. Select the display, confirm its identity and start a fresh claim. Check
   that the entire code is readable. On one run, enter an incorrect code
   once, then enter the correct code during the same attempt.
3. Confirm that the claim succeeds and a protected read works on the same
   connection. Disconnect and close the client process.
4. Start a new process using the same store. Reconnect and repeat the
   protected read without entering a code or creating a new claim.
5. In a separate recovery test, interrupt the client after staging the owner
   credential and before local confirmation. Restart with the same store.
   Verify that recovery confirms the installed credential or preserves the
   pending record if ownership remains uncertain.

For each result record the date, client commit, firmware version, OS and CPU,
Python distribution and version, adapter route, test outcome and a sanitized
evidence reference. Keep claim codes, owner keys and key store contents out of
the report. Mark incomplete cases as pending and link any failures to an issue.
