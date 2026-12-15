# py-opendisplay

[![PyPI](https://img.shields.io/pypi/v/py-opendisplay?style=flat-square)](https://pypi.org/project/py-opendisplay/)
[![Python](https://img.shields.io/pypi/pyversions/py-opendisplay?style=flat-square)](https://pypi.org/project/py-opendisplay/)
[![License](https://img.shields.io/github/license/OpenDisplay-org/py-opendisplay?style=flat-square)](LICENSE)
[![Tests](https://img.shields.io/github/actions/workflow/status/OpenDisplay-org/py-opendisplay/test.yml?style=flat-square&label=tests)](https://github.com/OpenDisplay-org/py-opendisplay/actions/workflows/test.yml)
[![Lint](https://img.shields.io/github/actions/workflow/status/OpenDisplay-org/py-opendisplay/lint.yml?style=flat-square&label=lint)](https://github.com/OpenDisplay-org/py-opendisplay/actions/workflows/lint.yml)
[![Ruff](https://img.shields.io/endpoint?url=https://raw.githubusercontent.com/astral-sh/ruff/main/assets/badge-v2.json&style=flat-square)](https://github.com/astral-sh/ruff)
[![mypy](https://img.shields.io/badge/mypy-strict-blue?style=flat-square)](https://mypy.readthedocs.io/)

Typed, async Python library (and `opendisplay` CLI) for OpenDisplay e-paper displays over **BLE or WiFi/LAN**:

- Image upload with fitting, rotation, 10 dithering algorithms, and measured per-panel colour palettes
- Partial (flicker-free) updates and firmware 3.0 drive modes, including rectangle and hold-code modes
- TLV device config read/write, with JSON import/export compatible with the Config Builder web tool
- Firmware 2.x encryption and firmware 3.0 claiming/key management
- OTA firmware updates: SMP for firmware 3.x (works on macOS), the Silabs AppLoader for BG22 on 2.x and 3.x, Nordic DFU for 2.x nRF
- Passive advertisement parsing (battery, temperature, buttons), live sensors, NFC tag writes, LED/buzzer, deep sleep

## Installation

```bash
pip install py-opendisplay
```

Optional extras:

| Extra          | Adds                                                            |
|----------------|-----------------------------------------------------------------|
| `[cli]`        | `rich` for the `opendisplay` CLI                                |
| `[wifi]`       | mDNS discovery and use of WiFi/LAN displays (`zeroconf`)        |
| `[nrf-ota]`    | Nordic Legacy DFU for 2.x nRF52 firmware updates                |
| `[silabs-ota]` | Silabs AppLoader OTA for 2.x EFR32BG22 firmware updates         |

```bash
pip install "py-opendisplay[cli,wifi]"
```

Requires Python ≥ 3.13.

## Quick Start

`opendisplay.connect()` is the entry point. It returns a `Device` that describes the device it
connected to — firmware 2.x and 3.0 alike, including a device with no config yet — and picks the
right security scheme (open, 2.x key, or a claimed 3.0 key from the key store) by itself:

```python
import opendisplay
from PIL import Image

image = Image.open("photo.jpg")

async with opendisplay.connect("AA:BB:CC:DD:EE:FF") as dev:      # or name="OpenDisplay-A123", host="192.168.1.50"
    print(dev.profile.generation, dev.profile.width, dev.profile.height, dev.profile.configured)
    await dev.display.show(image)          # upload, fitted and dithered for the panel
    await dev.display.show(image, mode="colour16")   # a drive mode the config declares (firmware 3.0)
    config = await dev.config.read()       # raises NoStoredConfigError when the device has none
```

Discover devices without connecting first:

```python
from opendisplay import discover_devices, discover_ip_devices

devices = await discover_devices()     # BLE: {"OpenDisplay-A123": "AA:BB:CC:DD:EE:FF", ...}
lan = await discover_ip_devices()      # WiFi/mDNS ([wifi] extra): {name: IpDeviceInfo(host=..., port=..., tls=...)}
```

> The older `OpenDisplayDevice` facade is still supported and remains available as `dev.legacy`
> on a connected `Device`. New code should use `opendisplay.connect()`, and `dev.legacy` only for
> what `Device` does not offer yet (reboot, sleep, sensors, LED/buzzer, ...); the facade will be
> deprecated once it does.
> See [docs/device-api.md](docs/device-api.md) for the legacy facade's methods.

## CLI

Run without installing (requires [uv](https://docs.astral.sh/uv/)):

```bash
uvx --from "py-opendisplay[cli]" opendisplay --help
```

```bash
opendisplay scan                                  # BLE devices; --lan for WiFi/mDNS
opendisplay info --device AA:BB:CC:DD:EE:FF       # size, color, firmware, board, drive modes
opendisplay upload --device AA:BB:CC:DD:EE:FF photo.jpg --fit cover --refresh-mode fast
opendisplay upload --device OD4064C9 photo.jpg --mode colour16   # a drive mode the config declares
opendisplay sleep --device AA:BB:CC:DD:EE:FF --first 07:00 --every 1800
opendisplay export-config --device AA:BB:CC:DD:EE:FF config.json
opendisplay write-config --device AA:BB:CC:DD:EE:FF config.json
opendisplay setup --device OD4064C9 --claim       # set up a 3.0 display (or move a 2.x one)
opendisplay update --device OD4064C9             # firmware 3.x update from the latest release
opendisplay claim --device OD4064C9               # direct BLE, compatible claim firmware required
```

The full command reference is [docs/cli.md](docs/cli.md).

## Documentation

| Document                                                            | Contents                                                                 |
|---------------------------------------------------------------------|--------------------------------------------------------------------------|
| [docs/image-pipeline.md](docs/image-pipeline.md)                   | Fitting, rotation, dithering, palettes, refresh modes, partial updates, offline `prepare_image`/`preview_image` |
| [docs/drive-modes.md](docs/drive-modes.md)                         | Firmware 3.0 drive modes, rectangle/hold-code updates, `PartialState`   |
| [docs/device-api.md](docs/device-api.md)                           | The `Device` API and the legacy `OpenDisplayDevice` facade: config, sensors, NFC, LED/buzzer, deep sleep, raw commands |
| [docs/discovery-and-connection.md](docs/discovery-and-connection.md)| BLE and LAN discovery, advertisement parsing, connection reliability, Home Assistant |
| [docs/security.md](docs/security.md)                               | Firmware 2.x encryption, BLE claiming and SEC2 key management        |
| [docs/firmware-updates.md](docs/firmware-updates.md)               | Moving to firmware 3.0, `setup`/`upgrade`, 3.x SMP updates, 2.x OTA      |
| [docs/cli.md](docs/cli.md)                                         | Full `opendisplay` CLI reference                                          |
| [docs/palettes.md](docs/palettes.md)                               | Adding a measured colour palette for a panel                            |

## Development

```bash
uv sync --all-extras
uv run pytest
uv run prek run --all-files    # the lint suite CI runs
```
