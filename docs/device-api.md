# Device API

Two surfaces talk to a display:

- **`opendisplay.connect(...) -> Device`** — the current entry point. `Device` exposes `profile`,
  `config`, `display`, `security`, `firmware`, and `legacy` (the wrapped facade below).
- **`OpenDisplayDevice`** — the original facade, still supported and reachable as `dev.legacy` on a
  connected `Device`. Use it for what `Device` does not offer yet; it will be deprecated once
  `Device` covers everything. All examples below that use `device.<method>` work on
  it directly.

```python
import opendisplay

async with opendisplay.connect("AA:BB:CC:DD:EE:FF") as dev:
    ...
    device = dev.legacy            # OpenDisplayDevice, for anything not yet on Device
```

## Profile and interrogation

`dev.profile` is built on connect from the firmware version, the stored config and (firmware 3.0+)
the device identity:

```python
print(dev.profile.generation, dev.profile.width, dev.profile.height, dev.profile.configured)
print(dev.profile.needs_migration)      # a 2.x-updated 3.0 device that still needs drive data
print(dev.profile.third_party, dev.profile.config_read_only, dev.profile.permissions)
```

The legacy facade interrogates the config automatically on connect:

```python
async with OpenDisplayDevice(mac_address="AA:BB:CC:DD:EE:FF") as device:
    config = device.config                       # automatic interrogation on first connect
    print(f"IC Type: {config.system.ic_type_enum.name}")
    print(f"Displays: {len(config.displays)}")
    print(f"Sensors: {len(config.sensors)}")
    print(f"WiFi config present: {config.wifi_config is not None}")
```

Skip interrogation if the device info is already cached:

```python
from opendisplay import DeviceCapabilities
from opendisplay.models.enums import ColorScheme

# Provide cached config to skip interrogation
device = OpenDisplayDevice(mac_address="AA:BB:CC:DD:EE:FF", config=cached_config)

# Or provide minimal capabilities
capabilities = DeviceCapabilities(296, 128, ColorScheme.BWR, 0)
device = OpenDisplayDevice(mac_address="AA:BB:CC:DD:EE:FF", capabilities=capabilities)
```

### Firmware version and identity

```python
fw = await device.read_firmware_version()        # TypedDict: major, minor, patch, sha
print(f"Firmware: {fw['major']}.{fw['minor']}.{fw['patch']}")
print(f"Git SHA: {fw['sha']}")

ident = await device.read_ident()                # firmware 3.0+: board, chip, protocol version
sec = await device.read_sec_status()             # firmware 3.0 security state
```

### Configuration inspection

```python
from opendisplay import BoardManufacturer

async with OpenDisplayDevice(mac_address="AA:BB:CC:DD:EE:FF") as device:
    manufacturer = device.get_board_manufacturer()
    if isinstance(manufacturer, BoardManufacturer):
        print(f"Manufacturer: {manufacturer.name}")
    else:
        print(f"Manufacturer ID (unknown): {manufacturer}")
    mfg = device.config.manufacturer
    print(f"Manufacturer slug: {mfg.manufacturer_name or f'unknown({mfg.manufacturer_id})'}")
    print(f"Board model: {mfg.board_type_name or f'unknown({mfg.board_type})'}")
    print(f"Board revision: {mfg.board_revision}")

    display = device.config.displays[0]
    print(f"Panel IC: {display.panel_ic_type}")
    print(f"Rotation: {display.rotation}")
    print(f"Supports ZIP: {display.supports_zip}")
    print(f"Supports Direct Write: {display.supports_direct_write}")

    system = device.config.system
    print(f"IC Type: {system.ic_type_enum.name}")
    print(f"Has external power pin: {system.has_pwr_pin}")

    power = device.config.power
    print(f"Battery: {power.battery_mah}mAh")
    print(f"Power mode: {power.power_mode_enum.name}")

    wifi = device.config.wifi_config           # firmware packet 0x26, when present
    if wifi is not None:
        print(f"WiFi SSID: {wifi.ssid_text}")
        print(f"WiFi server: {wifi.server_url_text}:{wifi.server_port}")
```

## Writing configuration

```python
async with opendisplay.connect("AA:BB:CC:DD:EE:FF") as dev:
    config = await dev.config.read()
    config.displays[0].rotation = 1
    await dev.config.write(config)       # writes, then reads back and refreshes the profile
    await dev.legacy.reboot()            # many changes need a reboot to take effect
```

