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

## Configuration

```bash
opendisplay export-config --device AA:BB:CC:DD:EE:FF config.json
opendisplay write-config --device AA:BB:CC:DD:EE:FF config.json
```

`export-config` keeps config packets this library does not recognise in an `unparsed_tail` field, so writing the file back restores them. If a file has lost that field (for example after editing it in another tool) and the device has such packets, `write-config` refuses to write. Pass `--keep-unknown-packets` to carry the device's packets over unchanged, or `--discard-unknown-packets` to delete them.

Newer firmware (READ_IDENT level 11, shown by `opendisplay info`) does not give out the WiFi password and the FindMy keys, so a file saved from such a display does not hold them. Writing the file keeps what the display still stores. After a reset you have to enter the rest again: `migrate --from-backup` asks for the WiFi password, for `write-config` put it into the file.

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
