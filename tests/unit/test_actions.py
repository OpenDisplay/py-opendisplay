"""Action-table wire bytes and lossless device edits."""

from dataclasses import replace

import pytest

from opendisplay import (
    ActionEffect,
    ActionEntry,
    ActionEntryFlags,
    ActionInfo,
    ActionRunnerNotSupportedError,
    ActionStep,
    ActionTrigger,
    BLETimeoutError,
    ConfigParseError,
    InvalidResponseError,
    OpenDisplayDevice,
    OpenDisplayTimeoutError,
    SlideshowConfig,
    apply_slideshow,
    redraw,
)
from opendisplay.protocol.actions import (
    action_table_from_config,
    edit_action_table_config,
    parse_action_info,
    parse_action_table,
    serialize_action_table,
)
from opendisplay.protocol.config_serializer import calculate_config_crc

# Firmware_Unified tests/host/action_test.c: test_each_trigger and test_timer_next.
BOOT = bytes.fromhex("0e 01 00 00 01 02 01 11 04 0a 02 00 00 00")
BUTTON = bytes.fromhex("0a 02 00 00 01 01 01 21 08 00")
NFC = bytes.fromhex("0a 04 00 00 01 01 04 02 00 00")
HOST = bytes.fromhex("0a 05 34 12 01 01 03 07 00 00")
LONG = bytes.fromhex("0a 03 c8 00 01 01 03 09 00 00")
TIMER = bytes.fromhex("0a 08 01 00 01 01 05 00 00 00")
INFO = b"\x00\x4c"
READ = b"\x00\x40"


def test_firmware_entry_and_table_vectors() -> None:
    table = (
        ActionEntry(
            ActionTrigger.BOOT, steps=(ActionStep(ActionEffect.LED, 0x11, 4, 10), ActionStep(ActionEffect.LED_STOP))
        ),
        ActionEntry(ActionTrigger.BUTTON_PRESS, steps=(ActionStep(ActionEffect.LED, 0x21, 8),)),
        ActionEntry(ActionTrigger.NFC_FIELD, steps=(ActionStep(ActionEffect.BUZZER, 2),)),
        ActionEntry(ActionTrigger.HOST, 0x1234, steps=(ActionStep(ActionEffect.DISPLAY_SLOT, 7),)),
        ActionEntry(ActionTrigger.BUTTON_LONG, 200, steps=(ActionStep(ActionEffect.DISPLAY_SLOT, 9),)),
    )
    boot = table[0]
    assert serialize_action_table([boot]) == BOOT
    assert parse_action_table(BOOT) == (boot,)
    body = BOOT + BUTTON + NFC + HOST + LONG
    assert serialize_action_table(table) == body
    assert parse_action_table(body) == table
    assert serialize_action_table(apply_slideshow((), SlideshowConfig(timer_minutes=1))) == TIMER


def test_unknown_values_and_zero_steps_round_trip() -> None:
    body = bytes.fromhex("0a a5 34 12 e7 01 40 03 04 05 06 05 00 00 80 00")
    unknown, no_steps = parse_action_table(body)
    assert type(unknown.trigger) is int
    assert unknown.trigger == 0xA5
    assert type(unknown.steps[0].effect) is int
    assert unknown.steps[0] == ActionStep(0x40, 3, 4, 5)
    assert unknown.flags == ActionEntryFlags(0xE7)
    assert no_steps == ActionEntry(ActionTrigger.HOST, flags=0x80)
    assert serialize_action_table((unknown, no_steps)) == body
    assert parse_action_table(b"") == ()


@pytest.mark.parametrize(
    ("body", "error"),
    [
        (b"\x00\x05\x00\x00\x01\x00" + HOST, "invalid entry length 0"),
        (b"\x05\x05\x00\x00\x01\x00" + HOST, "invalid entry length 5"),
        (b"\xc8" + HOST[1:], "invalid entry length 200"),
        (HOST[:5] + b"\x02" + HOST[6:] + NFC, "disagrees with step count 2"),
        (b"\x2a\x05\x00\x00\x01\x09" + bytes(36) + NFC, "too many steps"),
        (HOST + bytes(2), "2 trailing bytes"),
    ],
)
def test_rule_2_refuses_lossy_parses(body: bytes, error: str) -> None:
    # Cases follow test_validator_vs_runner in the firmware.
    with pytest.raises(ConfigParseError, match=error):
        parse_action_table(body)


