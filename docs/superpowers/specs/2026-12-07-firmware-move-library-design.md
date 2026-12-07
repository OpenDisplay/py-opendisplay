# Firmware move and update helpers for library callers

Date: 2026-12-07. Status: design, awaiting approval.

## Why

The Home Assistant integration is about to offer 2.x BG22 displays the move to firmware 3
(HA spec `docs/superpowers/specs/2026-12-07-bg22-firmware-3-move-design.md` in
OpenDisplay/Home_Assistant_Integration). Building it showed that HA was re-implementing library
knowledge: how a 2.x config plans once the display runs 3.x, which release file moves a chip from
2.x, how to drive the Silicon Labs AppLoader robustly through a Bluetooth proxy, and how to fetch
and check release files against the manifest. The library already holds thinner or private
versions of each. Moving them here gives one implementation for HA, the CLI and the setup runner,
and closes a CLI gap: `opendisplay migrate --dry-run` on a 2.x device prints "not a 3.x device"
although `Firmware_Unified/docs/UPGRADING.md` says it plans the move.

## What changes

### 1. `update()` takes 2.x BG22 displays; a shared AppLoader flash

- `firmware.update(device, image, ...)` stops refusing every 2.x display. A 2.x display whose
  target goes through the AppLoader (EFR32BG22) is accepted, for a 2.x image (a Firmware_Silabs
  patch) and for the move image (Firmware_Unified `ble-ota-from-2x`). Other 2.x targets keep the
  refusal (their move needs USB, or the setup flow). The image check (`.gbl` magic) applies as for
  3.x.
- A 2.x display is connected with `connect(..., encryption_key=LegacyKey(...))` as today.
- Security for a 2.x display: the connected `Device` already authenticated with the legacy key, so
  ENTER_DFU (0x0051) is sent on that link as today in `_update_apploader`. SEC2 rules apply to 3.x
  only, unchanged.
- The AppLoader step gains what HA learned on proxies (`update.py` in the HA integration,
  `async_install`): before ENTER_DFU, request a GATT-cache clear for the address
  (`clear_gatt_cache()`), so the AppLoader connection re-discovers the OTA service instead of the
  app's cached table.
- New public `firmware.flash_apploader(address: str, image: bytes, *, find_device: FindDevice |
  None = None, on_progress: Callable[[int, int], None] | None = None) -> None`: find the device
  (retrying as `_find` does) and run `perform_silabs_ota`. It is what `_update_apploader` and the
  setup runner's 2.x step call after ENTER_DFU, and what a caller uses for a display already in its
  AppLoader (an interrupted update), where no app connection exists. Raises `OTAError` /
  `BLEConnectionError` as `perform_silabs_ota` and `_find` do.
- Outcome after a move: `update()` reconnects as today; the `UpdateResult.version_after` is the
  3.x version, and `device.profile.needs_migration` is then true (drive data missing). The result's
  `detail` says the panel needs its drive data (`plan_migration` / the caller's repair). The config
  is not rewritten by `update()` for a move: `_store_for_new_firmware` only converts form, and
  adding drive data stays the caller's confirmed step.

### 2. `ReleaseDownloader` for async callers

- New keyword `fetch: Callable[[str], Awaitable[bytes]] | None`: an async fetcher used instead of
  `get` (blocking, run in a thread). Passing both is a `ValueError`.
- New keyword `store: bool = True`: `False` keeps nothing on disk (no cache read or write). HA
  passes `store=False` and its aiohttp fetcher.
- Unchanged: the manifest and files come from the release download URLs; the SHA-256 check;
  `tag=None` asks the GitHub API for the latest tag (HA passes a tag, so it makes no API call here).

### 3. Planning the move and finding its file

- New `panels.plan_move(config: GlobalConfig | None, db: PanelDatabase, *, experimental: bool =
  True) -> MigrationPlan`: the plan for the profile the display will have on firmware 3
  (`build_profile` with firmware 3.0.0, the given config, no identity), i.e. what
  `plan_migration` will say after the move. No I/O.
- `opendisplay migrate --dry-run` on a 2.x display prints that plan (headed as the plan for after
  the move to firmware 3) instead of "not a 3.x device". Without `--dry-run` on 2.x it still
  writes nothing and says to update first.
- New `ReleaseManifest.move_from_2x(ic_type: int) -> BoardRelease | None`: the board of this chip
  whose release has a `ble-ota-from-2x` flow (`from_2x_files` non-empty), else `None`. The
  IC-type → chip map `_CHIPS` moves from `setup/runner.py:54` to `firmware/releases.py` as
  `CHIP_BY_IC_TYPE`, used by both.

## Goals, non-goals, anti-goals

- Goal: HA's move and 2.x install use only public library calls; the CLI plans a move on 2.x.
- Non-goal: changing the HA integration (its own plan follows on this release); moving GitHub
  latest-release polling, tokens or rate limiting into the library; nRF moves.
- Anti-goal: `update()` writing drive data on its own after a move (the repair/`migrate` confirms
  it, including untested presets).

## Approaches considered

- **Extend `update()` plus a small public `flash_apploader`: chosen** (user, 2026-12-07). HA's
  2.x and 3.x installs become one call; the recovery case keeps a public entry point.
- A separate install function beside `update()`: two update paths to keep in step, and HA keeps two.
- Leaving planning/manifest lookup in HA: duplicates library knowledge; CLI gap stays.

## Constraints

- mypy strict, pylint limits as tuned (`facade.py` ≤ 1500 lines; fit code to the limits).
- Public API changes are pinned by `tests/unit/data/public_api.json`; update it.
- README updated in the same branch for user-visible API/CLI changes (`update()` on 2.x, the
  downloader keywords, `plan_move`, `migrate --dry-run` on 2.x).
- Version and CHANGELOG via release-please (`feat:` commits); no manual bump.
- macOS cannot run the AppLoader OTA (CoreBluetooth GATT cache); hardware checks of part 1 go
  through HA with an ESPHome proxy, or a phone.

## Left to the builder

- Exact refusal wording for 2.x targets other than BG22.
- Whether `flash_apploader` takes the scan attempts as a constant (as `_find`) — yes unless a test
  needs otherwise.
- Test doubles: the existing `tests/unit` fakes for `perform_silabs_ota` and the device.

## Test plan

- Unit: `update()` accepts a 2.x BG22 with a `.gbl` and refuses a 2.x nRF/ESP32; the GATT-cache
  clear is requested before ENTER_DFU; `flash_apploader` finds and flashes, raises when not found;
  the runner's 2.x step goes through `flash_apploader`; `ReleaseDownloader` with `fetch`, with
  `store=False` (no files written), and with both fetchers (ValueError); `plan_move` on the
  OD1F9BE2 2.3.0 config (panel 0x0038) is needed and not blocked, and blocked for panel 0;
  `move_from_2x(EFR32BG22)` finds the `bg22` board in a 3.3.2-shaped manifest, `None` for ESP32;
  `migrate --dry-run` on a 2.x fake prints the move plan.
- Hardware: through the HA piece (proxy), after this library release.
