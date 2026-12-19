"""Replay opendisplay-protocol's STORE vectors from commit 686445b offline."""

from __future__ import annotations

import json
from pathlib import Path
from struct import pack_into, unpack_from

import pytest

from opendisplay import AuthenticationRequiredError, ClaimModeError, InvalidResponseError
from opendisplay.exceptions import FrameTooLongError, IntegrityCheckError
from opendisplay.models.stores import StoreCommand, StoreFlag, StoreGuard, StoreRef, StoreState
from opendisplay.protocol import stores
from opendisplay.sec2.errors import ClaimQuarantinedError, Sec2RecordError

VECTORS = json.loads((Path(__file__).parent / "data" / "store_vectors.json").read_text())
EXCHANGES = VECTORS["exchanges"]


def _exchange(name):
    exchange = EXCHANGES[name]
    command = StoreCommand(exchange["subcommand"])
    fields = tuple(exchange["request_fields"])
    if command not in (StoreCommand.LIST, StoreCommand.INFO):
        store_id, opaque_binding, *body = fields
        fields = (StoreRef(store_id, bytes.fromhex(opaque_binding)), *body)
    if command is StoreCommand.INITIALIZE:
        fields = (fields[0], StoreState(fields[1]))
    if command is StoreCommand.WRITE_START:
        fields = (*fields[:-2], int(fields[-2].replace(" ", ""), 16), bytes.fromhex(fields[-1]))

    match command:
        case StoreCommand.SLOT_LIST:
            # The canonical available INFO advertises 240 slots.
            echoed = (*fields, EXCHANGES["available_info"]["reply_fields"][5])
        case StoreCommand.DISPLAY | StoreCommand.ERASE:
            echoed = fields[:2]
        case StoreCommand.INITIALIZE:
            echoed = fields[:1]
        case StoreCommand.WRITE_START:
            echoed = (*fields[:2], *fields[-2:])
        case _:
            echoed = fields
    operation = command.name.lower()
    builder = getattr(stores, f"build_store_{operation}_command")
    parser = getattr(stores, f"parse_store_{operation}")
    return command, builder, fields, parser, echoed


@pytest.mark.parametrize("name", EXCHANGES)
def test_store_exchange(name) -> None:
    command, builder, fields, parser, echoed = _exchange(name)
    vector = EXCHANGES[name]
    options = {"scrub": bool(vector["request_fields"][-1])} if command is StoreCommand.INITIALIZE else {}
    assert builder(*fields, **options) == bytes.fromhex(vector["request"])
    result = parser(bytes.fromhex(vector["reply"]), *echoed)
    if name.startswith("write_"):
        assert result == bytes.fromhex(vector["reply_fields"][-1])
    if command is StoreCommand.INITIALIZE:
        new_id, new_binding = vector["reply_fields"]
        assert result == StoreRef(new_id, bytes.fromhex(new_binding))


@pytest.mark.parametrize(
    ("name", "reply", "classification"),
    [case for case in VECTORS["classified_replies"].values() if case[1] is not None],
    ids=[name for name, case in VECTORS["classified_replies"].items() if case[1] is not None],
)
def test_classified_store_replies(name, reply, classification) -> None:
    _, _, _, parser, echoed = _exchange(name)
    if classification == "ack":
        assert parser(bytes.fromhex(reply), *echoed) == parser(bytes.fromhex(EXCHANGES[name]["reply"]), *echoed)
        return
    if classification.startswith("invalid"):
        expected = InvalidResponseError
    elif classification == "unsupported":
        expected = stores.StoreNotSupportedError
    elif classification == "auth":
        expected = AuthenticationRequiredError
    else:
        assert classification == "gate"
        expected = ClaimModeError if bytes.fromhex(reply)[2] == 0xFD else Sec2RecordError
    with pytest.raises(expected):
        parser(bytes.fromhex(reply), *echoed)


