"""Replay the ordered-source wire vectors from opendisplay-protocol bc1a8e9."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest
from test_actions import INFO as _ACTION_INFO
from test_actions import READ as _READ_CONFIG
from test_actions import TIMER, _config, _read_reply, _table
from test_device_slots import _sealed
from test_qualified_stores import _ble, _device, _owner_commands, _owner_session
from test_store_protocol import EXCHANGES

from opendisplay import (
    ActionEffect,
    ActionEntry,
    ActionStep,
    ActionTrigger,
    AuthenticationRequiredError,
    ConfigReadOnlyError,
    InvalidResponseError,
    NotPermittedError,
    OpenDisplayTimeoutError,
    Sec2RequiredError,
    SlideshowConfig,
    SlideshowCursor,
    SlideshowGlass,
    SlideshowMode,
    SlideshowPreference,
    SlideshowStatus,
    StoreCapability,
    StoreDiscoveryRequiredError,
    StoreErrorCode,
    StoreNotSupportedError,
    StoreRef,
    StoreRefusedError,
)
from opendisplay.models.config import FW_FLAG_CONFIG_READ_ONLY
from opendisplay.models.stores import StoreCommand, StoreState
from opendisplay.protocol import stores
from opendisplay.protocol.actions import parse_action_table, serialize_action_table
from opendisplay.protocol.config_parser import parse_config_response
from opendisplay.protocol.config_serializer import serialize_config
from opendisplay.protocol.responses import parse_read_ident

_VECTORS = json.loads((Path(__file__).parent / "data" / "slideshow_vectors.json").read_text())
_H = bytes.fromhex
_INFO_REQUEST = _H(_VECTORS["info_request"])
_IDENT_REQUEST = _H("00 46")
_LIST_REQUEST = _H("00 58 01 00 20")
_PEERS = _VECTORS["capabilities"]["peers"]
_IDENT = _H(_PEERS[2]["ident"])
_DIRECTORY = _H(_PEERS[2]["reply"])
_LEGACY = SlideshowPreference(SlideshowMode.LEGACY)
_ORDERED = SlideshowPreference(SlideshowMode.ORDERED, (9, 0, 7))
_SELECTION = _VECTORS["selection"]


def _config_packets(firmware_flags: int = 0) -> bytes:
    system = _H("00 01") + bytes(22)
    manufacturer = _H("00 02") + bytes(16) + bytes([firmware_flags]) + bytes(5)
    power = _H("00 04") + bytes(30)
    return system + manufacturer + power


_CONFIG_PACKETS = _config_packets()
_STORE_BINDINGS = _H("00 b6 03 00 00 01 07")
_READ_ONLY_CONFIG = _config(_config_packets(FW_FLAG_CONFIG_READ_ONLY))


def _preference(wire: bytes) -> SlideshowPreference:
    return SlideshowPreference(SlideshowMode(wire[3]), tuple(wire[5:]))


def _expected_status(mode, ids, cursor, glass) -> SlideshowStatus:
    def slot_identity(identity):
        store_id, binding, slot, *marks = identity
        return StoreRef(store_id, _H(binding)), slot, *marks

    return SlideshowStatus(
        SlideshowPreference(SlideshowMode(mode), tuple(ids)),
        SlideshowCursor(*slot_identity(cursor)) if cursor is not None else None,
        SlideshowGlass(*slot_identity(glass)) if glass is not None else None,
    )


@pytest.mark.parametrize("vector", _VECTORS["info_replies"], ids=lambda vector: vector["name"])
def test_info_decodes_canonical_status(vector) -> None:
    assert stores.build_store_slideshow_info_command() == _INFO_REQUEST
    assert stores.parse_store_slideshow_info(_H(vector["reply"])) == _expected_status(*vector["status"])


@pytest.mark.parametrize(
    "reply",
    [pytest.param(vector["reply"], id=vector["name"]) for vector in _VECTORS["invalid_info_replies"]]
    + [
        pytest.param("00580f", id="missing-preference-and-flags"),
        pytest.param("00580f010307", id="truncated-source-list"),
        pytest.param("00580f010107", id="missing-flags"),
        pytest.param("00580f0101ff00", id="reserved-source"),
        pytest.param("00580f010900010203040506070800", id="too-many-sources"),
        pytest.param("00580f010000", id="empty-ordered-list"),
        pytest.param("005810000000", id="wrong-command"),
    ],
)
def test_info_rejects_invalid_or_ambiguous_status(reply) -> None:
    with pytest.raises(InvalidResponseError):
        stores.parse_store_slideshow_info(_H(reply))


@pytest.mark.parametrize(
    "exchange",
    [*_SELECTION[0]["exchanges"], *_SELECTION[-1]["exchanges"]],
    ids=["ordered", "ordered-no-op", "reordered", "legacy", "legacy-no-op", "maximum-sources"],
)
def test_config_round_trips_canonical_wire(exchange) -> None:
    mode, ids = exchange["order"]
    preference = SlideshowPreference(SlideshowMode(mode), tuple(ids))
    assert stores.build_store_slideshow_config_command(preference) == _H(exchange["request"])
    assert stores.parse_store_slideshow_config(_H(exchange["reply"]), preference) == preference


@pytest.mark.parametrize(
    ("mode", "ids"),
    [
        pytest.param(0, (7,), id="legacy-with-sources"),
        pytest.param(1, (), id="empty-order"),
        pytest.param(1, (7, 7), id="duplicate-id"),
        pytest.param(1, (255,), id="reserved-id"),
        pytest.param(1, (-1,), id="negative-id"),
        pytest.param(1, (256,), id="id-above-byte-range"),
        pytest.param(2, (), id="unknown-mode"),
        pytest.param(1, tuple(range(9)), id="too-many-sources"),
    ],
)
def test_host_rejects_invalid_config_preferences(mode, ids) -> None:
    with pytest.raises(ValueError):
        stores.build_store_slideshow_config_command(SlideshowPreference(mode, ids))


@pytest.mark.parametrize(
    "selection",
    [case for case in _SELECTION if case["exchanges"][0]["reply"].startswith("ff58")],
    ids=lambda selection: selection["name"],
)
def test_config_preserves_canonical_refusal_code(selection) -> None:
    reply = _H(selection["exchanges"][0]["reply"])
    with pytest.raises(StoreRefusedError) as failure:
        stores.parse_store_slideshow_config(reply, _ORDERED)
    assert failure.value.command is StoreCommand.SLIDESHOW_CONFIG
    assert failure.value.code is StoreErrorCode(reply[2])


@pytest.mark.parametrize(
    "reply",
    [
        pytest.param("0058100103090700", id="reordered"),
        pytest.param("0058100000", id="different-mode"),
        pytest.param("0058100103090007ff", id="extra-byte"),
        pytest.param("00581001030900", id="truncated"),
        pytest.param("0058100103090907", id="duplicate"),
        pytest.param("005810", id="missing-preference"),
        pytest.param("00580f0103090007", id="wrong-command"),
    ],
)
def test_config_requires_exact_echo(reply) -> None:
    with pytest.raises(InvalidResponseError):
        stores.parse_store_slideshow_config(_H(reply), _ORDERED)


@pytest.mark.parametrize("peer", _PEERS, ids=lambda peer: peer["name"])
async def test_info_requires_ident_minor_and_independent_list_capability(fake_transport, peer) -> None:
    with_slideshow = peer["supported"][0]
    legacy = _H(_VECTORS["info_replies"][0]["reply"])
    fake = fake_transport([_H(peer["ident"]), _H(peer["reply"]), *([legacy] if with_slideshow else [])])
    async with _device(fake) as dev:
        directory = await dev.stores.discover()
        assert directory is not None
        assert [
            bool(directory.capabilities & cap)
            for cap in (StoreCapability.SLIDESHOW, StoreCapability.BINDINGS, StoreCapability.ACTION)
        ] == peer["supported"]
        if with_slideshow:
            assert await dev.stores.slideshow_info() == SlideshowStatus(_LEGACY, None, None)
        else:
            with pytest.raises(StoreNotSupportedError):
                await dev.stores.slideshow_info()
    assert fake.written == [_IDENT_REQUEST, _LIST_REQUEST, *([_INFO_REQUEST] if with_slideshow else [])]


@pytest.mark.parametrize("minor", [9, 11, 12, 13])
async def test_bench_only_probes_minor_10_below_store_threshold(fake_transport, minor) -> None:
    fake = fake_transport([bytes([0, 0x46, minor, 1, 0])])
    async with _device(fake) as dev:
        assert await dev.stores.discover(bench_minor_10=True) is None
    assert fake.written == [_IDENT_REQUEST]


async def test_bench_is_local_to_one_discovery(fake_transport) -> None:
    ident = _H("00 46 0a 01 00")
    fake = fake_transport([ident, _DIRECTORY, ident])
    other = fake_transport([ident])
    async with _device(fake) as dev, _device(other) as stock:
        directory = await dev.stores.discover(bench_minor_10=True)
        assert directory is not None and directory.capabilities == StoreCapability.SLIDESHOW
        assert await stock.stores.discover() is None
        with pytest.raises(Sec2RequiredError):
            await dev.stores.configure_slideshow(_ORDERED)
        assert await dev.stores.discover() is None
        with pytest.raises(StoreDiscoveryRequiredError):
            await dev.stores.slideshow_info()
    assert fake.written == [_IDENT_REQUEST, _LIST_REQUEST, _IDENT_REQUEST]
    assert other.written == [_IDENT_REQUEST]


@pytest.mark.parametrize("minor", [10, 14, 15])
async def test_bench_preserves_slideshow_gates(fake_transport, minor) -> None:
    reply = _DIRECTORY if minor == 14 else _H(_PEERS[0]["reply"])
    fake = fake_transport([bytes([0, 0x46, minor, 1, 0]), reply])
    async with _device(fake) as dev:
        directory = await dev.stores.discover(bench_minor_10=True)
        assert directory is not None and not directory.capabilities
        with pytest.raises(StoreNotSupportedError):
            await dev.stores.slideshow_info()
    assert fake.written == [_IDENT_REQUEST, _LIST_REQUEST]


async def test_info_without_discovery_never_sends_a_command(fake_transport) -> None:
    fake = fake_transport()
    async with _device(fake) as dev:
        with pytest.raises(StoreDiscoveryRequiredError):
            await dev.stores.slideshow_info()
    assert not fake.written


async def test_info_keeps_removed_ids_and_glass_separate_from_cursor(fake_transport) -> None:
    retained = _VECTORS["info_replies"][-1]
    # Only store 7 is still configured. INFO returns the saved order unchanged.
    fake = fake_transport([_IDENT, _H("00 58 01 08 00 ff 01 07"), _H(retained["reply"])])
    async with _device(fake) as dev:
        directory = await dev.stores.discover()
        assert directory is not None and directory.ids == (7,)
        status = await dev.stores.slideshow_info()
        assert status == _expected_status(*retained["status"])
        assert status.preference.ids == (9, 7)
        assert status.cursor is None and status.glass is not None
    assert fake.written == [_IDENT_REQUEST, _LIST_REQUEST, _INFO_REQUEST]


async def test_info_reads_fresh_evidence_after_reconnect(fake_transport) -> None:
    spec = _VECTORS["status_binding"]
    fake = fake_transport([frame for event in spec["events"] for frame in (_IDENT, _DIRECTORY, _H(event["reply"]))])
    dev = _device(fake)
    for event in spec["events"]:
        async with dev:
            await dev.stores.discover()
            status = await dev.stores.slideshow_info()
            assert status.preference == SlideshowPreference(SlideshowMode.ORDERED, (7,))
            if len(_H(event["reply"])) == 7:
                assert status.cursor is None and status.glass is None
            else:
                binding = _H(event["store_info_bindings"]["7"])
                ref = StoreRef(7, binding)
                assert status.cursor == SlideshowCursor(ref, 0)
                assert status.glass == SlideshowGlass(ref, 0, 0x12345678, 0)
    assert fake.written == [_IDENT_REQUEST, _LIST_REQUEST, _INFO_REQUEST] * len(spec["events"])


async def test_info_surfaces_dispatcher_auth_gate(fake_transport) -> None:
    fake = fake_transport([_IDENT, _DIRECTORY, _H("00 58 fe")])
    async with _device(fake) as dev:
        await dev.stores.discover()
        with pytest.raises(AuthenticationRequiredError):
            await dev.stores.slideshow_info()
    assert fake.written == [_IDENT_REQUEST, _LIST_REQUEST, _INFO_REQUEST]


@pytest.mark.parametrize(
    ("reply", "error"),
    [
        pytest.param(_H("00 58 0f 00 00 04"), InvalidResponseError, id="unknown-status-flags"),
        pytest.param(OpenDisplayTimeoutError, OpenDisplayTimeoutError, id="timeout"),
        pytest.param(asyncio.CancelledError, asyncio.CancelledError, id="cancelled"),
    ],
)
async def test_unusable_info_reply_retires_the_link(fake_transport, reply, error) -> None:
    fake = fake_transport([_IDENT, _DIRECTORY, reply])
    async with _device(fake) as dev:
        await dev.stores.discover()
        with pytest.raises(error):
            await dev.stores.slideshow_info()
        assert not fake.is_connected
    assert fake.written == [_IDENT_REQUEST, _LIST_REQUEST, _INFO_REQUEST]


async def test_config_sends_only_after_owner_session(fake_transport, monkeypatch) -> None:
    fake = fake_transport([_IDENT, _DIRECTORY])
    async with _device(_ble(monkeypatch, fake)) as dev:
        await dev.stores.discover()
        with pytest.raises(Sec2RequiredError):
            await dev.stores.configure_slideshow(_ORDERED)
    assert fake.written == [_IDENT_REQUEST, _LIST_REQUEST]


async def test_config_without_discovery_never_sends_a_command(fake_transport, monkeypatch) -> None:
    fake = fake_transport()
    async with _device(_ble(monkeypatch, fake)) as dev:
        _owner_session(dev)
        with pytest.raises(StoreDiscoveryRequiredError):
            await dev.stores.configure_slideshow(_ORDERED)
    assert not fake.written


@pytest.mark.parametrize(("ident", "bench"), [(_IDENT, False), (_H("00 46 0a 01 00"), True)])
async def test_config_keeps_owner_order_including_configured_absent_store(
    fake_transport, monkeypatch, ident, bench
) -> None:
    exchanges = _SELECTION[0]["exchanges"]
    ordered_info = _H(_VECTORS["info_replies"][1]["reply"])
    absent = _H(EXCHANGES["absent_info"]["reply"])
    absent_at_9 = absent[:3] + b"\x09" + absent[4:]
    fake = fake_transport(
        [
            ident,
            *_sealed(_DIRECTORY, absent_at_9, _H(exchanges[0]["reply"]), ordered_info),
            ident,
            *_sealed(
                _DIRECTORY,
                ordered_info,
                *(_H(exchange["reply"]) for exchange in exchanges[1:]),
            ),
        ]
    )
    dev = _device(_ble(monkeypatch, fake))
    async with dev:
        _owner_session(dev)
        await dev.stores.discover(bench_minor_10=bench)
        assert (await dev.stores.info(9)).state is StoreState.ABSENT
        assert await dev.stores.configure_slideshow(_ORDERED) == _ORDERED
        pending = await dev.stores.slideshow_info()
        assert pending.preference == _ORDERED
        assert pending.cursor is not None and pending.glass is None
        requests = [
            _IDENT_REQUEST,
            _LIST_REQUEST,
            _H("00 58 02 09"),
            _H(exchanges[0]["request"]),
            _INFO_REQUEST,
        ]
        assert _owner_commands(fake) == requests
    async with dev:
        _owner_session(dev)
        await dev.stores.discover(bench_minor_10=bench)
        assert (await dev.stores.slideshow_info()).preference == _ORDERED
        for exchange in exchanges[1:]:
            request = _H(exchange["request"])
            preference = _preference(request)
            assert await dev.stores.configure_slideshow(preference) == preference
    assert _owner_commands(fake) == [
        *requests,
        _IDENT_REQUEST,
        _LIST_REQUEST,
        _INFO_REQUEST,
        *(_H(exchange["request"]) for exchange in exchanges[1:]),
    ]


async def test_config_rejects_id_outside_current_directory(fake_transport, monkeypatch) -> None:
    fake = fake_transport([_IDENT, *_sealed(_DIRECTORY)])
    async with _device(_ble(monkeypatch, fake)) as dev:
        _owner_session(dev)
        await dev.stores.discover()
        with pytest.raises(ValueError):
            await dev.stores.configure_slideshow(SlideshowPreference(SlideshowMode.ORDERED, (7, 8)))
        assert fake.is_connected
    assert _owner_commands(fake) == [_IDENT_REQUEST, _LIST_REQUEST]


@pytest.mark.parametrize(
    ("replies", "error"),
    [
        pytest.param([OpenDisplayTimeoutError], OpenDisplayTimeoutError, id="timeout"),
        pytest.param([asyncio.CancelledError], asyncio.CancelledError, id="cancelled"),
        pytest.param([_H("00 58 10 01 03 07 00 09")], InvalidResponseError, id="wrong-order-echo"),
        pytest.param([_H("00 58 10 01 03 09 00 07"), OpenDisplayTimeoutError], OpenDisplayTimeoutError, id="unsealed"),
    ],
)
async def test_uncertain_config_drops_connection_without_retry(fake_transport, monkeypatch, replies, error) -> None:
    if error is InvalidResponseError:
        script = _sealed(_DIRECTORY, *replies)
    else:
        script = [*_sealed(_DIRECTORY), *replies]
    fake = fake_transport([_IDENT, *script])
    async with _device(_ble(monkeypatch, fake)) as dev:
        _owner_session(dev)
        await dev.stores.discover()
        with pytest.raises(error):
            await dev.stores.configure_slideshow(_ORDERED)
        assert not fake.is_connected
    assert _owner_commands(fake) == [
        _IDENT_REQUEST,
        _LIST_REQUEST,
        _H(_SELECTION[0]["exchanges"][0]["request"]),
    ]


async def test_config_does_not_write_when_only_actions_are_advertised(fake_transport, monkeypatch) -> None:
    actions_only = _H("00 58 01 20 00 ff 03 00 07 09")
    fake = fake_transport([_IDENT, *_sealed(actions_only)])
    async with _device(_ble(monkeypatch, fake)) as dev:
        _owner_session(dev)
        await dev.stores.discover()
        with pytest.raises(StoreNotSupportedError):
            await dev.stores.configure_slideshow(_ORDERED)
    assert _owner_commands(fake) == [_IDENT_REQUEST, _LIST_REQUEST]


async def test_config_reports_runtime_unknown_store_then_requires_rediscovery(fake_transport, monkeypatch) -> None:
    unknown = next(case["exchanges"][0] for case in _SELECTION if case["name"] == "unknown endpoint")
    original = _H("00 58 01 08 00 ff 01 08")
    fake = fake_transport(
        [
            _IDENT,
            *_sealed(original, _H(unknown["reply"])),
        ]
    )
    async with _device(_ble(monkeypatch, fake)) as dev:
        _owner_session(dev)
        await dev.stores.discover()
        with pytest.raises(StoreRefusedError) as failure:
            await dev.stores.configure_slideshow(_preference(_H(unknown["request"])))
        assert failure.value.code is StoreErrorCode.UNKNOWN_STORE
        assert fake.is_connected
        with pytest.raises(StoreDiscoveryRequiredError):
            await dev.stores.slideshow_info()
    assert _owner_commands(fake) == [_IDENT_REQUEST, _LIST_REQUEST, _H(unknown["request"])]


@pytest.mark.parametrize("vector", _VECTORS["actions"], ids=lambda vector: vector["name"])
def test_qualified_actions_round_trip_the_canonical_wire(vector) -> None:
    body = _H(vector["tlv"])[4:]
    parsed = parse_action_table(body)
    assert serialize_action_table(parsed) == body
    for step in parsed[0].steps:
        if step.effect != ActionEffect.DISPLAY_SLOT:
            assert step.effect is ActionEffect.DISPLAY_STORE_SLOT


def _display_action(store_id: int, slot: int) -> ActionEntry:
    return ActionEntry(ActionTrigger.HOST, 0x42, steps=(ActionStep(ActionEffect.DISPLAY_STORE_SLOT, store_id, slot),))


async def test_qualified_action_writes_before_bindings_without_slideshow_capability(fake_transport) -> None:
    actions_only = _H("00 58 01 20 00 ff 03 00 07 fe")
    raw = _config(_CONFIG_PACKETS + _STORE_BINDINGS)
    entry = _display_action(254, 239)
    expected = _config(_CONFIG_PACKETS + _H(_VECTORS["actions"][3]["tlv"]) + _STORE_BINDINGS)
    info = _ACTION_INFO + bytes(8)
    fake = fake_transport([_IDENT, actions_only, info, _read_reply(raw), _H("00 41"), info])
    async with _device(fake) as dev:
        await dev.stores.discover()
        await dev.write_action_table((entry,))
    assert fake.written == [
        _IDENT_REQUEST,
        _LIST_REQUEST,
        _ACTION_INFO,
        _READ_CONFIG,
        _H("00 41") + expected,
        _ACTION_INFO,
    ]


def test_config_serializer_places_store_bindings_after_baseline_extensions() -> None:
    baseline = _H("02 a1 01 00 ff")
    candidate = _H("03 b4 01 00 18")
    action = _H(_VECTORS["actions"][3]["tlv"])
    raw = _config(_CONFIG_PACKETS + baseline + _STORE_BINDINGS + candidate + action)
    config = parse_config_response(raw, require_display=False)
    assert serialize_config(config)[3:-2].endswith(baseline + action + candidate + _STORE_BINDINGS)


@pytest.mark.parametrize(
    ("ident", "directory", "target", "read_only", "error"),
    [
        pytest.param(_IDENT, None, (7, 0), False, StoreDiscoveryRequiredError, id="no-discovery"),
        pytest.param(_IDENT, _H("00 58 01 08 00 ff 01 07"), (7, 0), False, StoreNotSupportedError, id="slideshow-only"),
        pytest.param(_H(_PEERS[3]["ident"]), _DIRECTORY, (7, 0), False, StoreNotSupportedError, id="old-protocol"),
        pytest.param(_IDENT, _DIRECTORY, (255, 0), False, ValueError, id="reserved-id"),
        pytest.param(_IDENT, _DIRECTORY, (7, 240), False, ValueError, id="reserved-slot"),
        pytest.param(_IDENT, _DIRECTORY, (7, 0), True, ConfigReadOnlyError, id="read-only"),
        pytest.param(_H("00 46 0f 80 00"), _DIRECTORY, (7, 0), False, NotPermittedError, id="third-party"),
    ],
)
async def test_introducing_qualified_action_checks_capability_and_arguments(
    fake_transport, ident, directory, target, read_only, error
) -> None:
    prefix = [ident, directory] if directory else []
    raw = _READ_ONLY_CONFIG if read_only else _config(_CONFIG_PACKETS)
    fake = fake_transport([*prefix, _ACTION_INFO + bytes(8), _read_reply(raw)])
    async with _device(fake) as dev:
        if directory:
            await dev.stores.discover()
        with pytest.raises(error):
            await dev.write_action_table((_display_action(*target),))
    assert fake.written == [*([_IDENT_REQUEST, _LIST_REQUEST] if directory else []), _ACTION_INFO, _READ_CONFIG]


@pytest.mark.parametrize("add_timer", [False, True], ids=["no-op", "add-legacy-timer"])
async def test_legacy_slideshow_edit_preserves_existing_qualified_action(fake_transport, add_timer) -> None:
    body = _H(_VECTORS["actions"][1]["tlv"])[4:]
    raw = _config(_CONFIG_PACKETS + _table(body) + _STORE_BINDINGS)
    expected = _config(_CONFIG_PACKETS + _table(body + TIMER) + _STORE_BINDINGS)
    info = _ACTION_INFO + bytes(8)
    replies = [_H("00 41"), info] if add_timer else []
    fake = fake_transport([info, _read_reply(raw), *replies])
    async with _device(fake) as dev:
        await dev.set_slideshow(SlideshowConfig(timer_minutes=1) if add_timer else None)
    writes = [_H("00 41") + expected, _ACTION_INFO] if add_timer else []
    assert fake.written == [_ACTION_INFO, _READ_CONFIG, *writes]


@pytest.mark.parametrize("vector", _VECTORS["capabilities"]["malformed"], ids=lambda vector: vector["name"])
async def test_malformed_discovery_does_not_grant_slideshow_capability(fake_transport, vector) -> None:
    malformed_ident = "record" in vector["name"] or "board name" in vector["name"]
    denied = "dispatcher" in vector["name"]
    fake = fake_transport([_H(vector["ident"]), _H(vector["reply"])])
    async with _device(fake) as dev:
        with pytest.raises(AuthenticationRequiredError if denied else InvalidResponseError):
            await dev.stores.discover()
        if fake.is_connected:
            with pytest.raises(StoreDiscoveryRequiredError):
                await dev.stores.slideshow_info()
    assert fake.written == [_IDENT_REQUEST, *([] if malformed_ident else [_LIST_REQUEST])]


def test_section_14_accepts_a_complete_ident_board_field() -> None:
    records = _H("1e 00 a8 00 80 01 03") * 4
    tail = _H("00 00 10 00 00 00")
    name = b"a" * 32
    ident = parse_read_ident(_H("00 46 0f 01 04") + records + tail + bytes([len(name)]) + name + b"\xaa")
    assert len(ident.displays) == 4 and ident.board == name.decode()
    assert ident.extra == b"\xaa"


@pytest.mark.parametrize(
    "reply",
    [
        pytest.param(_H("00 46 0f 01 05") + _H("1e 00 a8 00 80 01 03") * 5, id="too-many-displays"),
        pytest.param(_H("00 46 0f 01 00 00 00 10 00 00 00 21") + b"a" * 33, id="oversize-board-field"),
    ],
)
def test_section_14_rejects_ident_fields_over_the_limit(reply) -> None:
    with pytest.raises(InvalidResponseError):
        parse_read_ident(reply)