def test_rule_2_uses_the_length_to_locate_later_faults() -> None:
    mismatch = bytes.fromhex("06 01 00 00 01 01")  # test_cmd_handlers
    with pytest.raises(ConfigParseError, match="offset 0.*invalid entry length 5 at offset 16"):
        parse_action_table(mismatch + HOST + b"\x05" + HOST[1:] + mismatch)


@pytest.mark.parametrize("entry", [ActionEntry(256), ActionEntry(0, steps=(ActionStep(0),) * 9)])
def test_writers_reject_out_of_range_fields_or_step_count(entry: ActionEntry) -> None:
    with pytest.raises(ValueError):
        serialize_action_table([entry])


def test_replace_and_remove_only_canonical_slideshow_entries() -> None:
    boot, led_any, nfc, host = parse_action_table(BOOT + BUTTON + NFC + HOST)
    temp = ActionEntry(ActionTrigger.TEMP_ENTER, 0x0AFF, steps=(ActionStep(ActionEffect.DISPLAY_SLOT, 7),))
    unknown = ActionEntry(0xAA, flags=0x81, steps=(ActionStep(0xBB, 5, 6, 7),))
    zero_steps = ActionEntry(ActionTrigger.BUTTON_PRESS)
    disabled = replace(led_any, flags=0)
    custom = ActionEntry(
        ActionTrigger.WAKE, steps=(ActionStep(ActionEffect.DISPLAY_NEXT), ActionStep(ActionEffect.BUZZER, 2))
    )
    old_timer = parse_action_table(TIMER)[0]
    kept = boot, nfc, host, temp, unknown, zero_steps, disabled, custom
    existing = (boot, old_timer, *kept[1:])
    settings = SlideshowConfig(next_button=0, prev_button=1, timer_minutes=60, shuffle=True)
    updated = apply_slideshow(existing, settings)
    assert updated[: len(kept)] == kept
    assert serialize_action_table(updated[len(kept) :]) == bytes.fromhex(
        "0a020100010106000000 0a020200010107000000 0a083c00010106000000"
    )
    assert apply_slideshow(updated, settings) == updated
    assert apply_slideshow(updated, None) == kept
    assert serialize_action_table(apply_slideshow((), SlideshowConfig(on_wake=True, shuffle=True))) == bytes.fromhex(
        "0a090000010106000000"
    )


@pytest.mark.parametrize(
    ("entry", "settings", "error"),
    [
        (parse_action_table(BUTTON)[0], SlideshowConfig(next_button=1), "button 1.*BUTTON_PRESS"),
        (
            ActionEntry(ActionTrigger.BUTTON_PRESS, 0b110, steps=(ActionStep(ActionEffect.BUZZER, 2),)),
            SlideshowConfig(prev_button=1),
            "button 1.*BUTTON_PRESS",
        ),
        (ActionEntry(ActionTrigger.TIMER, steps=(ActionStep(222),)), SlideshowConfig(timer_minutes=60), "TIMER"),
        (ActionEntry(ActionTrigger.WAKE, steps=(ActionStep(ActionEffect.LED),)), SlideshowConfig(on_wake=True), "WAKE"),
    ],
)
def test_merge_refuses_matching_preserved_actions(entry: ActionEntry, settings: SlideshowConfig, error: str) -> None:
    with pytest.raises(ValueError, match=error):
        apply_slideshow((entry,), settings)


def test_disjoint_button_mask_and_nonmatching_wake_are_preserved() -> None:
    entries = (
        ActionEntry(ActionTrigger.BUTTON_PRESS, 0b110, steps=(ActionStep(ActionEffect.BUZZER, 2),)),
        ActionEntry(ActionTrigger.WAKE, 2, steps=(ActionStep(ActionEffect.LED),)),
    )
    updated = apply_slideshow(entries, SlideshowConfig(next_button=0, on_wake=True))
    assert len(updated) == 4
    assert updated[:2] == entries