@pytest.mark.parametrize(
    ("name", "reply"),
    [(case[0], case[2]) for case in VECTORS["state_exchanges"].values()],
    ids=VECTORS["state_exchanges"],
)
def test_store_refusals_preserve_operation_and_code(name, reply) -> None:
    _assert_store_refusal(name, reply)


def _assert_store_refusal(name: str, reply: str) -> None:
    command, _, _, parser, echoed = _exchange(name)
    wire = bytes.fromhex(reply)
    with pytest.raises(stores.StoreRefusedError) as refusal:
        parser(wire, *echoed)
    assert refusal.value.command is command
    assert refusal.value.code == wire[2]


@pytest.mark.parametrize(
    "reply",
    [pytest.param(reply, id=name) for name, reply in VECTORS["initialization_refusals"].items()],
)
def test_initialization_refusals(reply) -> None:
    _assert_store_refusal("initialize", reply)


@pytest.mark.parametrize("name", VECTORS["refusal_exchanges"])
def test_malformed_request_refusal_frames(name: str) -> None:
    vector = VECTORS["refusal_exchanges"][name]
    reply = bytes.fromhex(vector["reply"])
    try:
        command = StoreCommand(reply[3])
    except ValueError:
        # A missing or unknown selector cannot identify any outstanding host operation.
        _, _, _, parser, echoed = _exchange("inventory_page")
        with pytest.raises(InvalidResponseError):
            parser(reply, *echoed)
        return

    known_exchange = next(key for key, value in EXCHANGES.items() if value["subcommand"] == command)
    _assert_store_refusal(known_exchange, vector["reply"])


@pytest.mark.parametrize("name", ["zero_list_limit", "large_list_limit"])
def test_store_request_builders_reject_out_of_range_page_limits(name: str) -> None:
    request = bytes.fromhex(VECTORS["refusal_exchanges"][name]["request"])
    start, limit = request[3:]
    with pytest.raises(ValueError, match="page limit"):
        stores.build_store_list_command(start, limit)
    with pytest.raises(ValueError, match="page limit"):
        stores.build_store_slot_list_command(StoreRef(7, bytes.fromhex("11 22 33 44 55 66 77 88")), start, limit)


@pytest.mark.parametrize("name", ["short_binding", "zero_binding", "reserved_store"])
def test_invalid_store_references_cannot_be_built(name: str) -> None:
    request = bytes.fromhex(VECTORS["refusal_exchanges"][name]["request"])
    store_id, *binding = request[3:]
    if name == "reserved_store":
        with pytest.raises(ValueError, match="Store ID"):
            stores.build_store_info_command(store_id)
        binding = list(bytes.fromhex("11 22 33 44 55 66 77 88"))
    with pytest.raises(ValueError):
        StoreRef(store_id, bytes(binding))


@pytest.mark.parametrize(
    "name",
    [
        "direct_inline_data",
        "wrong_endian_start",
        "pipe_partial_missing_rect",
        "pipe_partial",
        "live_drive_start",
        "live_drive_optional_suffix_not_examined",
        "named_wrong_slot",
    ],
)
def test_store_write_start_builder_rejects_disallowed_forms(name: str) -> None:
    request = bytes.fromhex(VECTORS["refusal_exchanges"][name]["request"])
    store_id, binding = request[3], request[4:12]
    slot, guard, old_digest, old_fingerprint = unpack_from("<BBII", request, 12)
    start_command = int.from_bytes(request[22:24], "big")
    with pytest.raises(ValueError):
        stores.build_store_write_start_command(
            StoreRef(store_id, binding), slot, guard, old_digest, old_fingerprint, start_command, request[24:]
        )


def test_incompatible_store_info_allows_initialization_without_current_adoption() -> None:
    vector = EXCHANGES["blank_info"]
    reply = bytearray.fromhex(vector["reply"])
    reply[6] = StoreState.INCOMPATIBLE
    (store_id,) = vector["request_fields"]
    info = stores.parse_store_info(bytes(reply), store_id)
    assert info.state is StoreState.INCOMPATIBLE
    assert info.supports(StoreFlag.INITIALIZE)
    assert not info.supports(StoreFlag.ADOPTED)

    reply[7:9] = (StoreFlag.INITIALIZE | StoreFlag.ADOPTED).to_bytes(2, "little")
    with pytest.raises(InvalidResponseError, match="unusable layout"):
        stores.parse_store_info(bytes(reply), store_id)


