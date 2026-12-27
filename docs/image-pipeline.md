# Image pipeline: fitting, dithering, palettes, refresh, partial updates

Every upload goes through the same pipeline: **rotate → fit → colour-adjust → dither → encode**
(see `opendisplay.device.imaging.prepare_image`). `dev.display.show(image)` and the legacy
`OpenDisplayDevice.upload_image(image)` share it; the full option list is the signature of
`upload_image()`:

```python
await dev.display.show(
    image,
    refresh_mode=RefreshMode.FULL,      # FULL (default) or FAST
    dither_mode=DitherMode.BURKES,      # default
    fit=FitMode.CONTAIN,                # default
    rotate=Rotation.ROTATE_0,           # default
    compress=True,                      # zlib on the wire where the firmware supports it
    serpentine=True,                    # scanline order on the wire
    exposure=1.0, saturation=1.0,       # colour adjustments before dithering
    shadows=0.0, highlights=0.0,        # lift/clip black and white points
    tone=0.0, gamut=0.0,                # see "Tone and gamut" below
    state=state,                        # PartialState, see "Partial updates"
    progress_callback=lambda done, total: print(done, total),
)
```

## Image Fitting

Images are automatically fitted to the display dimensions. Control how aspect ratio mismatches are handled with the `fit` parameter:

```python
from opendisplay import FitMode

async with opendisplay.connect("AA:BB:CC:DD:EE:FF") as dev:
    image = Image.open("photo.jpg")

    # Default: scale to fit, pad with white (no distortion, no cropping)
    await dev.display.show(image, fit=FitMode.CONTAIN)

    # Scale to cover display, crop overflow (no distortion, fills display)
    await dev.display.show(image, fit=FitMode.COVER)

    # Distort to fill exact dimensions
    await dev.display.show(image, fit=FitMode.STRETCH)

    # No scaling, center-crop at native resolution (pad if smaller)
    await dev.display.show(image, fit=FitMode.CROP)
```

| Mode                | Aspect Ratio | Fills Display          | Content Loss            |
|---------------------|--------------|------------------------|-------------------------|
| `CONTAIN` (default) | Preserved    | No (white padding)     | None                    |
| `COVER`             | Preserved    | Yes                    | Edges cropped           |
| `STRETCH`           | Distorted    | Yes                    | None (but distorted)    |
| `CROP`              | Preserved    | Depends on source size | Edges cropped if larger |

## Image Rotation

Rotate source images before fitting/encoding using the `rotate` parameter:

```python
from opendisplay import Rotation

await dev.display.show(image, rotate=Rotation.ROTATE_90)
```

Rotation is applied before `fit`, so crop/pad behavior matches the rotated orientation.
Rotation angles use clockwise semantics (`ROTATE_90` = 90 degrees clockwise).

## Dithering Algorithms

E-paper displays have limited color palettes, requiring dithering to convert full-color images. py-opendisplay supports 10 dithering algorithms (`DitherMode` from `epaper-dithering`) with different quality/speed tradeoffs:

### Available Algorithms

- **`none`** - Direct palette mapping without dithering (fastest, lowest quality)
- **`ordered`** - Bayer/ordered dithering using pattern matrix (fast, visible patterns)
- **`burkes`** - Burkes error diffusion (default, good balance)
- **`floyd-steinberg`** - Floyd-Steinberg error diffusion (most popular, widely used)
- **`sierra-lite`** - Sierra Lite (fast, simple 3-neighbor algorithm)
- **`sierra`** - Sierra-2-4A (balanced quality and performance)
- **`atkinson`** - Atkinson (designed for early Macs, artistic look)
- **`stucki`** - Stucki (high quality, wide error distribution)
- **`jarvis-judice-ninke`** - Jarvis-Judice-Ninke (highest quality, smooth gradients)
- **`dizzy`** - Dizzy diffusion (stylized, fast)

### Usage Example