On the legacy facade the same is `await device.write_config(config)` then `await device.reboot()`.

`write_config()` requires `system`, `manufacturer`, `power`, and at least one display.
When present, optional `wifi_config` (packet `0x26`) is preserved on write.
A display whose config is read-only (third-party firmware, or an OpenDisplay config locked with
`firmware_flags` CONFIG_READ_ONLY) refuses the write with `ConfigReadOnlyError`; nothing is stored,
and retrying does not help. It refuses `clear_config()` with `ConfigClearError`.

`dev.config.clear()` / `device.clear_config()` erases the stored config (CONFIG_CLEAR 0x0045) and
refreshes the profile. A claimed firmware 3.0 device keeps its reset-pin settings (the 0x27 packet).

### JSON Import/Export

Export and import configurations using JSON files compatible with the [Open Display Config Builder](https://opendisplay.org/firmware/config/) web tool:

```python
async with OpenDisplayDevice(mac_address="AA:BB:CC:DD:EE:FF") as device:
    device.export_config_json("my_device_config.json")     # export current config

config = OpenDisplayDevice.import_config_json("my_device_config.json")

async with OpenDisplayDevice(mac_address="BB:CC:DD:EE:FF:00") as device:
    await device.write_config(config)
    await device.reboot()
```

`import_config_json()` raises `ValueError` if required packets (`system`, `manufacturer`, `power`) or all display packets are missing.
JSON packet id `38` (`wifi_config` / TLV `0x26`) is supported for import/export.

`config.system.sleep_hold_pins` holds up to eight GPIO slots in wire order. Device reads return all eight slots,
and writes zero-pad shorter tuples. Both `0` and `0xff` mark unused slots. Bit `i` of `config.system.sleep_hold_high`
selects high when set and low when clear. The firmware ignores mask bits for unused slots, and the library preserves them.
JSON includes both named fields and the Config Builder's 15-byte `reserved` hex blob when any of those bytes is nonzero.
An all-zero blob exports as `"reserved": "0x0"`. On import, named fields override conflicting hold bytes and log a warning.

The CLI equivalent is `opendisplay export-config` / `opendisplay write-config` (see [cli.md](cli.md));
`export-config` keeps config packets this library does not recognise in an `unparsed_tail` field, so writing the file back restores them.

### Third-party displays and read-only configs

The OpenDisplay standard (protocol 2.9 § 11.7) lets other vendors' firmware implement the
protocol. Such a display answers READ_IDENT with `fw_target` 0x80; its vendor is the config's
`manufacturer_id` and its version is what 0x0043 reports, which says nothing about OpenDisplay
firmware, so the library derives no behaviour from it. Byte 16 of packet 0x02,
`ManufacturerData.firmware_flags`, carries THIRD_PARTY (bit 0) and CONFIG_READ_ONLY (bit 1).

`dev.profile` says who runs the display (`third_party`, `config_read_only`) and what may be
offered for it (`permissions`):

| display                         | config write              | presets / drive | firmware update | factory reset |
|---------------------------------|---------------------------|-----------------|-----------------|---------------|
| third-party, read-only          | no                        | no              | no              | no            |
| third-party                     | plain packets, a warning  | no              | no              | no            |
| OpenDisplay firmware, read-only | no                        | no              | yes             | yes (unlocks) |
| OpenDisplay firmware            | yes                       | yes             | yes             | yes           |

`dev.config.write()` refuses a read-only config with `ConfigReadOnlyError` and, on a third-party
display, a config with presets or drive packets with `NotPermittedError`, before anything is sent.
`dev.config.plan_migration()` raises `NotPermittedError` where presets are not offered, and
`firmware.update()` refuses a third-party display with `UpdateRefusedError`. Home Assistant and
other clients read `profile.permissions` to hide what does not apply, such as the update entity.

`fw_target` decides, not byte 16: on OpenDisplay firmware a THIRD_PARTY bit is a config copied from
a third-party display (`profile.copied_third_party_flag`, shown by `opendisplay info`), and a
config write clears it, since OpenDisplay firmware from protocol 2.9 refuses such a config. A
third-party display reports its flags itself, so byte 16 is written back as read. Setting
CONFIG_READ_ONLY on OpenDisplay firmware locks the config until a factory reset (five quick power
cycles) or a reflash; the write warns about it. Firmware 2.x does not know byte 16 and ignores it.
JSON exports carry `firmware_flags`; JSON from the Config Builder, which has no such field, reads it
as 0.

## Image slots

On firmware with an image store, use `OpenDisplayDevice` (or `dev.legacy` from
`opendisplay.connect()`) to store a full image and queue it for display later.

```python
info = await device.flash_info()
if info.mounted:
    await device.store_image(0, image)
    slots = await device.flash_list()
    await device.flash_display(0)
    await device.flash_erase(0)
```

`flash_info()` reports an unavailable store as `mounted=False` when the firmware
implements the commands. Unsupported firmware raises `SlotStoreNotSupportedError`.
`backend` is `None` for raw flash and `1` for SD. `flash_list()` reads every page and
returns slots in index order. Only `FlashSlotState.VALID` has a CRC-32 digest. A
full page needs a BLE ATT MTU of at least 198 bytes in plaintext or 215 with SEC2.

`store_image()` accepts the same encoding and dithering options as `upload_image()`
and returns the processed image after the device confirms the slot commit. The
panel keeps showing its previous image until a display command or device action
changes it. `flash_display()` returns once the device queues the refresh.
`flash_erase()` without an index erases every slot.
In an encrypted session on released firmware through 3.4.0, a refused erase or
display of slot 0 surfaces as `Sec2RecordError` because index 0 is
indistinguishable from SEC2 record error code `0x00`.

A failed or uncertain store needs a fresh arm before retrying. Call
`store_image()` again to arm and send the frame in one operation. Use
`flash_list()` to check the slot if commit was uncertain. A committed config
write invalidates a pending arm on current firmware.

`flash_preload(slot)` arms the next low-level full-frame START on the same
connection. It is intended for callers managing their own frames with
`send_raw()`. To store with the library's image uploader, call `store_image()`.
Calling `upload_image()` after `flash_preload(slot)` attempts to disarm before
sending any panel upload. `flash_preload(None)` explicitly requests and
confirms disarm.

A valid START ACK during `store_image()` confirms that the device took the arm.
The next panel upload on the same connection can skip disarm, including on
store-capable firmware before protocol 2.10. If the arm may still be pending,
panel uploads require a disarm ACK. Firmware before protocol 2.10 can refuse
disarm. If `SlotStoreNotSupportedError` reports "arm clearance is unconfirmed",
disconnect and reconnect before the next panel upload on current firmware,
where the arm is scoped to the connection. On BG22 firmware through 3.4.0, an arm set
while a failed PIPE transfer is still in its fatal state can survive a disconnect.

On pre-2.10 nordic-zephyr firmware, an arm sent but never spent can survive a
reconnect. The host cannot detect it on the new connection, and the next full
upload can be stored in the armed slot instead of being shown. The protocol
does not define a safe host abort command to clear an idle legacy arm.
A malformed INFO reply raises `InvalidResponseError`.

### Multi-pass Playback

For stored multi-pass playback, pass the config-declared drive mode explicitly when you upload.

```python
result = await device.store_drive_image(None, image, mode="colour16")
print(result.detail.index, result.detail.availability)
```

The upload stores a replayable image without refreshing the panel. It uses the
installed mode and calibration, encodes a full frame per pass, and returns the
processed image only after the device confirms commit and a fresh slot detail
matches the expected mode, pass count, scheme and digest. Experimental modes
require `allow_experimental=True`. A temporary playback restriction can coexist
with a verified commit. Read `result.detail.sensor_min_c` and
`result.detail.sensor_max_c` for the effective sensor window when the firmware
reports one.

Passing `None` chooses the lowest suitable free or reusable run on raw flash, or
the lowest free index on SD. Raw flash needs one adjacent slot per pass. To
replace an existing raw group in place, supply its head index explicitly and
use the same pass count. To restart an unfinished SD reservation, supply its
index and `restart_sd=True`. Replacing a committed SD image requires a separate
explicit erase. Confirm the current occupant before any erase and keep
exclusive writer control through discovery and erase. A torn, ungrouped BAD
index can block raw reuse and must be handled separately from its neighbors.

`flash_slot_detail(slot)` reads the physical index's role, stored identity and
playback availability. Check the head index before calling `flash_display()`.
That call confirms queueing. Firmware checks availability again before drawing.
`flash_store_diagnostic()` reads backend status even when the store is
unmounted. Multi-pass image storage requires protocol 2.13 or newer and successful indexed
discovery on the mounted backend. A diagnostic can identify a read-only store,
possible prior color map, recovery block or unsupported medium. Preserve the
store when the map or layout is uncertain. If a config edit changes the store
layout or the records that define a multi-pass image, the edit can leave allocated
images unavailable until the matching config returns or the images are re-uploaded.

After a lost reply, reconnect if the library retired the connection and
rediscover the store with `flash_info()` and `flash_slot_detail()` before deciding
whether to upload again. Matching metadata after an uncertain attempt gives
evidence about the current occupant. When `NamedStoreUnconfirmedError` carries
the intended identity, use `error.expected.matches(detail)` on the fresh
record. An explicit retry reads the config and
renders the image again. `NamedStoreVerificationError` means the device sent its
commit confirmation and the host could not verify the resulting metadata.
Custom transports used for this operation must deliver ordered commands and may
expose a `link_identity` property that changes on reconnect. Requests must stay
on the connection that submitted them.

## Qualified image stores

Use `dev.stores` on an active connection to inspect and address several configured
image stores. Qualified discovery requires READ_IDENT protocol 2.14 or newer and
a valid store directory from the device.

```python
from opendisplay import StoreFlag, connect

async with connect("OD4064C9", key_store=key_store) as dev:
    stores = dev.stores
    directory = await stores.discover()
    if directory is None:
        print(await dev.legacy.flash_info())
    else:
        for store_id in directory.ids:
            info = await stores.info(store_id)
            print(info.id, info.backend, info.location, info.state)
            if info.ref is not None and info.supports(StoreFlag.SLOT_LIST):
                print(await stores.list_slots(info.ref))
```

An empty directory is valid. Inventory includes unavailable locations and
describes the observed medium without writing it. The store ID identifies a
location and `info.ref` binds an operation to the inspected medium on the
current connection and session. Rediscover after reconnecting, renewing an
owner session, or changing config. If a binding becomes stale, inspect the
new medium before choosing another operation.

Owner operations require a claimed device and a sealed SEC2 BLE session.
For compatible unadopted media, show the inspected store to the owner and
call `await stores.adopt(info.ref, confirmed=True)` after the owner agrees.
Adoption preserves the medium's bytes. On an eligible raw store, call
`prepared = await stores.prepare_initialize(info.ref)` and show
`prepared.prompt` to the owner. This only re-reads INFO; nothing is written.
After separate consent to reformat the approved region, call
`await stores.confirm_initialize(prepared, confirmed=True)`. It sends one
INITIALIZE carrying the reference and state the owner saw, re-reading INFO
first if another INFO was read since and refusing if either changed. It is
never retried: after any failure, inspect again and ask for consent again.
For an incompatible layout the prompt includes the option to try earlier
matching firmware or configuration to recover images. Adoption and
initialization each return a fresh reference.

`write(ref, slot, data)` accepts an uncompressed full frame already encoded
for the device. It uses Direct by default and supports `pipe=True` for a
store advertising PIPE. Pass `replace_digest=` with the current ordinary
image's digest to explicitly replace it. `write_named(ref, slot, frames,
mode=..., passes=..., scheme=...)` accepts prepared passes for the device's
configured mode. To restart an unfinished matching SD reservation, pass
its inspected `restart_fingerprint=`. Both write methods wait for the
device's store completion.

`display(ref, slot)` reads the current slot guards and queues the image.
`erase(ref, slot)` and `erase_all(ref)` perform logical deletion on the
selected store. An unusable reply closes the connection. Reconnect and
inspect the original store before deciding what to do about an uncertain
operation. The legacy methods keep their existing single-store scope.

When advertised, `reset_report()` returns the durable report for the current
owner, including incomplete and unsanitized outcomes. Report entries have
durable indexes and can share the same historical store ID. Use the report
epoch and the exact entry index with `retry_reset(epoch, entry)` or
`retire(epoch, entry)`. These operations require trusted physical
confirmation on the device. The report carries no historical geometry, so
`retry_reset()` waits up to ten minutes for a reply and accepts a `timeout=`
override in seconds. Read the report again before any further recovery action.

## Slideshow sources and status

A device that reports protocol 2.15 or later and advertises
`StoreCapability.SLIDESHOW` supports persistent source order. Use
`configure_slideshow()` on a claimed SEC2 BLE owner connection. This preference
is stored separately from the board configuration. Read status on any
connection that can discover the extension.

```python
from opendisplay import SlideshowMode, SlideshowPreference, StoreCapability, connect

