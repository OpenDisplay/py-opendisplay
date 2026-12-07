# Firmware move and update helpers — Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Library callers (HA, the CLI, the setup runner) can plan a 2.x display's move to firmware 3, find the release file that moves it, fetch release files with their own async fetcher, and update a 2.x BG22 over the AppLoader with `update()` / `flash_apploader()`.

**Architecture:** Four additions in existing modules: `panels.plan_move` beside `plan_migration`; `ReleaseManifest.move_from_2x` plus the IC-type→chip map moved into `firmware/releases.py`; `ReleaseDownloader(fetch=..., store=...)`; `update()` accepting 2.x BG22 with a public `flash_apploader()` that `_update_apploader` and the runner's 2.x step share. The CLI's `migrate --dry-run` on 2.x uses `plan_move`.

**Tech Stack:** Python ≥ 3.13, uv, pytest (asyncio_mode=auto), mypy strict, pylint, ruff via prek.

**Spec:** `docs/superpowers/specs/2026-12-07-firmware-move-library-design.md`

## Global Constraints

- `update()` accepts firmware 2.x only for targets updated through the AppLoader (EFR32BG22); every other 2.x target keeps an `UpdateRefusedError`.
- `update()` never writes drive data after a move; its result says the panel needs drive data.
- Before ENTER_DFU on the AppLoader path, request a GATT-cache clear (`device.legacy.clear_gatt_cache()`); its result or failure never stops the update.
- `ReleaseDownloader`: `fetch` (async) and `get` (blocking) are exclusive (`ValueError`); `store=False` reads and writes nothing on disk.
- `plan_move` plans with the profile `build_profile(FirmwareVersion 3.0.0, config, None)`; no I/O.
- `migrate` on 2.x without `--dry-run` writes nothing and says to update first.
- Public API changes are pinned in `tests/unit/data/public_api.json` (regenerate with `UPDATE_API_SNAPSHOT=1 uv run pytest tests/unit/test_public_api_snapshot.py`); add the names HA will import to `HA_IMPORTS` there.
- README updated in the task that changes user-visible API/CLI behaviour.
- Commits: Conventional Commits (`feat:`/`test:`/`docs:`), `uv run git commit` (the prek hook), stage named files only; never bump the version.
- Lint gate: `uv run prek run --all-files` clean at the end of each task.

## Review Focus

1. A 2.x BG22 updated with a 2.x image comes back on 2.x: `update()` must not send READ_IDENT (2.x never answers 0x0046) and must report UPDATED with the 2.x version. Test in Task 4.
2. A move comes back on 3.x needing drive data: UPDATED, `version_after` 3.x, `detail` names the missing drive data. Test in Task 4.
3. On a direct (non-proxy) link `clear_gatt_cache()` returns False or raises `OpenDisplayError`: the update goes on. Test in Task 4.
4. `ReleaseDownloader(tag=None, store=False)` resolves the latest tag and still writes nothing. Test in Task 3.
5. `plan_move(None, db)` (a display with no config) is blocked with the no-display reason, not an exception. Test in Task 1.

---

### Task 1: Plan the move and find its release file

**Files:**
- Modify: `src/opendisplay/panels/migration.py` (add `plan_move` after `plan_migration`), `src/opendisplay/panels/__init__.py` (export)
- Modify: `src/opendisplay/firmware/releases.py` (add `CHIP_BY_IC_TYPE`, `ReleaseManifest.move_from_2x`), `src/opendisplay/firmware/__init__.py` (export `CHIP_BY_IC_TYPE` if the package lists exports)
- Modify: `src/opendisplay/setup/runner.py:54` (`_CHIPS` → import `CHIP_BY_IC_TYPE`)
- Create: `tests/fixtures/configs/bg22_2x_od1f9be2.json` (copy of `~/Developer/Home_Assistant/custom_integrations/opendisplay/tests/fixtures/bg22_2x_config.json`: OD1F9BE2 on Firmware_Silabs 2.3.0, panel 0x0038, secrets zeroed)
- Test: `tests/unit/test_migration.py`, `tests/unit/firmware/test_releases.py`