```python
from opendisplay import RefreshMode
from epaper_dithering import DitherMode

await dev.display.show(
    image,
    dither_mode=DitherMode.FLOYD_STEINBERG,
    refresh_mode=RefreshMode.FULL,
)
```

### Comparing Dithering Modes

To preview how different dithering algorithms will look on your e-paper display, use the **[img2lcd.com](https://img2lcd.com/)** online tool.
Upload your image and compare the visual results before choosing an algorithm.

**Quality vs Speed Tradeoff:**

| Category                 | Algorithms                            |
|--------------------------|---------------------------------------|
| Fastest / Lowest Cost    | `none`, `ordered`, `sierra-lite`, `dizzy` |
| Best Cost-to-Quality     | `floyd-steinberg`, `burkes`, `sierra` |
| Heavy / Rarely Worth It  | `stucki`, `jarvis-judice-ninke`       |
| Stylized / High Contrast | `atkinson`                            |

## Color Palettes

py-opendisplay automatically selects the best color palette for your display based on its hardware specifications.

### Measured and Idealised Palettes

**Measured palettes** (default) use colours measured on real panels:
- Spectra 6 7.3" (ep73_spectra_800x480)
- Spectra 6 7.09" (GDEB0709E01)
- Spectra 6 13.3" split panel (T133A01)
- 3.97" BWRY (ep397yr_800x480)

**Idealised palettes** use the pure colours of the display's colour scheme (black, white, red, ...).
Every other display uses these.

To add a measured palette for your panel, see [palettes.md](palettes.md).

In both, the pure inks are named, so a colour that asks for an ink (such as `#000000` text) comes
out as that ink, solid.

Which 2-bit code each ink is sent as follows the OpenDisplay standard (protocol 2.9 § 11.6). BWRY
uses the display's 0xB1 `code_map` when the config has one, otherwise the palette order itself
(black 0, white 1, yellow 2, red 3) on every panel. Earlier versions swapped yellow and red on panel
0x001D (GDEY029F51, 2.9" BWRY), taken from bb_epaper's tables; on the glass that swap is wrong.
GRAY4 uses the `code_map` only when the 0xB1 sets `panel_flags` bit 2 (GRAY4_MAP); otherwise
`(3, 2, 1, 0)` for panels 0x0028 and 0x0048 and `(3, 1, 2, 0)` for every other panel, as before.

### Disabling Measured Palettes

To use the idealised palette even where a measured one exists (useful for testing or comparison):

```python
from opendisplay import OpenDisplayDevice

async with OpenDisplayDevice("AA:BB:CC:DD:EE:FF", use_measured_palettes=False) as device:
    await device.upload_image(image)
```

`opendisplay.connect()` does not have this setting, and the `use_measured_palettes` argument of
`dev.display.show()` counts only with `mode` (see [drive-modes.md](drive-modes.md)).

### Looking Up a Palette

`get_palette_for_display()` returns the built-in palette for a panel ID and colour scheme,
without a device or connection: the measured one if there is one, otherwise the idealised one. The
result is an `epaper_dithering.Palette`:

```python
from opendisplay import get_palette_for_display

display = config.displays[0]
palette = get_palette_for_display(
    display.panel_ic_type,
    display.color_scheme,
    size_mm=(display.active_width_mm, display.active_height_mm),
)
```

`size_mm` tells apart panels that share a panel ID; without it the larger one is assumed.
An unknown panel ID, `None` or `use_measured=False` gives the idealised palette. An unknown colour
scheme raises `ValueError`.

Uploads without a drive mode dither to this palette, following the device's
`use_measured_palettes`. A drive mode can use another colour scheme and the palette of its
calibration packet (0xB0); a multi-pass mode always uses that palette. To preview a drive mode
offline, use `prepare_drive_mode()`; see
[drive-modes.md](drive-modes.md#encoding-apart-from-sending).

### Tone and Gamut

Two opt-in strengths from `0.0` (off, the default) to `1.0`:

- `tone` lifts the black point to bring out shadow detail, at the cost of the panel's deepest black.
- `gamut` pulls colours the panel can't show towards ones it can before dithering.

```python
await dev.display.show(image, tone=1.0, gamut=1.0)   # full black-point lift and gamut compression
```

## Refresh Modes

Control how the display updates when uploading images:

```python
from opendisplay import RefreshMode

await dev.display.show(image, refresh_mode=RefreshMode.FULL)  # Options: FULL, FAST
```

| Mode               | Description                                                                                              |
|--------------------|----------------------------------------------------------------------------------------------------------|
| `RefreshMode.FULL` | Full display refresh (default). Cleanest image quality; eliminates ghosting; slower (~5–15 seconds).    |
| `RefreshMode.FAST` | Fast refresh. Quicker updates; may show slight ghosting. Only supported on some B/W displays.            |

Note: Fast refresh support varies by display hardware. Color and grayscale displays only support full refresh.

After an upload the library waits up to 130 s for the display to report the refresh
(`TIMEOUT_REFRESH`), the OpenDisplay standard's minimum: a display answers within 120 s, and
older ESP32 firmware's refresh loop can take about 126 s. A display that refuses an upload because
its panel is busy (`[FF][70][09][00]`) is asked once more after 5 s; a second refusal raises
`PanelBusyError`. A config whose colour scheme the library cannot encode (9 and 10 are never a
display scheme) makes the upload raise `ImageEncodingError` naming the scheme, before anything
is sent.

## Partial Updates

B/W (MONO) panels with `partial_update_support` in their device config can update
just the changed region of the screen using the differential 0x76 protocol —
no full-refresh flash. Partial updates are **opt-in**: create a `PartialState`
and pass it to every upload. The first upload is always full; subsequent uploads
diff against the previous frame and go partial when possible.

```python
from opendisplay import PartialState

state = PartialState()

async with opendisplay.connect("OD1234AB") as dev:
    await dev.display.show(dashboard_frame(1), state=state)  # full upload
    await dev.display.show(dashboard_frame(2), state=state)  # partial (flicker-free)
    await dev.display.show(dashboard_frame(3), state=state)  # partial
```

The library handles all preconditions and falls back to a full upload
automatically (unsupported panel, etag mismatch after another client wrote the
screen, firmware NACK, no previous frame). `state` is mutated in place; persist
it across processes with `state.to_bytes()` / `PartialState.from_bytes()`.

Practical notes:

- Blacks rendered by the partial waveform are slightly lighter than a full
  refresh. Do a periodic full refresh (e.g. every 10-50 updates, or on a
  schedule) by passing `state=None` once — this also removes any ghosting.
- Requires reference firmware ≥ 1.8 and `partial_update_support: 1` in the
  device config; the panel itself must support differential refresh.
- Some panels (e.g. EP426 / Seeed EN05) require the partial stream to cover the
  **full panel**: firmware white-fills the controller RAM at partial start, so
  content outside the region would be erased
  ([Firmware#80](https://github.com/OpenDisplay/Firmware/issues/80)). Device
  configs signal this with `partial_update_support: 2`
  (`PartialUpdateSupport.FULL_FRAME`), and the library expands the region to the
  whole screen automatically — still flicker-free. Older device configs may
  still report `1` on affected panels; update the config to `2` to get correct
  behavior.

On firmware 3.0, partial and rectangle updates are drive modes declared by the config —
see [drive-modes.md](drive-modes.md).

## Preparing and previewing images offline

`prepare_image()` runs the whole pipeline without a device or connection, using only a config
(or minimal capabilities); `preview_image()` turns its result into an RGB image of what the panel
will show:

```python
from opendisplay import prepare_image, preview_image

frame_bytes, mask, processed = prepare_image(image, config=config)   # bytes ready to send
preview = preview_image(processed, config=config)                    # what the glass will show
preview.save("preview.png")
```

For a drive mode, `prepare_drive_mode()` is the same step; see
[drive-modes.md](drive-modes.md#encoding-apart-from-sending).