async with connect("OD4064C9", key_store=key_store) as dev:
    stores = dev.stores
    directory = await stores.discover()
    if directory is not None and directory.capabilities & StoreCapability.SLIDESHOW:
        await stores.configure_slideshow(SlideshowPreference(SlideshowMode.ORDERED, (7, 0)))
        status = await stores.slideshow_info()
        print(status.preference.ids, status.cursor, status.glass)
```

Choose up to eight distinct configured store IDs in playback order, including
locations whose media are currently unavailable. Playback skips unavailable
stores. Status preserves saved IDs even after their locations are removed from
the directory. Compare `status.preference.ids` with `directory.ids` and
`stores.info(id)` to distinguish removed locations from configured ones with
unavailable media. Select `SlideshowPreference(SlideshowMode.LEGACY)` to restore
the default single-store playback.

The cursor advances when the device accepts a draw for playback. The glass
identity describes a completed draw and includes its digest and mode
fingerprint. Either field can independently be `None` if the identity is
unknown. Use `stores.info(id)` to inspect the current medium before acting on a
status reference. After a lost or unusable configuration reply, reconnect,
rediscover and read the persisted preference before deciding whether to write
again.

## Action tables and slideshows

```python
from opendisplay import SlideshowConfig, connect

async with connect("OD4064C9") as dev:
    device = dev.legacy
    info = await device.set_slideshow(SlideshowConfig(next_button=0, prev_button=1, timer_minutes=30))
    print(info.inactive)
    entries = await device.read_action_table()
    await device.set_slideshow(None)