@pytest.mark.parametrize(
    "entry",
    [
        ActionEntry(ActionTrigger.BUTTON_PRESS, 1, steps=(ActionStep(ActionEffect.DISPLAY_NEXT, delay_cs=1),)),
        ActionEntry(ActionTrigger.BUTTON_PRESS, 1, flags=0x81, steps=(ActionStep(ActionEffect.DISPLAY_NEXT),)),
        ActionEntry(ActionTrigger.BUTTON_PRESS, 3, steps=(ActionStep(ActionEffect.DISPLAY_NEXT),)),
        ActionEntry(ActionTrigger.TIMER, 5, steps=(ActionStep(ActionEffect.DISPLAY_PREV),)),
        ActionEntry(ActionTrigger.WAKE, steps=(ActionStep(ActionEffect.DISPLAY_PREV),)),
    ],
    ids=["delay", "flags", "multiple-buttons", "timer-prev", "wake-prev"],
)
def test_off_preserves_entries_outside_the_slideshow_shape(entry: ActionEntry) -> None:
    assert apply_slideshow((entry,), None) == (entry,)


@pytest.mark.parametrize(
    "options",
    [
        {},
        {"timer_minutes": 0},
        {"timer_minutes": 65536},
        {"timer_minutes": 1, "on_wake": True},
        {"next_button": 0, "prev_button": 0},
        {"next_button": -1},
        {"prev_button": 8},
    ],
)
def test_invalid_slideshow_settings(options: dict) -> None:
    with pytest.raises(ValueError):
        SlideshowConfig(**options)


@pytest.mark.parametrize(("tail", "tables"), [(b"", None), (b"\x02", 2), (b"\x02\x1c\x02", 2)])
def test_action_info_reads_by_length(tail: bytes, tables: int | None) -> None:
    info = parse_action_info(INFO + bytes.fromhex("02 01 01 01 05 ff ec") + tail)
    assert info == ActionInfo(2, 1, 1, 1, ActionTrigger.HOST, 255, -20, tables)


def test_firmware_action_info_vector() -> None:
    # Firmware_Unified test_cmd_handlers with an image store, just after reload.
    assert parse_action_info(bytes.fromhex("00 4c 02 02 00 01 00 00 00 01")) == ActionInfo(
        2, 2, 0, 1, ActionTrigger.NONE, 0, 0, 1
    )


@pytest.mark.parametrize("frame", [INFO, INFO + bytes(6), READ + bytes(8)])
def test_invalid_action_info(frame: bytes) -> None:
    with pytest.raises(InvalidResponseError):
        parse_action_info(frame)


def _config(packets: bytes, *, populated_length: bool = True) -> bytes:
    length = (len(packets) + 5).to_bytes(2, "little") if populated_length else b"\x00\x00"
    data = length + b"\x01" + packets
    return data + calculate_config_crc(data).to_bytes(2, "little")


def _table(body: bytes, number: int = 0) -> bytes:
    return bytes([number, 0xB2]) + len(body).to_bytes(2, "little") + body


def _read_reply(data: bytes) -> bytes:
    return READ + b"\x00\x00" + len(data).to_bytes(2, "little") + data


def test_short_config_is_refused() -> None:
    with pytest.raises(ConfigParseError, match="Config is too short"):
        edit_action_table_config(bytes(4), lambda _: None)


def test_action_edit_checks_config_size() -> None:
    # Version and CRC (5 bytes) plus a single extended packet (4 byte header).
    size = 4096 - 5 - 4
    raw = _config(b"\x00\xa1" + size.to_bytes(2, "little") + bytes(size))
    with pytest.raises(ValueError, match="exceeds maximum 4096 bytes"):
        edit_action_table_config(raw, lambda _: parse_action_table(TIMER))


async def test_no_write_to_config_with_a_short_wifi_packet(fake_transport) -> None:
    legacy_wifi = b"\x00\x26" + bytes(65)
    fake = fake_transport([INFO + bytes(8), _read_reply(_config(legacy_wifi))])
    async with OpenDisplayDevice(transport=fake, auto_interrogate=False) as dev:
        with pytest.raises(ConfigParseError, match="short WiFi packet"):
            await dev.set_slideshow(SlideshowConfig(timer_minutes=1))
    assert fake.written == [INFO, READ]


def test_read_and_edit_use_first_nonempty_table() -> None:
    wifi = b"\x00\x26" + bytes(160)
    candidate = b"\x01\xb4\x01\x00\xff"
    empty = _table(b"", 9)
    raw = _config(empty + wifi + _table(HOST + TIMER, 5) + candidate + _table(BUTTON))
    assert action_table_from_config(_config(empty)) is None
    assert action_table_from_config(raw) == parse_action_table(HOST + TIMER)
    updated = edit_action_table_config(raw, lambda entries: apply_slideshow(entries or (), None))
    assert updated == _config(wifi + _table(HOST, 5) + candidate)


