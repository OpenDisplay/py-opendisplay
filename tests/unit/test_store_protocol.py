"""Replay opendisplay-protocol's STORE vectors from commit 844aef0 offline."""

from __future__ import annotations

import json
from pathlib import Path
from struct import pack_into, unpack_from

import pytest

from opendisplay import AuthenticationRequiredError, ClaimModeError, InvalidResponseError
from opendisplay.models.stores import StoreCommand, StoreFlag, StoreRef, StoreState
from opendisplay.protocol import stores
from opendisplay.sec2.errors import Sec2RecordError

VECTORS = json.loads((Path(__file__).parent / "data" / "store_vectors.json").read_text())
EXCHANGES = VECTORS["exchanges"]


def _exchange(name):
    exchange = EXCHANGES[name]
    command = StoreCommand(exchange["subcommand"])
    fields = tuple(exchange["request_fields"])
    if command not in (
        StoreCommand.LIST,
        StoreCommand.INFO,
        StoreCommand.RESET_REPORT,
        StoreCommand.RESET_RETRY,
        StoreCommand.RETIRE,
    ):
        store_id, opaque_binding, *body = fields
        fields = (StoreRef(store_id, bytes.fromhex(opaque_binding)), *body)
    if command is StoreCommand.INITIALIZE_CONFIRM:
        fields = (fields[0], bytes.fromhex(fields[1]))
    if command is StoreCommand.WRITE_START:
        fields = (*fields[:-2], int(fields[-2].replace(" ", ""), 16), bytes.fromhex(fields[-1]))

    match command:
        case StoreCommand.SLOT_LIST:
            # The canonical available INFO advertises 240 slots.
            echoed = (*fields, EXCHANGES["available_info"]["reply_fields"][5])
        case StoreCommand.DISPLAY | StoreCommand.ERASE:
            echoed = fields[:2]
        case StoreCommand.INITIALIZE_CONFIRM:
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
    _, builder, fields, parser, echoed = _exchange(name)
    vector = EXCHANGES[name]
    assert builder(*fields) == bytes.fromhex(vector["request"])
    result = parser(bytes.fromhex(vector["reply"]), *echoed)
    if name.startswith("write_"):
        assert result == bytes.fromhex(vector["reply_fields"][-1])


@pytest.mark.parametrize(
    ("name", "reply", "classification"),
    [case for case in VECTORS["classified_replies"].values() if case[1] is not None],
    ids=[name for name, case in VECTORS["classified_replies"].items() if case[1] is not None],
)
def test_classified_store_replies(name, reply, classification) -> None:
    _, _, _, parser, echoed = _exchange(name)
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
def test_initialization_confirmation_refusals(reply) -> None:
    _assert_store_refusal("initialize_confirm", reply)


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
    with pytest.raises(ValueError, match="page limit"):
        stores.build_store_reset_report_command(start, limit)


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


@pytest.mark.parametrize(
    "reply", VECTORS["recovery_confirmation_refusals"].values(), ids=VECTORS["recovery_confirmation_refusals"]
)
def test_recovery_confirmation_refusals(reply: str) -> None:
    command = StoreCommand(bytes.fromhex(reply)[3])
    _assert_store_refusal(command.name.lower(), reply)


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