```

Choose `timer_minutes` for awake playback or `on_wake=True` for unattended
timer wakes, or use only buttons. The awake timer cannot wake a sleeping device.
On a battery ESP32, wake playback runs at the configured deep-sleep interval.
`shuffle=True` applies to advances. Previous follows the device's playback history.

The helper owns enabled, single-step `DISPLAY_NEXT` and `DISPLAY_SHUFFLE` actions
on a single button, positive `TIMER`, or zero-argument `WAKE`, and single-step
`DISPLAY_PREV` actions on a single button. Owned entries have zero step arguments
and delay and only the enabled flag set. A manually authored entry with this
exact shape is treated the same way. Other entries retain their order. If one
would shadow a requested action, the edit raises `ValueError`. On ESP32, a non-empty
action table disables built-in LED and buzzer feedback on button presses.

`read_action_table()` returns the first non-empty table as a tuple of `ActionEntry` values
or `None` if absent. `write_action_table(entries)` replaces it and removes any
duplicate packets. Pass `None` to remove the table or an empty sequence to store
an empty packet, which the runner skips. `GlobalConfig.action_table` exposes the
first non-empty packet.
`parse_action_table(body)` and `serialize_action_table(entries)` in
`opendisplay.protocol.actions` convert the packet body and preserve unknown
values. A malformed table raises `ConfigParseError` because an edit would lose bytes.

For an explicit qualified action, first discover a device advertising
`StoreCapability.ACTION`, then pass
`ActionStep(ActionEffect.DISPLAY_STORE_SLOT, store_id, local_slot)` in an
entry to `write_action_table()`. The action targets the current eligible
image at that configured location even when it is outside the slideshow
order. If the target is unavailable, the step draws nothing.
`DISPLAY_SLOT` continues to address the legacy store.

`read_action_info()` returns `ActionInfo`, including `inactive`, the count of
entries with unsupported values, and `tables`, which is `None` on older runners.
The support counts wrap at 256. Writes check for the runner before sending
config and read the counts after a commit. A two-byte unsupported reply raises
`ActionRunnerNotSupportedError`, as does silence on older firmware.
`opendisplay.slideshow.slideshow_messages(entries, config, info, target=...)`
returns playback descriptions and warnings using the config and runner counts.
A lost reply after committing can leave the new config in effect.
A config commit resets the runner. The saved source preference survives ordinary
config writes and clears. On ESP32
it also clears a temporary RTC sleep cycle and restores the stored interval.
`fire_action(host_id=0)` records a HOST event with ID 0–253. Use
`read_action_info()` to see whether a sequence started.

## Power: reboot, power-off, deep sleep

```python
await device.reboot()        # immediate reset; no ACK, the BLE link drops (expected)
await device.power_off()     # cut panel/system power where the hardware allows it
```

Wait a few seconds before reconnecting after a reboot.

### Deep sleep and a wake cycle

`deep_sleep()` puts a battery-powered device to sleep. Without arguments it sleeps its configured
cycle (`power.deep_sleep_time_seconds`); `duration_seconds` sets this one sleep. The link drops, and
that is success.

On ESP32 firmware 3.3.0 and later it can also set the cycle: sleep `duration_seconds` first (one
cycle when left out), then wake every `cycle_seconds` (60 s to 7 days). The device answers before it
sleeps, with the cycle now in force:

```python
async with opendisplay.connect("AA:BB:CC:DD:EE:FF") as dev:
    night = await dev.legacy.deep_sleep(duration_seconds=8 * 3600, cycle_seconds=1800)
    # DeepSleepCycle(status=DeepSleepCycleStatus.RTC, cycle_seconds=1800)