@pytest.mark.parametrize("candidate_type", [0xB4, 0xB5])
@pytest.mark.parametrize("existing", ["absent", "before", "after"])
def test_action_table_stays_ahead_of_panel_candidates(candidate_type: int, existing: str) -> None:
    default = b"\x02\xb1\x01\x00\x18"
    candidate = bytes([3, candidate_type, 1, 0, 0x20])
    # A legacy packet behind the candidates must keep its bytes and its place.
    legacy = b"\x0e\x01" + bytes(range(22))
    alternate = bytes([4, 0xB4 if candidate_type == 0xB5 else 0xB5, 1, 0, 0x01])
    other = default + candidate + legacy + alternate
    if existing == "before":
        other = _table(BOOT, 5) + other
    elif existing == "after":
        other += _table(BOOT, 5) + _table(HOST, 9)

    updated = edit_action_table_config(_config(other), lambda _: parse_action_table(TIMER))
    table = _table(TIMER, 0 if existing == "absent" else 5)
    prefix = table + default if existing == "before" else default + table
    assert updated == _config(prefix + candidate + legacy + alternate)


async def test_write_replaces_first_packet_in_place_and_removes_the_duplicate(fake_transport) -> None:
    # Repeated legacy packet numbers, reserved data and unmodeled extended bytes must survive.
    legacy = b"\x0e\x01" + bytes(range(22))
    other = b"\x04\xa1\xc8\x00" + bytes(range(200))
    raw = _config(legacy + legacy + _table(BOOT, 5) + other + _table(HOST, 9), populated_length=False)
    expected = _config(legacy + legacy + _table(TIMER, 5) + other)
    info = INFO + bytes.fromhex("01 00 01 00 00 00 ec 01")
    fake = fake_transport([INFO + bytes(8), _read_reply(raw), b"\x00\x41", b"\x00\x42", info])
    async with OpenDisplayDevice(transport=fake, auto_interrogate=False) as dev:
        result = await dev.write_action_table(parse_action_table(TIMER))
    assert result.inactive == 1
    assert fake.written == [
        INFO,
        READ,
        b"\x00\x41" + len(expected).to_bytes(2, "little") + expected[:200],
        b"\x00\x42" + expected[200:],
        INFO,
    ]


async def test_first_table_is_read_and_last_slideshow_entry_is_removed(fake_transport) -> None:
    other = b"\x01\xb3\x01\x00\xff"
    raw = _config(other + _table(TIMER) + _table(BOOT))
    fake = fake_transport([_read_reply(raw), INFO + bytes(8), _read_reply(raw), b"\x00\x41", INFO + bytes(8)])
    async with OpenDisplayDevice(transport=fake, auto_interrogate=False) as dev:
        assert await dev.read_action_table() == parse_action_table(TIMER)
        await dev.set_slideshow(None)
    assert fake.written == [READ, INFO, READ, b"\x00\x41" + _config(other), INFO]


async def test_set_on_device_without_a_table_and_off_is_noop(fake_transport) -> None:
    legacy = b"\x00\x04" + b"\x03" * 30
    empty = _read_reply(_config(legacy))
    fake = fake_transport([INFO + bytes(8), empty, INFO + bytes(8), empty, b"\x00\x41", INFO + bytes(8)])
    async with OpenDisplayDevice(transport=fake, auto_interrogate=False) as dev:
        await dev.set_slideshow(None)
        await dev.set_slideshow(SlideshowConfig(timer_minutes=1))
    assert fake.written == [INFO, READ, INFO, READ, b"\x00\x41" + _config(legacy + _table(TIMER)), INFO]


@pytest.mark.parametrize("packets", [_table(TIMER + b"\x00"), _table(TIMER) + b"\x00\x30"])
async def test_malformed_input_is_not_written(fake_transport, packets: bytes) -> None:
    fake = fake_transport([INFO + bytes(8), _read_reply(_config(packets))])
    async with OpenDisplayDevice(transport=fake, auto_interrogate=False) as dev:
        with pytest.raises(ConfigParseError):
            await dev.set_slideshow(None)
    assert fake.written == [INFO, READ]


