# Discovery and connection reliability

## BLE discovery

List all nearby OpenDisplay devices without connecting:

```python
from opendisplay import discover_devices, discover_devices_with_adv

devices = await discover_devices(timeout=10.0)              # {"OpenDisplay-A123": "AA:BB:CC:DD:EE:FF", ...}

# Same scan, with each advertisement parsed (battery, temperature, buttons):
found = await discover_devices_with_adv(timeout=10.0)      # {name: (mac, AdvertisementData | None)}

async with opendisplay.connect(name="OpenDisplay-A123") as dev:
    ...
```

## WiFi/LAN discovery and connections

WiFi displays advertise themselves over mDNS (install the `[wifi]` extra) and accept TCP
connections on port 2446:

```python
from opendisplay import discover_ip_devices

lan = await discover_ip_devices(scan_seconds=3.0)
# {"OpenDisplay-A123": IpDeviceInfo(name=..., host="192.168.1.50", port=2446, mac=..., tls=False, fw=...)}

async with opendisplay.connect(host=info.host, port=info.port) as dev:
    await dev.display.show(image)
```

An encrypted or claimed display serves LAN over TLS-PSK instead (the mDNS `tls` TXT flag says so).
Connect with `tls=True` and the display's key; the pre-shared key is derived from it, or pass your own
as `psk=`.

- **Claimed firmware 3.0 display:** the derivation also needs the display's 8-byte UID, which mDNS does
  not carry. Pass `uid=` with a `DeviceKey` or a `key_store=` that holds the owner key. Read the UID
  once over Bluetooth from `dev.security.status.uid`; new claims store it in the index `uid:<16 hex digits>`.
  If the store keeps the key under the display's Bluetooth address, `mac=info.mac` finds the key and
  the UID instead. A missing or contradicting UID raises `Sec2Error` before connecting.
- **Encrypted firmware 2.x display:** pass a `LegacyKey`. Plain bytes without a known UID are also taken
  as a 2.x key.

```python
async with opendisplay.connect(
    host=info.host, port=info.port, tls=True, key_store=store, uid=bytes.fromhex("000102aabbccddff")
) as dev:
    await dev.display.show(image)
```

Claiming and key changes run over Bluetooth only.

The CLI scans LAN devices with `opendisplay scan --lan`.

## Advertisement Parsing

Parse real-time sensor data from BLE advertisements:

```python
from opendisplay import parse_advertisement

adv_data = parse_advertisement(manufacturer_data)
print(f"Battery: {adv_data.battery_mv}mV")
print(f"Temperature: {adv_data.temperature_c}°C")
print(f"Loop counter: {adv_data.loop_counter}")
print(f"Format: {adv_data.format_version}")  # "legacy" or "v1"

if adv_data.format_version == "v1":
    print(f"Reboot flag: {adv_data.reboot_flag}")
    print(f"Connection requested: {adv_data.connection_requested}")
    print(f"Dynamic bytes: {adv_data.dynamic_data.hex()}")
    print(f"Button byte 0 pressed: {adv_data.is_pressed(0)}")
```

`parse_advertisement()` auto-detects both firmware formats without connecting:
- Legacy payload: 11 bytes (`battery_mv`, signed `temperature_c`, `loop_counter`)
- v1 payload: 14 bytes (firmware 1.0+, encoded temperature/battery + status flags)

It also accepts payloads where the manufacturer ID (`0x2446`) is still prefixed.

Track button up/down transitions across packets with `AdvertisementTracker`:

```python
from opendisplay import AdvertisementTracker, parse_advertisement

tracker = AdvertisementTracker()

adv = parse_advertisement(manufacturer_data)
for event in tracker.update(address, adv):
    print(event.event_type, event.button_id, event.pressed, event.press_count)
```

### Live Listener Script

Use the included script to scan and print parsed advertisement data live,
including v1 button transition events (`button_down`, `button_up`, `press_count_changed`):

```bash
uv run python examples/listen_advertisements.py --duration 60 --all
```

## Connection Reliability

py-opendisplay uses `bleak-retry-connector` for robust BLE connections with:
- Automatic retry logic with exponential backoff
- Connection slot management for ESP32 Bluetooth proxies
- GATT service caching for faster reconnections
- Better error categorization

The command characteristic (0x2446) is found by its UUID in service 0x2446, as the OpenDisplay
standard requires, so a display whose firmware exposes more characteristics works too. A stale
proxy cache that lacks it is cleared and the connection retried, as for a missing service.

### Displays that are redrawing

While a display redraws its panel it goes silent: no advertisements, and commands are held until
the refresh ends. A colour (Spectra) panel takes about 30 s. This is the firmware's design, so the
library waits for it:

- After the library itself makes the panel redraw (a config write, `reboot()`, leaving legacy claim mode,
  a key rotation while the key is shown on screen), the next replies, scans and connects to that
  display wait up to 60 s for it, in the same process. A command is never sent twice: the firmware
  answers it after the refresh. Waiting ends as soon as the display answers.
- Otherwise a silent display fails as fast as before, because "redrawing" and "gone" look the same.
  The error then ends with *"If the display is redrawing (some colour panels take about 30 s after a
  power-up, reboot or config change), try again in 30 s."*
- A firmware 3.0 handshake that the display answers with BUSY is retried every 10 s, which stays
  under the display's limit on handshake attempts. RATE_LIMITED is never retried.
- The CLI always allows for a redraw, because you have often just switched the display on. It
  prints `Waiting for the display to finish redrawing...` once when it waits. `--no-wait` gives the
  fast failure instead.

In library code the same waiting is available as `opendisplay.redraw` helpers: `no_wait()`,
`mark_redrawing(...)`, `link(...)`, `remaining(...)` and `retry_busy(op, ...)`.

### Home Assistant Integration

When using py-opendisplay in Home Assistant custom integrations, pass the `BLEDevice` object for optimal performance:

```python
from homeassistant.components import bluetooth
import opendisplay

ble_device = bluetooth.async_ble_device_from_address(hass, mac_address)

async with opendisplay.connect(ble_device=ble_device) as dev:
    await dev.display.show(image)
```

### Retry Configuration

Configure retry behavior for unreliable environments on the legacy facade:

```python
from opendisplay import OpenDisplayDevice

# Increase retry attempts for poor BLE conditions
async with OpenDisplayDevice(
    mac_address="AA:BB:CC:DD:EE:FF",
    max_attempts=6,  # Try up to 6 times (default: 4)
) as device:
    await device.upload_image(image)

# Disable service caching after firmware updates
async with OpenDisplayDevice(
    mac_address="AA:BB:CC:DD:EE:FF",
    use_services_cache=False,  # Force fresh service discovery
) as device:
    await device.upload_image(image)
```