```

- Without `persist` the cycle lives in RTC memory until a reset, a config write or the next such
  call. `persist=True` stores it as `deep_sleep_time_seconds` (at most 65535 s) and updates the
  cached config. Each stored change is a config write, so store the usual cycle and send one-off gaps
  such as the night without `persist`.
- Other devices raise `DeepSleepCycleNotSupportedError` before anything is sent: a Silabs BG22
  sleeps in EM4 with no timer wake, so a cycle there would last until someone pressed a button.
- `DeepSleepRefusedError` means the device refused, for example because deep sleep is disabled in
  its config or it runs on mains power. Unless `code` is 0x00 it is still awake and nothing changed.
- `DeepSleepCycleUnconfirmedError` means no cycle answer came back: the firmware ignored the cycle
  and slept once, or the answer was lost as the link dropped. Read the config or watch the next
  wake to find out.

## Sensors and battery

Advertisements carry battery voltage and chip temperature passively (see
[discovery-and-connection.md](discovery-and-connection.md)); connected, read the configured sensors:

```python
async with opendisplay.connect("AA:BB:CC:DD:EE:FF") as dev:
    for reading in await dev.legacy.read_sensors():
        print(reading.sensor_type, reading.value)      # SensorReading list
```

Turn an advertisement's millivolts into a state of charge:

```python
from opendisplay import voltage_to_percent

