# Firmware updates and moving to firmware 3.0

Two different jobs:

- **Firmware updates with `update()`** — over Bluetooth: SMP for a device on 3.x (works on macOS),
  the Silicon Labs AppLoader for a BG22 on 3.x or 2.x (not from macOS).
- **Moving from 2.x to 3.0** — install 3.0 (`opendisplay upgrade`, or `update()` on a BG22), then give
  the device the drive data its panel needs (`opendisplay migrate` / `setup`).
- **Firmware 2.x OTA for nRF52** — the legacy Nordic DFU path for 2.x nRF devices (not macOS).

## Firmware 3.x updates

`dev.firmware.update(image)` updates a device that already runs firmware 3.x, and a BG22 on 2.x, over
Bluetooth. The
method follows the device: mcumgr SMP on ESP32, nRF52840 and nRF54 (built in, no extra needed), the
Silicon Labs AppLoader on a BG22 (the `silabs-ota` extra). nRF52811 and Telink are not supported
yet.

```python
from opendisplay.firmware import ReleaseManifest, UpdateOutcome

manifest = ReleaseManifest.parse(manifest_json)  # the release's manifest.json, as bytes

async with opendisplay.connect(name="OD4064C9") as dev:
    name = manifest.ble_ota_file(dev.profile.ident.board)  # the board READ_IDENT reports
    image = ...  # the release file `name`, downloaded and checked against the manifest
    if not dev.firmware.can_roll_back:
        ...  # a BG22 cannot undo a bad image by itself: ask the user first
    result = await dev.firmware.update(image, on_progress=lambda done, total: print(done, total))
    print(result.outcome, result.version_before, result.version_after, result.detail)
```

`ReleaseDownloader(tag).fetch(name)` (`opendisplay.firmware.download`) downloads a release file and
checks it against the manifest's SHA-256, keeping a copy in the user's cache directory. A caller
with its own async HTTP client passes `fetch=` (a coroutine function: URL to bytes) and, to keep
nothing on disk, `store=False`; Home Assistant does both.

- **Outcomes**: `UPDATED`, `ROLLED_BACK` (the new image did not start and the device is back on its
  old one), `WAITING_IN_BOOTLOADER` (a BG22 in its AppLoader, advertising as `OTA`, waiting for a
  `.gbl`), and `NOT_UPDATED` (for example a transfer cut off part-way, which leaves the old image
  running). `detail` says what to do next.