async def test_conflicting_button_aborts_the_device_edit(fake_transport) -> None:
    fake = fake_transport([INFO + bytes(8), _read_reply(_config(_table(BUTTON)))])
    async with OpenDisplayDevice(transport=fake, auto_interrogate=False) as dev:
        with pytest.raises(ValueError, match="button 0.*BUTTON_PRESS.*Change the other action"):
            await dev.set_slideshow(SlideshowConfig(next_button=0))
    assert fake.written == [INFO, READ]


async def test_no_runner_refuses_before_config_read_or_write(fake_transport) -> None:
    fake = fake_transport([b"\xff\x4c", b"\xff\x4d"])
    async with OpenDisplayDevice(transport=fake, auto_interrogate=False) as dev:
        with pytest.raises(ActionRunnerNotSupportedError, match="ACTION_INFO"):
            await dev.write_action_table(parse_action_table(TIMER))
        with pytest.raises(ActionRunnerNotSupportedError, match="ACTION_FIRE"):
            await dev.fire_action(5)
    assert fake.written == [INFO, b"\x00\x4d\x05"]


async def test_action_info_skips_older_protocol(fake_transport) -> None:
    version = bytes.fromhex("0046030300")
    fake = fake_transport([version])
    async with OpenDisplayDevice(transport=fake, auto_interrogate=False) as dev:
        assert (await dev.read_ident()).proto_minor == 3
        with pytest.raises(ActionRunnerNotSupportedError, match=r"protocol 2\.3 .*requires 2\.4"):
            await dev.read_action_info()
    assert fake.written == [b"\x00\x46"]


async def test_action_info_silence_is_unsupported_without_waiting_for_redraw(fake_transport, monkeypatch) -> None:
    monkeypatch.setattr(redraw, "_deadlines", {})
    redraw.mark_redrawing("old-display")
    fake = fake_transport([])

    async def silent_read(timeout: float) -> bytes:
        assert timeout == OpenDisplayDevice.TIMEOUT_ACK
        assert redraw.remaining("old-display") == 0
        raise OpenDisplayTimeoutError("No response")

    monkeypatch.setattr(fake, "read_response", silent_read)
    async with OpenDisplayDevice(transport=fake, auto_interrogate=False) as dev:
        with pytest.raises(ActionRunnerNotSupportedError, match="no ACTION_INFO reply"):
            await dev.read_action_info()
    assert redraw.remaining("old-display") > 0
    assert fake.written == [INFO]


async def test_action_info_silence_after_commit_is_a_timeout(fake_transport, monkeypatch) -> None:
    monkeypatch.setattr(redraw, "_deadlines", {})
    address = "AA:BB:CC:DD:EE:FF"
    raw = _config(_table(HOST))
    write = b"\x00\x41" + _config(_table(TIMER))
    fake = fake_transport([INFO + bytes(8), _read_reply(raw), b"\x00\x41", BLETimeoutError("No response")])
    monkeypatch.setattr(fake, "mac_address", address, raising=False)
    read_response = fake.read_response

    async def read(timeout: float) -> bytes:
        if fake.written == [INFO, READ, write, INFO]:
            assert redraw.remaining(address) > 0
        return await read_response(timeout)

    monkeypatch.setattr(fake, "read_response", read)
    async with OpenDisplayDevice(transport=fake, auto_interrogate=False) as dev:
        with pytest.raises(
            BLETimeoutError, match=r"action table was stored\. Timed out waiting for ACTION_INFO counts"
        ):
            await dev.write_action_table(parse_action_table(TIMER))
    assert fake.written == [INFO, READ, write, INFO]


async def test_action_fire_validates_echo_and_reserves_colliding_ids(fake_transport) -> None:
    # Firmware_Unified tests/host/action_test.c: test_cmd_handlers.
    fake = fake_transport([b"\x00\x4d\x05", b"\x00\x4d\x01", b"\x00\x4d\x00"])
    async with OpenDisplayDevice(transport=fake, auto_interrogate=False) as dev:
        await dev.fire_action(5)
        with pytest.raises(InvalidResponseError, match="ACTION_FIRE"):
            await dev.fire_action(5)
        await dev.fire_action()
        for host_id in (-1, 0xFE, 0xFF, 256):
            with pytest.raises(ValueError):
                await dev.fire_action(host_id)
    assert fake.written == [b"\x00\x4d\x05", b"\x00\x4d\x05", b"\x00\x4d\x00"]