@pytest.mark.parametrize(
    ("region_bytes", "erase_bytes"),
    [
        pytest.param(0, 4096, id="zero-region"),
        pytest.param(983040, 0, id="zero-erase-unit"),
        pytest.param(983041, 4096, id="partial-erase-unit"),
    ],
)
def test_store_info_rejects_initialization_with_invalid_raw_geometry(region_bytes: int, erase_bytes: int) -> None:
    vector = EXCHANGES["blank_info"]
    reply = bytearray.fromhex(vector["reply"])
    pack_into("<II", reply, 18, region_bytes, erase_bytes)
    (store_id,) = vector["request_fields"]
    with pytest.raises(InvalidResponseError, match="whole number of raw erase units"):
        stores.parse_store_info(bytes(reply), store_id)


@pytest.mark.parametrize(
    ("reply", "error"),
    [
        ("00 58 FF", IntegrityCheckError),
        ("FF 58 FE", FrameTooLongError),
        ("FF 58 FB", ClaimQuarantinedError),
    ],
)
def test_store_dispatcher_gate_replies(reply: str, error: type[Exception]) -> None:
    _, _, _, parser, echoed = _exchange("erase_all")
    with pytest.raises(error):
        parser(bytes.fromhex(reply), *echoed)


def test_store_info_keeps_unknown_backend_without_authorizing_operations() -> None:
    _, _, _, parser, echoed = _exchange("available_info")
    reply = bytearray.fromhex(EXCHANGES["available_info"]["reply"])
    reply[4] = 0x80
    info = parser(bytes(reply), *echoed)
    assert info.backend == 0x80
    assert not info.supports(StoreFlag.DISPLAY)


@pytest.mark.parametrize(
    ("name", "offset", "value", "reason"),
    [
        ("available_info", 9, 241, "slot count above 240"),
        ("absent_info", 10, 1, "absent store advertised binding or geometry"),
        ("slot_list", 4, 0xFF, "wrong reference, start or length"),
        ("slot_list_end", 12, 237, "wrong reference, start or length"),
    ],
)
def test_store_reply_rejects_invalid_fields(name: str, offset: int, value: int, reason: str) -> None:
    _, _, _, parser, echoed = _exchange(name)
    reply = bytearray.fromhex(EXCHANGES[name]["reply"])
    reply[offset] = value
    with pytest.raises(InvalidResponseError, match=reason):
        parser(bytes(reply), *echoed)


def test_store_page_rejects_short_header() -> None:
    name = "inventory_page"
    _, _, _, parser, echoed = _exchange(name)
    with pytest.raises(InvalidResponseError, match="short page"):
        parser(bytes.fromhex(EXCHANGES[name]["reply"])[:6], *echoed)


def test_store_slot_list_rejects_empty_page_before_end() -> None:
    _, _, _, parser, echoed = _exchange("slot_list")
    reply = bytes.fromhex(EXCHANGES["slot_list"]["reply"])[:13] + b"\x00"
    with pytest.raises(InvalidResponseError, match="invalid count for the requested range"):
        parser(reply, *echoed)


@pytest.mark.parametrize("state", [StoreState.BLANK, StoreState.FOREIGN, StoreState.INCOMPATIBLE])
def test_store_initialize_sends_the_expected_state_byte(state: StoreState) -> None:
    _, builder, (ref, _), _, _ = _exchange("initialize")
    request = bytes.fromhex(EXCHANGES["initialize"]["request"])
    assert builder(ref, state) == request[:-2] + bytes([state, 0])


