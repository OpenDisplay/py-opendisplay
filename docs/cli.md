# CLI reference

Run without installing (requires [uv](https://docs.astral.sh/uv/)):

```bash
uvx --from "py-opendisplay[cli]" opendisplay --help
```

Or after `pip install py-opendisplay[cli]`. Every command that talks to a display reads the key
store, so a **claimed** firmware 3.0 display works with all of them once its key is there (from
`claim`, or `key import`). Pass `-v` / `--verbose` for debug logging. Commands that may have just
switched the display on wait for it to finish redrawing; `--no-wait` gives the fast failure instead.

## Discovery and info

```bash
opendisplay scan                          # nearby BLE devices
opendisplay scan --lan                    # WiFi devices via mDNS ([wifi] extra)
opendisplay info --device AA:BB:CC:DD:EE:FF   # size, color, firmware, board, drive modes, security
```

## Connecting over WiFi

Pass `--host` instead of `--device` to connect over WiFi. A claimed firmware 3.0 display answers
over WiFi only with `--tls` and its UID, which `opendisplay info` shows over Bluetooth:

```bash
opendisplay info --host 192.0.2.7                                           # open display
opendisplay upload --host 192.0.2.7 --tls --uid 000102aabbccddff photo.jpg  # claimed display
```

The key comes from the key store, or from `--key`. `--mac` with the display's Bluetooth address replaces
`--uid` if the store keeps the key under that address. For an encrypted 2.x display pass `--tls --key HEX`
without `--uid`. Claiming and key changes need Bluetooth.

## Everyday commands

```bash
# Upload an image
opendisplay upload --device AA:BB:CC:DD:EE:FF photo.jpg
opendisplay upload --device AA:BB:CC:DD:EE:FF photo.jpg --fit cover --refresh-mode fast

# Upload in a drive mode the config declares (firmware 3.0; `info` lists them)
opendisplay upload --device OD4064C9 photo.jpg --mode colour16

# Reboot the device
opendisplay reboot --device AA:BB:CC:DD:EE:FF

# Deep sleep until 07:00, then wake every 30 minutes; --save stores the cycle in its config
opendisplay sleep --device AA:BB:CC:DD:EE:FF --first 07:00 --every 1800
```

## On-device slideshow

```bash
opendisplay slideshow show --device OD4064C9
opendisplay slideshow set --device OD4064C9 --next-button 0 --prev-button 1 --timer 30
opendisplay slideshow set --device OD4064C9 --wake --shuffle
opendisplay slideshow off --device OD4064C9
```

Use `--timer MINUTES` for awake playback. It cannot wake a device from deep sleep.
Use `--wake` on a battery ESP32 to advance on unattended timer wakes at the
device's stored deep-sleep interval. Writing the table leaves the stored interval
intact and clears any temporary deep-sleep cycle on ESP32.
Buttons use IDs 0–7. Each `set` replaces the previous slideshow settings. If an
existing action would match the same event, the command reports the conflict
before writing. `off` removes the slideshow entries and keeps other actions.

On ESP32, a non-empty action table disables the built-in LED and buzzer feedback
on button presses. `show` and `set` describe playback timing and warn about missing
buttons and entries with unsupported values. See [the action-table API](device-api.md#action-tables-and-slideshows)
for the exact entries managed by the slideshow commands.

## Configuration

```bash
opendisplay export-config --device AA:BB:CC:DD:EE:FF config.json
opendisplay write-config --device AA:BB:CC:DD:EE:FF config.json
```

`export-config` keeps config packets this library does not recognise in an `unparsed_tail` field, so writing the file back restores them. If a file has lost that field (for example after editing it in another tool) and the device has such packets, `write-config` refuses to write. Pass `--keep-unknown-packets` to carry the device's packets over unchanged, or `--discard-unknown-packets` to delete them.

## Moving to firmware 3.0 and setup

```bash
opendisplay backup-config --device OD4064C9 backup.json    # save the config (never overwrites)
opendisplay migrate --device OD4064C9 --dry-run            # show what would change
opendisplay migrate --device OD4064C9                      # write the drive data, read it back

opendisplay setup --device OD4064C9 --claim                # set up a 3.0 display
opendisplay upgrade --device OD5A2F4C --no-key --state-file en05.json   # move a 2.x display to 3.0
```

See [firmware-updates.md](firmware-updates.md) for what `migrate`, `setup` and `upgrade` do step by
step (`--release`, `--panel`, `--yes-untested`, `--no-experimental`, `--from-backup`, ...).

## Firmware 3.x updates

```bash
opendisplay update --device OD4064C9                # the release's image for the board it reports
opendisplay update --device OD4064C9 --file opendisplay-s3-n32r8-extuart-app.bin
```

## Firmware 3.0 device keys

```bash
opendisplay claim --device OD4064C9
opendisplay rotate-key --device OD4064C9
opendisplay unclaim --device OD4064C9
opendisplay key export --device OD4064C9
opendisplay key import --device OD4064C9 0102030405060708090a0b0c0d0e0f10
```

Keys live in a key store, `~/.config/opendisplay/keys.json` by default (`--key-store PATH` to
change it). `key import` also accepts an `opendisplay.org/l/` link that carries a key. See
[security.md](security.md).

Firmware 2.x devices with encryption require `--key HEX` (32 hex characters).

## Debugging

```bash
# Send one command frame and print the reply as hex (nothing checks it)
opendisplay raw --device OD4064C9 --cmd 0043
opendisplay raw --device OD4064C9 --cmd 000f --no-reply
```