pct = voltage_to_percent(adv.battery_mv, chemistry)   # chemistry: CapacityEstimator enum or raw int
```

## LED and buzzer

### LED Activation (Firmware 1.0+)

Trigger the firmware LED flash routine (`0x0073`):

```python
from opendisplay import LedFlashConfig

flash_config = LedFlashConfig.single(
    color=0xE0,            # RGB packed color byte used by firmware
    flash_count=2,         # Pulses per loop (0-15)
    loop_delay_units=2,    # 100ms units (0-15)
    inter_delay_units=5,   # 100ms units (0-255)
    brightness=8,          # 1-16
    group_repeats=1,       # 1-255, or None for infinite
)
await device.activate_led(led_instance=0, flash_config=flash_config, timeout=30.0)
```

`activate_led()` waits for the firmware response after the LED routine finishes. If firmware returns an LED-specific error response (`0xFF73`), the method raises `ProtocolError`.
It validates firmware version first and raises on versions below `1.0` where command `0x0073` is not supported.

### Buzzer (command 0x0077)

```python
from opendisplay.models.buzzer_activate import BuzzerActivateConfig

await device.activate_buzzer(buzzer_instance=0, config=BuzzerActivateConfig.single_tone(...))
```

## NFC tag writes (command 0x0083)

Devices with an NFC tag accept NDEF records over BLE:

```python
await device.write_nfc_url("https://opendisplay.org")   # URI record
await device.write_nfc_text("Hello")                    # TEXT record
await device.write_nfc_mime("application/json", b"{}") # MIME record
await device.write_nfc(rec_type, payload)               # raw record; NfcRecordType or int
```

Payloads up to 120 bytes go in a single inline write; up to 512 bytes are chunked. A device without
NFC raises `NfcNotSupportedError`, a failed write `NfcWriteError`.

## Landing URL

Firmware 3.x devices can carry a landing URL (an `https://opendisplay.org/l/?...` link, also readable
from the NFC tag). `device.landing_url()` reads it from the config; the helpers build and parse the
payload format:

```python
from opendisplay import build_landing_url, parse_landing_url, LANDING_URL_PREFIX

url = build_landing_url(...)          # https://opendisplay.org/l/?...
info = parse_landing_url(url)         # LandingInfo
```

## Raw commands (debugging)

Send one command frame and get the raw reply — nothing is checked:

```python
reply = await device.send_raw(bytes.fromhex("0043"), reply=True, timeout=10.0)
```

The CLI equivalent is `opendisplay raw --device OD4064C9 --cmd 0043`.