- **Firmware 2.x**: a BG22 on 2.x is updated the same way, both with a Firmware_Silabs 2.x `.gbl`
  and with the Firmware_Unified file that moves it to 3.x (`ReleaseManifest.move_from_2x(ic_type)`
  names it). After the move the display needs drive data for its panel before it draws: `result.detail`
  says so, and `opendisplay migrate` (or Home Assistant's repair) adds it. `update()` never writes it
  itself. Other chips on 2.x are refused: their first move to 3.0 is `opendisplay upgrade`.
  A display that had a 2.x key keeps it as its 3.x key: connect afterwards with the same 16 bytes
  as a `DeviceKey` (or through a key store), not as a `LegacyKey`.
- **A display already waiting in its AppLoader** (advertising as `OTA`, for example after an
  interrupted transfer): `opendisplay.firmware.flash_apploader(address, image)` sends the `.gbl`.
- **macOS cannot run the AppLoader transfer**: CoreBluetooth hands back the app's cached GATT table, so
  the AppLoader's OTA service is never found. Use Linux, a phone (Simplicity Connect, Partial OTA),
  or Home Assistant with an ESPHome Bluetooth proxy. Before the bootloader, `update()` asks the
  connection to clear its GATT cache, which a proxy honours.
- **Refused before anything is sent** (`UpdateRefusedError`): firmware 2.x on chips other than BG22, claim mode (claim the
  display or call `dev.security.use_without_key()` first), an unclaimed display on firmware 3.5 or
  later (claim it first), and an image for another target or chip.
- **Security**: an unclaimed display before 3.5 takes an update as it is; from 3.5 on, only a
  claimed display is updated. A claimed one is unlocked with a
  sealed ENTER_DFU on its session first, and again after the reboot, to read the image slots
  (the reboot locks SMP again); `dev.firmware.enable_ota()` does only that step.
  An unclaimed display updated from before 3.5 to 3.5 or later may no longer show its image slots.
  `update()` then judges the outcome from the version the display reports, and `detail` says so.
  Claim the display before its next update.
- **Confirmation**: after the reboot, `update()` reconnects and sends one command, which makes the
  new image permanent on ESP32 and nRF. Until then, a reset returns the device to its old image.
- **Time**: an ESP32-S3 image (1.2 MB) takes about 47 s from a Mac, and the reboot and redraw
  that follow take up to 3 minutes. `update()` waits for both. **macOS works for SMP updates.**
- **Version shown**: ESP32 builds before 3.1.0 show 3.0.0 on the boot screen and in
  `read_firmware_version()` whatever they run (Firmware_Unified#103, fixed in 3.1.0). `update()`
  reads the version over SMP, which is correct on every release.
- **Home Assistant** passes `find_device=` (a coroutine giving the `BLEDevice` for an address),
  so the update works through an ESPHome Bluetooth proxy.
- **A stalled or dropped transfer** goes on over a new link at 8 writes per request (what an
  ESPHome proxy's queue carries), up to three times, stopping when a link gains nothing. From 3.1.1
  an ESP32 keeps the upload for 120 s after a drop, so each new link resumes where the last one
  stopped; firmware that dropped it refuses the resume, and the upload starts over from 0.
- **Which image**: from 3.1 on a device reports its release board in READ_IDENT
  (`dev.profile.ident.board`, for example `s3-n16r8`; several boards share a chip), and
  `ReleaseManifest.ble_ota_file(board)` names its image. Older firmware reports none (`None`).
  `opendisplay update` without `--file` does this itself: it reads the board, downloads the image
  from the latest release (`--release TAG` for another) and checks it against the manifest.
  `--board NAME` stands in for a device that does not report its board.

## Moving to firmware 3.0

Firmware 3.0 drives the panel from data in the device's config. A device updated from 2.x needs that
data before it can draw; `dev.profile.needs_migration` says so. The CLI does the move:

```bash
opendisplay backup-config --device OD4064C9 backup.json   # never overwrites a file
opendisplay migrate --device OD4064C9 --dry-run           # show what would change
opendisplay migrate --device OD4064C9                     # write it, then read it back
```

- The drive data comes from the latest Firmware_Unified release (from 3.1.0 on each release
  carries its panel database, checked against the release manifest). `--release TAG` picks
  another release, and `--offline` uses the copy bundled with py-opendisplay, which is also the
  fallback when the release cannot be read. The command prints which one it used.
- On a display still on 2.x, `migrate --dry-run` shows the plan for after the move to firmware 3
  (`panels.plan_move()` in code), so you can check the panel has drive data before updating.
  Without `--dry-run` it writes nothing on 2.x and says to update first.
- `--panel ID` picks the panel (`panel_ic_type`) when the config does not say which one it is.
- `--yes-untested` writes drive data not yet seen working on real glass without asking.
- A panel's preset can carry experimental modes (for example `partial_bw`, `colour16`, `gray4`),
  marked in their 0xAE tail. They are written with the stock modes, and the plan names them.
  `--no-experimental` writes only the stock modes, without the experimental ones and the tables
  and palettes only they use. This applies to drive data being written; a device that already
  has drive data keeps it.
- Modes whose drive sequence is stored deflated (protocol structs 2.8) are left out for firmware
  that cannot inflate them: Firmware_Unified before 3.3.0 and nRF52811 firmware. That firmware
  would treat them as absent. The plan names them (`plan.unsupported_left_out`).
- `--from-backup FILE` restores a backup instead of starting from the device's config. A backup
  that carries secrets (the 2.x key, a WiFi password, FindMy keys) is written to a claimed device
  over its owner's connection (Bluetooth, or WiFi with `--tls`); an unclaimed device does not store
  secrets, so it is refused there unless `--strip-secrets` writes the backup without them. Claim the
  display first to keep them.

In Python, `dev.config.plan_migration()` returns the plan and `dev.config.write(config)` writes a
config and reads it back. `plan_migration(experimental=False)` leaves the experimental modes out,
and `plan.experimental_left_out` names them. `plan_migration(db)` takes a database:
`await PanelDatabase.for_release(manifest, fetch)` builds it from a release (falling back to the
bundled copy), `PanelDatabase.load()` is the bundled copy.

### Frame layout and firmware 3.2

Some panels take their frame in a different byte order: split across two controllers, rows
folded from both ends, column-major, mirrored, LSB-first or one pixel per nibble. Firmware 3.2
(protocol structs 2.5) describes this in the display packet (0x20) with `frame_split`,
`frame_scan`, `part_width`, `part_stride`, `plane_invert`, `pixel_pack` and `row_order`. The
device forwards uploaded bytes unchanged, so the library lays every frame out in that order
before sending it (`opendisplay.encoding.layout`). All zero is the plain row-major frame every
other panel uses. An undefined value, or a combination the OpenDisplay standard does not allow
(protocol 2.9 § 11.5), is refused with `FrameLayoutError` before dithering, because the display
would refuse it at START anyway:

- `pixel_pack` NIBBLE only for 2-bit schemes;
- `row_order` INTERLEAVE only with 2-bit codes, an even height, no COLUMN_MAJOR, no NIBBLE, and a
  part width that is a multiple of 4;
- `frame_split` HALVES only for one-plane schemes, with byte-aligned parts and a `part_stride`
  smaller than the panel width;
- `frame_scan` COLUMN_MAJOR only when a part's row ends on a byte;
- `plane_invert` bit 1 only for two-plane schemes; `part_width` and `part_stride` 0 without HALVES.

The packer is checked byte for byte against Firmware_Unified's own layout code on odd panel
widths (`tests/fixtures/frame_layout_firmware`).

Colour scheme 8 (`BWGBRY_SPLIT`, the dual-controller Spectra 6 panels such as the EE02 and the
reTerminal E1004) is BWGBRY with `frame_split` HALVES, the same frame. Firmware 2.x and
Firmware_Unified 3.0/3.1 need scheme 8; firmware 3.2 refuses it and takes scheme 4 + HALVES. The
library reads either and **writes whichever form the device's firmware takes**, so a config
written through it is always right for that device. An update through the library
(`firmware.update()`, `opendisplay update`, Home Assistant) writes the config again in the new
firmware's form right after the update, and `UpdateResult.detail` says so. A display updated to
3.2 another way (the website, USB) while it stores scheme 8 shows no boot screen and refuses
uploads until its config is written again; an upload then fails with a message that says so, and
`opendisplay migrate` (or any config write) fixes it.
`migrate` also writes the layout a panel's preset needs, for example the GDEY0579F52 5.79" BWRY
(`0x004E`, split + FOLD).

Partial updates fall back to a full frame on a layout that moves pixels.

A layout that moves pixels is sent only to a display that applies it (OpenDisplay standard,
protocol 2.9 § 11.3): one that reports the standard (READ_IDENT `proto_minor` 9 or later), or
OpenDisplay firmware 3.2 or later. Firmware 3.0/3.1 ignores the layout and would draw the frame
scrambled, so the upload is refused with `FrameLayoutError` before anything is sent, and before
dithering. `opendisplay.connect()` already knows the firmware and identity; an
`OpenDisplayDevice` used on its own reads them (0x0043, then READ_IDENT) before its first upload
with such a layout, once. A linear layout, or `plane_invert` alone, costs no extra command.

## Setting up a display (setup and upgrade)

`opendisplay setup` takes a display from wherever it stands to set up, one step at a time:

- **No config, or a config that needs migration:** configure the panel.
- **Check the panel:** draw a test pattern and ask whether it looks right. In setup mode, which
  refuses every draw, ask instead whether the display shows SETUP MODE and its ID.
- **Key:** claim it, or use it without a key.
- **A claimed display with a 2.x key:** rotate that key.

It prints a line as each step starts. When it wrote the config itself, it always checks the panel
afterwards, with a key or without.

`opendisplay upgrade` is the same flow for a 2.x display:

1. **Back up** the config to `--backup` (default `opendisplay-backup-<device>.json`). The backup
   holds the key, so it is written with mode 0600 and never over an earlier file.
2. **Install 3.0.** A BG22 is installed over Bluetooth through its AppLoader, after you type
   `yes`, since it has no old image to return to. A board that needs USB pauses: the command names
   the files and the website flasher and saves its state to `--state-file`.
3. **Go on.** Once the display runs 3.0, run the same command again. It goes on from the state
   file, restores the config from the backup, then sets the display up.

```bash
opendisplay upgrade --device OD5A2F4C --no-key --state-file en05.json
# ... install over USB as it says, then (the display may advertise under a new name):
opendisplay upgrade --device ODD2292B --no-key --state-file en05.json
```

`--claim` / `--no-key` decide the key, otherwise it asks. `--board` names the board when several
share a chip (ESP32-S3), `--config FILE` gives a config when the display has none and there is no
backup, `--release TAG` picks a Firmware_Unified release (default: the latest; files are checked
against its manifest and cached), and `--yes-untested` writes drive data not yet seen on a panel
without asking.

In Python the flow is `opendisplay.setup`:

- `device_state()` and `plan_setup()` say where a device stands and which steps it needs.
- `SetupRun` performs those steps. `run_until_input(open_device)` returns the next request
  (`NeedClaimCode`, `NeedConfirmation`, `NeedWiredInstall`, ...), or `None` once the display is
  set up or the user declined a confirmation. `answer(request, value)` answers it.
- `on_step`, if set, is called with each step just before it runs.
- Answer `NeedClaimSelection` with `True` only after selecting the indicated BLE display.
  Answer each `NeedClaimCode` with the six digits in a private input. On a retry,
  keep the current run and link open. Call `await run.abort_claim()` when dismissing
  the prompt. A restarted run requires a new selection. See [BLE claiming](security.md#claiming-a-display-over-ble).
- `to_json()` / `from_json()` save and restore a run across a restart; the saved run never holds a
  secret. A resumed run reads the device again, so it never repeats a step the device shows as done.

## Firmware 2.x OTA (legacy DFU)

py-opendisplay supports over-the-air updates for 2.x nRF52 devices via their bootloaders. A BG22,
on 2.x or 3.x, and every device on 3.x are updated with `update()` instead (see above); ESP32 has
**no 2.x-style BLE OTA**.

> **macOS not supported for 2.x OTA.** CoreBluetooth caches GATT services and provides no API to
> invalidate the cache. After the device reboots into bootloader/AppLoader mode its GATT service
> table changes, but macOS continues to serve the stale cached services — making the OTA service
> invisible to bleak. 2.x OTA works on Linux (BlueZ) and is the intended path via Home Assistant
> running on a Linux host. (Firmware 3.x SMP updates do work on macOS.)

### Installation

Install the optional OTA dependencies for your device:

```bash
pip install "py-opendisplay[nrf-ota]"      # nRF52840 / nRF52811
pip install "py-opendisplay[silabs-ota]"   # EFR32BG22
```

### nRF52840 / nRF52811 — Nordic Legacy DFU

nRF devices use the Nordic Legacy DFU protocol. After triggering the bootloader, the device reboots and advertises a new DFU service (often at MAC+1). `find_nrf_dfu_device()` polls for up to 30 s to locate it.

```python
from opendisplay import OpenDisplayDevice
from opendisplay.ota import find_nrf_dfu_device, perform_nrf_dfu

with open("NRF52840.zip", "rb") as f:
    firmware_bytes = f.read()

# Step 1: trigger the bootloader
async with OpenDisplayDevice(mac_address="AA:BB:CC:DD:EE:FF") as device:
    await device.trigger_dfu_bootloader()

# Step 2: wait for the DFU device to appear
dfu_device = await find_nrf_dfu_device("AA:BB:CC:DD:EE:FF")
if dfu_device is None:
    raise RuntimeError("DFU device not found after 30 s")

# Step 3: flash
await perform_nrf_dfu(
    firmware_bytes,
    dfu_device,
    on_progress=lambda pct: print(f"{pct:.0f}%"),
    on_log=print,
)
```

Requires the [`nrf-ota`](https://github.com/OpenDisplay-org/nrf-ota) package (`pip install nrf-ota`).

### EFR32BG22 — Silicon Labs AppLoader OTA

A BG22 on 2.x is updated with `dev.firmware.update(image)`, like a 3.x device (see "Firmware 3.x
updates" above): a Firmware_Silabs 2.x `.gbl`, or the Firmware_Unified file that moves
it to 3.x. For a display already waiting in its AppLoader (advertising as `OTA`, for example after
an interrupted transfer), send the `.gbl` directly:

```python
from opendisplay.firmware import flash_apploader

await flash_apploader("AA:BB:CC:DD:EE:FF", gbl_bytes, on_progress=lambda sent, total: print(sent, total))
```

It raises `BLEConnectionError` when the display is not found and `OTAError` when the transfer
fails; the display then keeps waiting in its AppLoader. `opendisplay.ota.perform_silabs_ota()`
remains the lower-level call (a `BLEDevice` already in the AppLoader, progress as a percentage).

### Determining IC type

Use `dev.profile.target` (a `FirmwareTarget`: from the identity on 3.x, from the config's IC type on
2.x) with the firmware generation to select the right path:

```python
from opendisplay.models.ident import FirmwareTarget
from opendisplay.models.profile import Generation

async with opendisplay.connect(address="AA:BB:CC:DD:EE:FF") as dev:
    target, on_3x = dev.profile.target, dev.profile.generation is Generation.V3
    if target == FirmwareTarget.EFR32BG22 or on_3x:
        ...  # dev.firmware.update(image): AppLoader on a BG22, SMP on ESP32 / nRF on 3.x
    elif target in (FirmwareTarget.NRF52840, FirmwareTarget.NRF52811):
        ...  # Nordic DFU path (2.x)
    else:
        ...  # ESP32 on 2.x: no BLE OTA; move it to 3.0 over USB (opendisplay upgrade)
```