@pytest.mark.parametrize("state", [StoreState.AVAILABLE, StoreState.READ_ONLY, StoreState.ABSENT])
def test_store_initialize_rejects_unusable_expected_state(state: StoreState) -> None:
    _, builder, (ref, _), _, _ = _exchange("initialize")
    with pytest.raises(ValueError, match="expected blank, foreign or incompatible"):
        builder(ref, state)


@pytest.mark.parametrize(
    ("name", "guard", "old_digest", "old_fingerprint", "reason"),
    [
        ("write_direct", StoreGuard.EMPTY, 1, 0, "EMPTY guard"),
        ("write_named", StoreGuard.EXACT, 1, 0, "EXACT guard"),
        ("write_direct", StoreGuard.RESTART, 0, 1, "RESTART guard"),
    ],
)
def test_store_write_builder_rejects_inconsistent_guard(
    name: str, guard: StoreGuard, old_digest: int, old_fingerprint: int, reason: str
) -> None:
    _, builder, (ref, slot, _, _, _, start_command, body), _, _ = _exchange(name)
    with pytest.raises(ValueError, match=reason):
        builder(ref, slot, guard, old_digest, old_fingerprint, start_command, body)


@pytest.mark.parametrize(
    ("name", "suffix", "reason"),
    [
        ("write_pipe", b"", "wrong PIPE ACK length"),
        ("write_pipe", bytes.fromhex("01 04 02 C8 00 02"), "invalid PIPE ACK parameters"),
        ("write_direct", b"\x01", "unexpected Direct ACK body"),
    ],
)
def test_store_write_rejects_invalid_nested_ack(name: str, suffix: bytes, reason: str) -> None:
    _, _, _, parser, echoed = _exchange(name)
    reply = bytes.fromhex(EXCHANGES[name]["reply"])[:15] + suffix
    with pytest.raises(InvalidResponseError, match=reason):
        parser(reply, *echoed)


@pytest.mark.parametrize("bad", [1, 2, "false", None])
def test_scrub_requires_an_explicit_boolean(bad) -> None:
    _, builder, (ref, state), _, _ = _exchange("initialize")
    with pytest.raises(ValueError, match="boolean"):
        builder(ref, state, scrub=bad)


@pytest.mark.parametrize("name", ["available_info", "adopted_read_only_info", "unadopted_info"])
def test_compatible_layout_cannot_offer_initialize(name) -> None:
    data = bytearray.fromhex(EXCHANGES[name]["reply"])
    data[7] |= StoreFlag.INITIALIZE
    with pytest.raises(InvalidResponseError, match="initialization"):
        stores.parse_store_info(bytes(data), 7)


def test_adopted_store_cannot_offer_adoption() -> None:
    data = bytearray.fromhex(EXCHANGES["adopted_read_only_info"]["reply"])
    data[7] |= StoreFlag.ADOPT
    with pytest.raises(InvalidResponseError, match="adoption"):
        stores.parse_store_info(bytes(data), 7)


def test_reserved_values_grant_no_operations() -> None:
    for sub in (0x0C, 0x0D, 0x0E):
        with pytest.raises(ValueError):
            StoreCommand(sub)
    reply = bytearray.fromhex(EXCHANGES["blank_info"]["reply"])
    reply[6:8] = bytes([6, StoreFlag.LEGACY])
    info = stores.parse_store_info(bytes(reply), 7)
    assert info.state == 6 and not isinstance(info.state, StoreState)
    assert not info.supports(StoreFlag.LEGACY)
    with pytest.raises(stores.StoreRefusedError) as refused:
        stores.parse_store_list(bytes.fromhex("ff 58 0b 01"), 0, 1)
    assert type(refused.value.code) is int and refused.value.code == 11


def test_sd_cannot_offer_initialization_even_with_raw_geometry() -> None:
    data = bytearray.fromhex(EXCHANGES["blank_info"]["reply"])
    data[4] = stores.StoreBackend.SD
    with pytest.raises(InvalidResponseError, match="SD store"):
        stores.parse_store_info(bytes(data), 7)
