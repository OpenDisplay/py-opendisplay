# Drive modes and PartialState (firmware 3.0)

A firmware 3.0 config can declare several **drive modes** for a panel, for example `colour16`,
which drives a BWRY panel in three passes to show 16 colours. `dev.profile.drive_mode_names` lists
them; `dev.display.show()` uploads in one:

```python
async with opendisplay.connect("AA:BB:CC:DD:EE:FF") as dev:
    print(dev.profile.drive_mode_names)        # the modes the config declares, e.g. colour16
    await dev.display.show(image, mode="colour16")
```

Without `mode`, `show()` is `upload_image()` with the same options. If the device runs a different
mode than the one asked for, `DriveModeSubstitutedError` is raised and nothing is uploaded. This
is what happens below or above a mode's temperature window when its policy is "substitute": the
device runs mode 0. A compressed upload is refused for its size in that case, before the device
can say so, so the library asks again without compression to get the mode and the temperature.

If the device reports that the requested mode is absent from its active drive
set (0x03), `show()` and `show_prepared()` raise `DriveModeUnavailableError`
with the requested mode name. The stored config may have changed since it was
read. The same reply can come from a display with a built-in controller. A
reTerminal Sticky with an SSD2677 can refuse `mode="gray4"`. An ordinary
`show(image)` uses that display's monochrome scheme and dithers to black and white.

A multi-pass mode is dithered to the colours its calibration packet (0xB0) measured, and each
pass sends every colour's panel code for that pass. Two kinds are encoded: BWRY16 (`colour16`,
2-bit codes, 2 bpp pass frames) and Spectra 6 modes such as `colour24` (3-bit codes, each pass an
ordinary BWGBRY frame of the display, split into halves on dual-controller panels). Any other
combination, 4-bit codes, or calibration flags this library does not know raise
`ImageEncodingError` before anything is sent.

A single-pass mode is encoded at its own colour scheme, or the display's when it inherits one. The
reTerminal E1003's display is 1-bit, and its `gray16` and `gl16` modes still get 16-gray frames.
When the mode carries its own palette (packet 0xB0) whose entries are exactly the frame's codes
in order (1-bit black and white, or 16-gray levels 0 to 15), the image is dithered to that
palette. `use_measured_palettes=False` uses the built-in one instead.

A mode that renders 4-gray on a panel without a 4-gray display variant (Firmware_Unified's
`gray4` on the 7.5" GEN2, panel 0x003B) is encoded without the 2.x "not a known 4-gray panel"
warning: the config declaring the mode is the authority. The warning remains for a display whose
own colour scheme is 4-gray.

### Encoding apart from sending

`show(mode=...)` encodes and sends in one call. To encode once, without a connection, and send
later (a queue for a tag that sleeps, a preview before sending), split it in two:

```python
from opendisplay import prepare_drive_mode, preview_image

prepared = prepare_drive_mode(image, config, "colour16")   # no I/O: config is a GlobalConfig
preview = preview_image(prepared.processed, config=config)  # what the glass will show

async with opendisplay.connect("AA:BB:CC:DD:EE:FF") as dev:
    await dev.display.show_prepared(prepared)
```

`prepare_drive_mode` takes the encoding options of `show()` and returns a `DriveModeImage` (the
mode, its frames and the dithered image). `show_prepared` takes the sending options
(`refresh_mode`, `compress`, `state`, `region`, `progress_callback`). It looks the mode up again
in the config read on connect and raises `ValueError` before any I/O when the device no longer
declares the mode, or declares it differently: encode it again from the new config.

`dev.display.drive_mode(name)` returns the mode as the config declares it. Its `ext` is the mode's
tail (protocol structs 2.9), or `None` when it has none. The tail says whether the mode is
experimental (`ext.experimental`) and whether it can draw on a rectangle (`ext.takes_rect`, from
the `AREA` and `FAST` flags), along with the host hints `budget_cost`, `scrub_before`,
`hold_mask`, `held_k_code` and `rect_align`.

## What the display shows: `PartialState`

The device keeps no copy of the frame it shows, only an etag naming it. To update only what
changed, the caller keeps the frame: a `PartialState`, **one per display, kept across
connections**, passed as `state=` to every write, `show()` and `upload_image()` alike.

```python
state = opendisplay.PartialState()  # keep this as long as you keep the display

async with opendisplay.connect("AA:BB:CC:DD:EE:FF") as dev:
    await dev.display.show(image, mode="full", state=state)          # whole frame, recorded
async with opendisplay.connect("AA:BB:CC:DD:EE:FF") as dev:
    await dev.display.show(changed, mode="partial_bw", state=state)  # only the changed pixels
```

- A mode that draws on a rectangle (`ext.takes_rect`: the tail declares AREA or FAST) sends
  only the smallest rectangle around what changed, widened to the mode's `rect_align`. The
  reTerminal E1003's built-in controller modes (`gc16`, `du`, ...) are such modes.
- `region=(x, y, w, h)` changes only that area of the panel, in frame pixels (the panel's own
  orientation). The rest of the image is ignored and the panel keeps the frame in `state`
  there, so `state` still matches the glass afterwards. `region=None` never sends a rectangle;
  the default `"auto"` is the rectangle around what changed. A region needs a linear frame
  layout and raises `ValueError` before any I/O otherwise.

  ```python
  await dev.display.show(clock, mode="du", state=state, region=(0, 0, 200, 64))
  ```
- A mode with hold codes (`ext.hold_mask`) sends the pixels that did not change as hold codes,
  so only the changed pixels are driven.
- Both compare against the frame the previous single-pass mode write left in `state`; without
  one, or when nothing changed, they send the whole frame.
- A stale `state` is safe. The write names the etag of the frame it expects on the glass, and
  after a reboot, the boot screen or another host's write the device refuses that claim before
  drawing anything. The library then sends the whole frame. Losing the state costs one full
  update, nothing more.
- A built-in controller that lost its own record of the glass (a power cut) asks for it
  before a FAST rectangle. The library sends it the frame from `state` and then the rectangle,
  so the update still draws without a full refresh. The controller's load-state modes (the
  E1003's `load` and `loadbw`) are only for this, so the device's mode list leaves them out.
- A changed pixel whose colour the hold mode cannot draw raises `PriorConflictError` before
  anything is sent; draw that update in a stock mode such as `full`.
- Firmware 3.1.1 and later check the etag. On older firmware the state is cleared after each
  write, so every write is a whole frame.
- `state.to_bytes()` / `PartialState.from_bytes()` persist it, but a frame is large (up to about
  1 MB) and losing it only costs one full update, so keeping it in memory is usually enough.