**Interfaces:**
- Produces:
  - `def plan_move(config: GlobalConfig | None, db: PanelDatabase, *, panel_ic_type: int | None = None, experimental: bool = True) -> MigrationPlan` in `opendisplay.panels` (the keywords pass through to `plan_migration`).
  - `CHIP_BY_IC_TYPE: Final[dict[int, str]]` in `opendisplay.firmware.releases` (the five entries of today's `_CHIPS`).
  - `ReleaseManifest.move_from_2x(self, ic_type: int) -> BoardRelease | None`: the first board of `CHIP_BY_IC_TYPE[ic_type]` with non-empty `from_2x_files`; `None` for an unknown IC type or no such board.

- [ ] **Step 1: Copy the fixture** (`cp` the HA file named above to `tests/fixtures/configs/bg22_2x_od1f9be2.json`). Expected: the file exists; its `findmy_config_raw` key fields are zeros (it was written through `strip_secrets`).

- [ ] **Step 2: Write the failing tests**
  - `test_migration.py::test_a_2x_config_plans_as_it_will_after_the_move`: load the fixture with `config_from_json`; `plan = plan_move(cfg, DB)`; assert `plan.needed and not plan.blocked`, `plan.panel_ic_type == 0x0038`, `plan.entry.name == "EP154YR_200x200"`.
  - `test_migration.py::test_the_same_config_on_2x_plans_nothing`: `plan_migration(cfg, build_profile(FW2-like 2.3.0, cfg, None), DB).reason == "not a 3.x device"` (pins why `plan_move` exists).
  - `test_migration.py::test_a_panel_without_drive_data_blocks_the_move`: fixture with `displays[0].panel_ic_type = 0` → `plan_move(...).blocked is True`.
  - `test_migration.py::test_a_display_without_a_config_blocks_the_move`: `plan_move(None, DB).blocked is True` (Review Focus 5).
  - `test_releases.py::test_the_move_from_2x_by_ic_type`: with the existing `manifest` fixture: `manifest.move_from_2x(ICType.EFR32BG22).board == "bg22"`; `manifest.move_from_2x(ICType.ESP32_S3) is None`; `manifest.move_from_2x(0x99) is None`.

- [ ] **Step 3: Run them to verify they fail**

Run: `uv run pytest tests/unit/test_migration.py tests/unit/firmware/test_releases.py -q`
Expected: FAIL, `ImportError: cannot import name 'plan_move'` / `AttributeError: ... 'move_from_2x'`.

- [ ] **Step 4: Implement** `plan_move`, `CHIP_BY_IC_TYPE`, `move_from_2x`; replace the runner's `_CHIPS` with `CHIP_BY_IC_TYPE`.

- [ ] **Step 5: Run the tests**

Run: `uv run pytest tests/unit/test_migration.py tests/unit/firmware/test_releases.py tests/unit/test_setup_runner.py -q`
Expected: all pass.

- [ ] **Step 6: Commit**

```bash
git add src/opendisplay/panels/migration.py src/opendisplay/panels/__init__.py src/opendisplay/firmware/releases.py src/opendisplay/firmware/__init__.py src/opendisplay/setup/runner.py tests/fixtures/configs/bg22_2x_od1f9be2.json tests/unit/test_migration.py tests/unit/firmware/test_releases.py
uv run git commit -m "feat: plan a 2.x display's move to firmware 3 and find its release file"
```

### Task 2: `migrate --dry-run` plans the move on 2.x

**Files:**
- Modify: `src/opendisplay/cli_migrate.py` (`_migrate_connected`)
- Modify: `README.md` (the `migrate` section)
- Test: `tests/unit/test_cli_migrate.py`

**Interfaces:**
- Consumes: `plan_move(config, db, *, panel_ic_type, experimental)` (Task 1).

Behaviour: when `profile.generation is Generation.V2`, `_migrate_connected` prints `"Plan for after the move to firmware 3:"`, then plans with `plan_move(start, db, panel_ic_type=args.panel, experimental=args.experimental)` and prints it as today (`_print_plan`, blocked → exit 1). Without `--dry-run` it then prints `"The display runs firmware 2.x: update it to firmware 3 first, then run migrate again. Nothing was written."` and returns with exit 0, writing nothing.

- [ ] **Step 1: Write the failing tests** (fake device built with `build_profile(FW2, config, None)`; add a `_device_2x(config)` helper next to `_device`):
  - `test_dry_run_on_2x_prints_the_plan_for_after_the_move`: config `_plain(GLASS_PANEL, ic_type=ICType.EFR32BG22)`; `_migrate("--dry-run")`; text contains `"after the move to firmware 3"` and `"0xB1"`; `device.written == []`.
  - `test_migrate_on_2x_writes_nothing_and_says_to_update_first`: `_migrate()` (no dry run) → text contains `"update it to firmware 3 first"`; `device.written == []`.

- [ ] **Step 2: Run them to verify they fail**

Run: `uv run pytest tests/unit/test_cli_migrate.py -q -k 2x`
Expected: FAIL (text says `not a 3.x device`).

- [ ] **Step 3: Implement** the V2 branch in `_migrate_connected`.

- [ ] **Step 4: README**: in the `migrate` section, one sentence: on a 2.x display `--dry-run` shows the plan for after the move to firmware 3, and nothing is written until the display runs 3.x.

- [ ] **Step 5: Run the tests**

Run: `uv run pytest tests/unit/test_cli_migrate.py -q`
Expected: all pass.

- [ ] **Step 6: Commit**

```bash
git add src/opendisplay/cli_migrate.py README.md tests/unit/test_cli_migrate.py
uv run git commit -m "feat: migrate --dry-run plans the move on a 2.x display"
```

### Task 3: `ReleaseDownloader` for async callers

**Files:**
- Modify: `src/opendisplay/firmware/download.py` (`ReleaseDownloader.__init__`, `_fetch`, `fetch`)
- Modify: `README.md` (where `ReleaseDownloader` is described; add if absent, one paragraph)
- Test: `tests/unit/firmware/test_download.py`

**Interfaces:**
- Produces: `ReleaseDownloader(tag: str | None = None, *, cache: Path | None = None, get: Get | None = None, fetch: AsyncGet | None = None, store: bool = True)` with `AsyncGet = Callable[[str], Awaitable[bytes]]` exported from `opendisplay.firmware.download`.

- [ ] **Step 1: Write the failing tests** (reuse `MANIFEST`, `BASE`, `GBL`, `_manifest_for`):
  - `test_an_async_fetcher_is_awaited_instead_of_a_thread`: `fetch` returns the manifest / image by URL; `await ReleaseDownloader("3.0.2", cache=tmp_path, fetch=fetch).fetch(GBL)` returns the image; the URLs fetched are `[BASE + "manifest.json", BASE + GBL]`.
  - `test_store_false_keeps_nothing_on_disk`: same with `store=False` → result correct, `list(tmp_path.rglob("*")) == []`; a second `fetch(GBL)` fetches the file again (URL list has it twice).
  - `test_the_latest_release_without_storing`: `tag=None, store=False`, fetcher answers `LATEST_URL` with `{"tag_name": "3.0.2"}` → `fetch(GBL)` works, nothing on disk (Review Focus 4).
  - `test_both_fetchers_are_refused`: `ReleaseDownloader(get=..., fetch=...)` → `ValueError`.

- [ ] **Step 2: Run them to verify they fail**

Run: `uv run pytest tests/unit/firmware/test_download.py -q`
Expected: FAIL, `TypeError: ... unexpected keyword argument 'fetch'`.

- [ ] **Step 3: Implement** the keywords: `_fetch` awaits `fetch(url)` when given, else `asyncio.to_thread(get, url)`; with `store=False` skip the cache read and write.

- [ ] **Step 4: README** paragraph: an async caller passes `fetch=` (its own HTTP client) and `store=False` to keep nothing on disk.

- [ ] **Step 5: Run the tests**

Run: `uv run pytest tests/unit/firmware/test_download.py -q`
Expected: all pass.

- [ ] **Step 6: Commit**

```bash
git add src/opendisplay/firmware/download.py README.md tests/unit/firmware/test_download.py
uv run git commit -m "feat: ReleaseDownloader takes an async fetcher and can keep nothing on disk"
```

### Task 4: `update()` on 2.x BG22, and `flash_apploader`

**Files:**
- Modify: `src/opendisplay/firmware/updater.py` (`_check`, `enable_ota`, `_update_apploader`, new `flash_apploader`), `src/opendisplay/firmware/__init__.py` (export `flash_apploader`)
- Modify: `src/opendisplay/setup/runner.py` (2.x step: `flash_apploader` instead of `perform_silabs_ota(image, await self._find(address), None)`)
- Modify: `tests/unit/test_public_api_snapshot.py` (`HA_IMPORTS`: `opendisplay.firmware` → `flash_apploader`, `ReleaseDownloader`; `opendisplay.panels` → `plan_move`), `tests/unit/data/public_api.json` (regenerated)
- Modify: `README.md` (firmware update section)
- Test: `tests/unit/firmware/test_updater.py`, `tests/unit/test_setup_runner.py`

**Interfaces:**
- Consumes: nothing from Tasks 1–3 (independent).
- Produces: `async def flash_apploader(address: str, image: bytes, *, find_device: FindDevice | None = None, on_progress: Callable[[int, int], None] | None = None) -> None` in `opendisplay.firmware.updater`, exported from `opendisplay.firmware`. Finds with `_find` (scan attempts as today), converts `perform_silabs_ota`'s percent to `(sent, total)`, raises `OTAError` / `BLEConnectionError`.

Behaviour:
- `_check`: a 2.x display passes when `_METHODS.get(target) == APPLOADER`; other 2.x targets raise `UpdateRefusedError("The display runs firmware 2.x: only a BG22 is updated over Bluetooth from 2.x; for this display the first move to 3.0 is the setup flow")` (keep the words "first move to 3.0" — an existing test matches them).
- `enable_ota`: unchanged trigger rule; before `trigger_dfu_bootloader()` on the AppLoader path, `await device.legacy.clear_gatt_cache()` inside `try/except OpenDisplayError` (result ignored).
- `_update_apploader`: uses `flash_apploader`; after the reconnect, `read_ident()` only when `device.profile.firmware["major"] >= 3`; when the reconnected profile `needs_migration`, `detail` = `f"The display runs {after}. It needs drive data for its panel before it draws (plan_migration / opendisplay migrate)."`

- [ ] **Step 1: Write the failing tests** in `test_updater.py` (add `clear_gatt_cache` to `_Legacy`: appends `"clear_gatt_cache"`, returns True; a `_Device` flag `needs_migration_after: bool` sets `profile.needs_migration` on reconnect):
  - `test_a_2x_bg22_takes_a_2x_image_without_read_ident`: `_bg22(version="2.2.1", versions_after=["2.3.0"])` → UPDATED, versions `("2.2.1", "2.3.0")`, `device.calls == ["clear_gatt_cache", "enter_dfu", "disconnect", "silabs_ota:OTA", "connect"]` (Review Focus 1).
  - `test_a_2x_bg22_moves_to_3x_and_is_told_it_needs_drive_data`: `_bg22(version="2.3.0", versions_after=["3.3.2"], needs_migration_after=True)` → UPDATED, `version_after == "3.3.2"`, `"drive data" in result.detail`, calls end with `"read_ident"`, no `"write_config"` (Review Focus 2).
  - `test_a_failing_cache_clear_does_not_stop_the_update`: `_Legacy.clear_gatt_cache` raises `BLEConnectionError` → UPDATED (Review Focus 3).
  - Change the refusal parametrize row `({"version": "2.24.0"}, ESP32_S3_IMAGE, "first move to 3.0")` to stay as is (ESP32 on 2.x still refused) and add `({"version": "2.3.0", "target": FirmwareTarget.NRF52840, "ic_type": ICType.NRF52840}, MCUBOOT_IMAGE, "first move to 3.0")`.
  - Update `test_an_unclaimed_bg22_still_needs_enter_dfu_to_reach_its_apploader`'s expected calls to start with `"clear_gatt_cache"`.
  - `test_flash_apploader_finds_and_flashes`: `await flash_apploader(ADDRESS, GBL_IMAGE, find_device=_find_apploader, on_progress=...)` → sent `[GBL_IMAGE]`, progress `(len/2, len), (len, len)`.
  - `test_flash_apploader_raises_when_the_display_is_not_found`: `find_device` always `None` → `BLEConnectionError`.
  - In `test_setup_runner.py`: `test_the_2x_bg22_step_flashes_through_flash_apploader`: monkeypatch `runner.flash_apploader` with a recorder; drive the existing 2.x BG22 upgrade scenario to the install; assert it was called with the address and the `.gbl` bytes.

- [ ] **Step 2: Run them to verify they fail**

Run: `uv run pytest tests/unit/firmware/test_updater.py tests/unit/test_setup_runner.py -q`
Expected: the new tests FAIL (2.x refused; no `flash_apploader`; no `clear_gatt_cache` call).

- [ ] **Step 3: Implement** the behaviour above.

- [ ] **Step 4: Public API**: add the `HA_IMPORTS` names, then `UPDATE_API_SNAPSHOT=1 uv run pytest tests/unit/test_public_api_snapshot.py`; `git diff tests/unit/data/public_api.json` shows only the added names and `ReleaseDownloader`'s new keywords.

- [ ] **Step 5: README**: in the firmware update section: `update()` also updates a BG22 on firmware 2.x (2.x patches and the move to 3.x); after the move the display needs drive data (`opendisplay migrate`); `flash_apploader()` sends a `.gbl` to a display already waiting in its AppLoader. Also note that macOS cannot run the AppLoader transfer (CoreBluetooth GATT cache); use a phone or HA with a Bluetooth proxy.

- [ ] **Step 6: Run the whole suite and lint**

Run: `uv run pytest -q 2>&1 | tail -3 && uv run prek run --all-files`
Expected: all tests pass; every prek hook Passed/Skipped.

- [ ] **Step 7: Commit**

```bash
git add src/opendisplay/firmware/updater.py src/opendisplay/firmware/__init__.py src/opendisplay/setup/runner.py tests/unit/firmware/test_updater.py tests/unit/test_setup_runner.py tests/unit/test_public_api_snapshot.py tests/unit/data/public_api.json README.md
uv run git commit -m "feat: update() takes 2.x BG22 displays; add flash_apploader()"
```
