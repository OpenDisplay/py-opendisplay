"""Qualified operations through the public store view and scripted transports."""

from __future__ import annotations

import asyncio
import time
from types import SimpleNamespace

import pytest
from queue_link import QueueLink
from test_device_slots import _KEY_D2H, _KEY_H2D, _sealed
from test_store_protocol import EXCHANGES, VECTORS

from opendisplay import (
    AuthenticationRequiredError,
    InvalidResponseError,
    OpenDisplayConnectionError,
    OpenDisplayDevice,
    OpenDisplayTimeoutError,
    ProtocolError,
    Sec2RequiredError,
    SlideshowMode,
    SlideshowPreference,
    SlotStoreNotSupportedError,
    StoreDiscoveryRequiredError,
    StoreErrorCode,
    StoreNotSupportedError,
    redraw,
)
from opendisplay.device.api import Device
from opendisplay.models.stores import StoreBackend, StoreFlag, StoreRef, StoreState
from opendisplay.protocol.stores import StoreRefusedError
from opendisplay.sec2.session import Sec2Session, open_h2d
from opendisplay.transport import BLEConnection, TcpTransport

_H = bytes.fromhex
_IDENT_REQUEST = _H("00 46")
_IDENT = _H("00 46 0A 03 00")
_LIST = _H("00 58 01 00 20")
_INVENTORY = _H("00 58 01 00 00 FF 01 07")
_PROBE = _H("00 58 05")
_FORBIDDEN = _H("FF 58 06 05")


def _request(name: str) -> bytes:
    return _H(EXCHANGES[name]["request"])


def _reply(name: str) -> bytes:
    return _H(EXCHANGES[name]["reply"])


_INITIALIZED_REF = StoreRef(EXCHANGES["initialize"]["reply_fields"][0], _H(EXCHANGES["initialize"]["reply_fields"][1]))


def _device(transport) -> OpenDisplayDevice:
    return OpenDisplayDevice(transport=transport, auto_interrogate=False)


def _ble(monkeypatch, fake):
    ble = BLEConnection("AA:BB:CC:DD:EE:FF")
    ble._client = SimpleNamespace(mtu_size=247, is_connected=True)
    for method in ("connect", "disconnect", "write_command", "read_response", "drain_notifications"):
        monkeypatch.setattr(ble, method, getattr(fake, method))
    return ble


def _tcp(monkeypatch, fake, **kwargs):
    tcp = TcpTransport("192.0.2.7", 2446, **kwargs)
    tcp._writer = SimpleNamespace(is_closing=lambda: False)
    for method in ("connect", "disconnect", "write_command", "read_response", "drain_notifications"):
        monkeypatch.setattr(tcp, method, getattr(fake, method))
    return tcp


def _owner_session(dev):
    dev._channel.session = Sec2Session(_KEY_H2D, _KEY_D2H, established_at=time.monotonic())


def _owner_commands(fake):
    return [frame if frame == _IDENT_REQUEST else frame[:2] + open_h2d(_KEY_H2D, frame) for frame in fake.written]


@pytest.mark.parametrize(
    "ident",
    [_IDENT, _H(VECTORS["downgrade"]["ident_reply"]), _H("FF 46")],
    ids=["no-store-opcode", "old-minor", "no-ident-opcode"],
)
async def test_old_firmware_leaves_legacy_operations_available(fake_transport, ident) -> None:
    legacy = VECTORS["legacy"]
    probe = [_H(VECTORS["downgrade"]["admitted_store_probe_reply"])] if ident == _IDENT else []
    fake = fake_transport([ident, *probe, _H(legacy["raw_info"])])
    async with _device(fake) as dev:
        assert not fake.written
        assert await dev.stores.discover() is None
        assert (await dev.flash_info()).mounted
    assert fake.written == [_IDENT_REQUEST, *([_LIST] if probe else []), _H(legacy["info_request"])]


@pytest.mark.parametrize(
    ("reply", "error"),
    [
        (_H("00 58 01 00 00 FF 02 02"), InvalidResponseError),
        (OpenDisplayTimeoutError, OpenDisplayTimeoutError),
        (asyncio.CancelledError, asyncio.CancelledError),
    ],
)
async def test_unusable_inventory_reply_closes_connection(fake_transport, reply, error) -> None:
    fake = fake_transport([_IDENT, reply, _reply("empty_inventory")])
    async with _device(fake) as dev:
        with pytest.raises(error):
            await dev.stores.discover()
        assert not fake.is_connected
    assert fake.written == [_IDENT_REQUEST, _LIST]


async def test_inventory_auth_gate_never_falls_back_to_legacy(fake_transport) -> None:
    fake = fake_transport([_IDENT, _H("00 58 FE")])
    async with _device(fake) as dev:
        with pytest.raises(AuthenticationRequiredError):
            await dev.stores.discover()
    assert fake.written == [_IDENT_REQUEST, _LIST]


async def test_inventory_paginates_and_keeps_absent_legacy_store_distinct(fake_transport) -> None:
    fake = fake_transport(
        [_IDENT, _reply("inventory_page"), _reply("inventory_tail"), _reply("absent_info"), _reply("available_info")]
    )
    async with _device(fake) as dev:
        directory = await dev.stores.discover()
        assert directory is not None and directory.ids == (2, 7, 254)
        absent = await dev.stores.info(2)
        raw = await dev.stores.info(7)
        assert absent.backend is StoreBackend.SD and absent.state is StoreState.ABSENT and absent.ref is None
        assert raw.backend is StoreBackend.RAW and raw.state is StoreState.AVAILABLE
        assert (raw.slot_count, raw.frame_bytes, raw.stride_bytes) == (240, 4032, 4096)
    assert fake.written == [
        _IDENT_REQUEST,
        _LIST,
        _H("00 58 01 08 20"),
        _request("absent_info"),
        _request("available_info"),
    ]


async def test_adopt_requires_consent_and_returns_new_binding(fake_transport, monkeypatch) -> None:
    info = _reply("unadopted_info")
    fake = fake_transport([_IDENT, *_sealed(_INVENTORY, info, info, _reply("adopt"))])
    async with _device(_ble(monkeypatch, fake)) as dev:
        _owner_session(dev)
        await dev.stores.discover()
        ref = (await dev.stores.info(7)).ref
        assert ref is not None
        before = list(fake.written)
        with pytest.raises((ValueError, ProtocolError)):
            await dev.stores.adopt(ref, confirmed=False)
        assert fake.written == before
        adopted = await dev.stores.adopt(ref, confirmed=True)
        assert adopted.id == ref.id and adopted.binding != ref.binding
    assert _owner_commands(fake) == [
        _IDENT_REQUEST,
        _LIST,
        _request("unadopted_info"),
        _request("unadopted_info"),
        _request("adopt"),
    ]


@pytest.mark.parametrize("consent", [False, True])
@pytest.mark.parametrize(("scrub", "timeout"), [(False, 839.2), (True, 855.2)])
async def test_initialize_requires_consent_and_sends_one_request(
    fake_transport, monkeypatch, consent, scrub, timeout
) -> None:
    info = _reply("blank_info")
    info = info[:18] + (8 * 1024**2).to_bytes(4, "little") + info[22:]
    fake = fake_transport([_IDENT, *_sealed(_INVENTORY, info, info, _reply("initialize"))])
    async with _device(_ble(monkeypatch, fake)) as dev:
        _owner_session(dev)
        await dev.stores.discover()
        ref = (await dev.stores.info(7)).ref
        assert ref is not None
        prepared = await dev.stores.prepare_initialize(ref, scrub=scrub)
        before = list(fake.written)
        assert _owner_commands(fake)[-2:] == [_request("blank_info"), _request("blank_info")]
        if consent:
            initialized = await dev.stores.confirm_initialize(prepared, confirmed=True)
            assert initialized == _INITIALIZED_REF
            request = _request("initialize")[:-1] + bytes([scrub])
            assert len(request[3:]) == 11
            assert _owner_commands(fake)[-2:] == [_request("blank_info"), request]
            assert fake.timeouts[-1] == pytest.approx(timeout)
            after = list(fake.written)
            with pytest.raises((ValueError, ProtocolError)):
                await dev.stores.confirm_initialize(prepared, confirmed=True)
            assert fake.written == after
        else:
            with pytest.raises((ValueError, ProtocolError)):
                await dev.stores.confirm_initialize(prepared, confirmed=False)
            assert fake.written == before


async def test_replacement_refuses_erase_before_sending_mutation(fake_transport, monkeypatch) -> None:
    fake = fake_transport([_IDENT, *_sealed(_INVENTORY, _reply("available_info"), _reply("initialized_info"))])
    async with _device(_ble(monkeypatch, fake)) as dev:
        _owner_session(dev)
        await dev.stores.discover()
        old_ref = (await dev.stores.info(7)).ref
        assert old_ref is not None
        with pytest.raises((OpenDisplayConnectionError, ProtocolError)):
            await dev.stores.erase_all(old_ref)
    assert _owner_commands(fake) == [_IDENT_REQUEST, _LIST, _request("available_info"), _request("initialized_info")]


@pytest.mark.parametrize("operation", ["display", "erase"])
async def test_guarded_operation_uses_fresh_head_metadata(fake_transport, monkeypatch, operation) -> None:
    member = _reply("slot_detail")
    detail = member[:12] + _H("EE FC 01") + member[15:]
    info = _reply("available_info")
    if operation == "erase":
        stride = 512 * 1024
        info = info[:14] + stride.to_bytes(4, "little") + (240 * stride).to_bytes(4, "little") + info[22:]
    fake = fake_transport([_IDENT, *_sealed(_INVENTORY, info, info, detail, _reply(operation))])
    async with _device(_ble(monkeypatch, fake)) as dev:
        _owner_session(dev)
        await dev.stores.discover()
        ref = (await dev.stores.info(7)).ref
        assert ref is not None
        await getattr(dev.stores, operation)(ref, 238)
    assert _owner_commands(fake)[-2:] == [_request("slot_detail")[:-1] + b"\xee", _request(operation)]
    if operation == "erase":
        # The canonical head occupies two 512 KiB strides of 4 KiB erase units.
        assert fake.timeouts[-1] == pytest.approx(122.4)


@pytest.mark.parametrize(
    ("replies", "error"),
    [
        pytest.param(_H("00 49 FF"), InvalidResponseError, id="legacy-ack"),
        pytest.param(_reply("erase_all") + b"\x00", InvalidResponseError, id="wrong-length"),
        pytest.param([OpenDisplayTimeoutError], OpenDisplayTimeoutError, id="timeout"),
        pytest.param([_reply("erase_all"), OpenDisplayTimeoutError], OpenDisplayTimeoutError, id="unsealed"),
    ],
)
async def test_unconfirmed_erase_all_closes_without_retry(fake_transport, monkeypatch, replies, error) -> None:
    info = _reply("available_info")
    prefix = (_INVENTORY, info, info)
    scripted = _sealed(*prefix, replies) if isinstance(replies, bytes) else [*_sealed(*prefix), *replies]
    fake = fake_transport([_IDENT, *scripted])
    async with _device(_ble(monkeypatch, fake)) as dev:
        _owner_session(dev)
        await dev.stores.discover()
        ref = (await dev.stores.info(7)).ref
        assert ref is not None
        with pytest.raises(error):
            await dev.stores.erase_all(ref)
        assert not fake.is_connected
    assert _owner_commands(fake)[-1] == _request("erase_all")
    assert len(fake.written) == 5


async def test_stale_refusal_never_retries_erase(fake_transport, monkeypatch) -> None:
    info = _reply("available_info")
    stale = _H(VECTORS["state_exchanges"]["stale_removed_binding"][2])
    fake = fake_transport([_IDENT, *_sealed(_INVENTORY, info, info, stale)])
    async with _device(_ble(monkeypatch, fake)) as dev:
        _owner_session(dev)
        await dev.stores.discover()
        ref = (await dev.stores.info(7)).ref
        assert ref is not None
        with pytest.raises(StoreRefusedError) as failure:
            await dev.stores.erase_all(ref)
        assert failure.value.code == 5
        assert fake.is_connected
        with pytest.raises(ProtocolError):
            await dev.stores.erase_all(ref)
    assert _owner_commands(fake)[-1] == _request("erase_all")
    assert len(fake.written) == 5


async def test_public_facades_share_a_store_view(fake_transport) -> None:
    fake = fake_transport([_IDENT, _reply("empty_inventory")])
    async with _device(fake) as dev:
        device = Device(dev)
        assert device.stores is dev.stores
        directory = await device.stores.discover()
        assert directory is not None and directory.ids == ()


async def test_plaintext_refusal_is_asked_once_and_sends_no_mutation(fake_transport, monkeypatch) -> None:
    fake = fake_transport([_IDENT, _INVENTORY, _reply("unadopted_info"), _FORBIDDEN])
    async with _device(_ble(monkeypatch, fake)) as dev:
        await dev.stores.discover()
        ref = (await dev.stores.info(7)).ref
        assert ref is not None
        with pytest.raises(Sec2RequiredError):
            await dev.stores.adopt(ref, confirmed=True)
        with pytest.raises(Sec2RequiredError):
            await dev.stores.configure_slideshow(SlideshowPreference(SlideshowMode.LEGACY))
        assert fake.is_connected
    assert fake.written == [_IDENT_REQUEST, _LIST, _request("unadopted_info"), _PROBE]


async def test_list_slots_advances_by_short_page_count(fake_transport) -> None:
    available = _reply("available_info")
    info = available[:9] + b"\x03" + available[10:]
    header = _reply("slot_list")[:12]
    first_page = header + _H("00 01 00 FC 40 30 20 10")
    next_page = header + _H("01 02 01 FF 00 00 00 00 02 F8 00 00 00 00")
    fake = fake_transport([_IDENT, _INVENTORY, info, info, first_page, next_page])
    async with _device(fake) as dev:
        await dev.stores.discover()
        ref = (await dev.stores.info(7)).ref
        assert ref is not None
        slots = await dev.stores.list_slots(ref)
        assert [(slot.index, slot.state, slot.digest) for slot in slots] == [
            (0, 0xFC, 0x10203040),
            (1, 0xFF, None),
            (2, 0xF8, None),
        ]
    assert fake.written[-2:] == [header + _H("00 20"), header + _H("01 20")]


async def test_incompatible_initialization_prompt_names_device_and_recovery(fake_transport, monkeypatch) -> None:
    blank = _reply("blank_info")
    incompatible = blank[:6] + bytes([StoreState.INCOMPATIBLE]) + blank[7:]
    fake = fake_transport([_IDENT, *_sealed(_INVENTORY, incompatible, incompatible, _reply("initialize"))])
    async with _device(_ble(monkeypatch, fake)) as dev:
        _owner_session(dev)
        await dev.stores.discover()
        ref = (await dev.stores.info(7)).ref
        assert ref is not None
        prepared = await dev.stores.prepare_initialize(ref)
        for detail in ("store 7", "module", "AA:BB:CC:DD:EE:FF", "incompatible", "are lost", "may recover"):
            assert detail in prepared.prompt
        assert "format sector was read" not in prepared.prompt
        assert await dev.stores.confirm_initialize(prepared, confirmed=True) == _INITIALIZED_REF
    assert _owner_commands(fake)[-2:] == [
        _request("blank_info"),
        _request("initialize")[:-2] + bytes([StoreState.INCOMPATIBLE, 0]),
    ]


async def test_blank_initialization_prompt_claims_only_the_format_sector(fake_transport, monkeypatch) -> None:
    blank = _reply("blank_info")
    fake = fake_transport([_IDENT, *_sealed(_INVENTORY, blank, blank)])
    async with _device(_ble(monkeypatch, fake)) as dev:
        _owner_session(dev)
        await dev.stores.discover()
        ref = (await dev.stores.info(7)).ref
        assert ref is not None
        prompt = (await dev.stores.prepare_initialize(ref)).prompt
        assert "observed state is blank" in prompt
        assert "Only the format sector was read and found erased" in prompt
        assert "erases the approved" not in prompt and "may recover" not in prompt


async def test_scrub_is_bound_to_the_owner_prompt_and_sent_once(fake_transport, monkeypatch) -> None:
    blank = _reply("blank_info")
    foreign = blank[:6] + bytes([StoreState.FOREIGN]) + blank[7:]
    fake = fake_transport([_IDENT, *_sealed(_INVENTORY, foreign, foreign, foreign, _reply("initialize_scrub"))])
    async with _device(_ble(monkeypatch, fake)) as dev:
        _owner_session(dev)
        await dev.stores.discover()
        ref = (await dev.stores.info(7)).ref
        assert ref is not None
        default = await dev.stores.prepare_initialize(ref)
        assert not default.scrub and "No scrub" in default.prompt and "Payload bytes can remain" in default.prompt
        with pytest.raises(ValueError, match="boolean"):
            await dev.stores.prepare_initialize(ref, scrub="false")
        scrub = await dev.stores.prepare_initialize(ref, scrub=True)
        assert scrub.scrub and "Full scrub" in scrub.prompt and "erased and verified" in scrub.prompt
        with pytest.raises(ValueError, match="not current"):
            await dev.stores.confirm_initialize(default, confirmed=True)
        assert await dev.stores.confirm_initialize(scrub, confirmed=True) == _INITIALIZED_REF
        with pytest.raises(ValueError, match="not current"):
            await dev.stores.confirm_initialize(scrub, confirmed=True)
    assert _owner_commands(fake)[-1] == _request("initialize_scrub")
    assert _owner_commands(fake).count(_request("initialize_scrub")) == 1


async def test_sd_can_be_adopted_but_never_initialized(fake_transport, monkeypatch) -> None:
    raw = _reply("unadopted_info")
    sd = raw[:4] + bytes([StoreBackend.SD, 4]) + raw[6:14] + bytes(12) + raw[26:]
    fake = fake_transport([_IDENT, *_sealed(_INVENTORY, sd, sd, sd, _reply("adopt"))])
    async with _device(_ble(monkeypatch, fake)) as dev:
        _owner_session(dev)
        await dev.stores.discover()
        ref = (await dev.stores.info(7)).ref
        assert ref is not None
        with pytest.raises(ProtocolError, match="no INITIALIZE"):
            await dev.stores.prepare_initialize(ref, scrub=True)
        assert (await dev.stores.adopt(ref, confirmed=True)).binding != ref.binding
    assert _owner_commands(fake)[-1] == _request("adopt")


_TWO_STORE_INVENTORY = _H("00 58 01 00 00 FF 02 02 07")


async def test_initialize_rereads_info_after_another_store_was_read(fake_transport, monkeypatch) -> None:
    blank = _reply("blank_info")
    fake = fake_transport(
        [_IDENT, *_sealed(_TWO_STORE_INVENTORY, blank, blank, _reply("absent_info"), blank, _reply("initialize"))]
    )
    async with _device(_ble(monkeypatch, fake)) as dev:
        _owner_session(dev)
        await dev.stores.discover()
        ref = (await dev.stores.info(7)).ref
        assert ref is not None
        prepared = await dev.stores.prepare_initialize(ref)
        await dev.stores.info(2)
        initialized = await dev.stores.confirm_initialize(prepared, confirmed=True)
        assert initialized == _INITIALIZED_REF
    assert _owner_commands(fake)[-3:] == [_request("absent_info"), _request("blank_info"), _request("initialize")]


@pytest.mark.parametrize("changed", ["binding", "state"])
async def test_initialize_refuses_when_reread_differs_from_prompt(fake_transport, monkeypatch, changed) -> None:
    blank = _reply("blank_info")
    reread = (
        blank[:-8] + _H("01 02 03 04 05 06 07 08")
        if changed == "binding"
        else blank[:6] + bytes([StoreState.FOREIGN]) + blank[7:]
    )
    fake = fake_transport([_IDENT, *_sealed(_TWO_STORE_INVENTORY, blank, blank, _reply("absent_info"), reread)])
    async with _device(_ble(monkeypatch, fake)) as dev:
        _owner_session(dev)
        await dev.stores.discover()
        ref = (await dev.stores.info(7)).ref
        assert ref is not None
        prepared = await dev.stores.prepare_initialize(ref)
        await dev.stores.info(2)
        with pytest.raises(ProtocolError, match="changed since the user saw it"):
            await dev.stores.confirm_initialize(prepared, confirmed=True)
        before = list(fake.written)
        with pytest.raises(ValueError, match="prompt is not current"):
            await dev.stores.confirm_initialize(prepared, confirmed=True)
        assert fake.written == before
    assert _owner_commands(fake)[-2:] == [_request("absent_info"), _request("blank_info")]


async def test_refused_initialize_is_not_retried(fake_transport, monkeypatch) -> None:
    blank = _reply("blank_info")
    refusal = _H(VECTORS["initialization_refusals"]["not_offered"])
    fake = fake_transport([_IDENT, *_sealed(_INVENTORY, blank, blank, refusal)])
    async with _device(_ble(monkeypatch, fake)) as dev:
        _owner_session(dev)
        await dev.stores.discover()
        ref = (await dev.stores.info(7)).ref
        assert ref is not None
        prepared = await dev.stores.prepare_initialize(ref)
        with pytest.raises(StoreRefusedError) as refused:
            await dev.stores.confirm_initialize(prepared, confirmed=True)
        assert refused.value.code == StoreErrorCode.CONFIRMATION
        before = list(fake.written)
        with pytest.raises(ValueError, match="prompt is not current"):
            await dev.stores.confirm_initialize(prepared, confirmed=True)
        assert fake.written == before
    assert _owner_commands(fake)[-1] == _request("initialize")
    assert _owner_commands(fake).count(_request("initialize")) == 1


async def test_old_session_reference_is_refused_after_rediscovery(fake_transport, monkeypatch) -> None:
    fake = fake_transport(
        [
            _IDENT,
            *_sealed(_INVENTORY, _reply("available_info")),
            _IDENT,
            *_sealed(_INVENTORY, _reply("initialized_info")),
        ]
    )
    async with _device(_ble(monkeypatch, fake)) as dev:
        _owner_session(dev)
        await dev.stores.discover()
        old_ref = (await dev.stores.info(7)).ref
        assert old_ref is not None
        _owner_session(dev)
        await dev.stores.discover()
        new_ref = (await dev.stores.info(7)).ref
        assert new_ref is not None and new_ref.id == old_ref.id and new_ref.binding != old_ref.binding
        before = list(fake.written)
        with pytest.raises(ProtocolError):
            await dev.stores.erase_all(old_ref)
        assert fake.written == before


async def test_clear_config_invalidates_directory_and_references_on_same_link(fake_transport, monkeypatch) -> None:
    fake = fake_transport([_IDENT, *_sealed(_INVENTORY, _reply("available_info"), _H("FF 40 00 00"), _H("00 45"))])
    async with _device(_ble(monkeypatch, fake)) as dev:
        _owner_session(dev)
        await dev.stores.discover()
        ref = (await dev.stores.info(7)).ref
        assert ref is not None
        await dev.clear_config()
        before = list(fake.written)
        with pytest.raises(StoreDiscoveryRequiredError, match="Discover qualified stores"):
            await dev.stores.erase_all(ref)
        assert fake.written == before
    assert _owner_commands(fake)[-2:] == [_H("00 40"), _H("00 45")]


async def test_tcp_cannot_supply_ble_owner_context(fake_transport, monkeypatch) -> None:
    fake = fake_transport([_IDENT, *_sealed(_INVENTORY, _reply("unadopted_info"), _FORBIDDEN)])
    async with _device(_tcp(monkeypatch, fake, tls=True, psk=bytes(16))) as dev:
        _owner_session(dev)
        await dev.stores.discover()
        ref = (await dev.stores.info(7)).ref
        assert ref is not None
        with pytest.raises(Sec2RequiredError):
            await dev.stores.adopt(ref, confirmed=True)
    assert _owner_commands(fake) == [_IDENT_REQUEST, _LIST, _request("unadopted_info"), _PROBE]


@pytest.mark.parametrize(
    ("tail", "error"),
    [
        pytest.param(_H("FF 58"), StoreNotSupportedError, id="unsupported"),
        pytest.param(_H("00 58 01 08 00 FF 01 FE"), ProtocolError, id="changed-capabilities"),
    ],
)
async def test_discovery_retires_link_if_second_page_invalidates_inventory(fake_transport, tail, error) -> None:
    fake = fake_transport([_IDENT, _reply("inventory_page"), tail])
    async with _device(fake) as dev:
        with pytest.raises(error):
            await dev.stores.discover()
        assert not fake.is_connected
    assert fake.written == [_IDENT_REQUEST, _LIST, _H("00 58 01 08 20")]


async def test_display_refuses_out_of_window_head_before_queuing(fake_transport, monkeypatch) -> None:
    member = _reply("slot_detail")
    head = member[:12] + _H("EE FC 01") + member[15:19] + b"\x03" + member[20:]
    info = _reply("available_info")
    fake = fake_transport([_IDENT, *_sealed(_INVENTORY, info, info, head)])
    async with _device(_ble(monkeypatch, fake)) as dev:
        _owner_session(dev)
        await dev.stores.discover()
        ref = (await dev.stores.info(7)).ref
        assert ref is not None
        with pytest.raises(ProtocolError, match="not eligible"):
            await dev.stores.display(ref, 238)
        assert fake.is_connected
    assert _owner_commands(fake) == [
        _IDENT_REQUEST,
        _LIST,
        _request("available_info"),
        _request("available_info"),
        _request("slot_detail")[:-1] + b"\xee",
    ]


async def test_legacy_absent_sd_never_redirects_to_raw(fake_transport) -> None:
    legacy = {key: _H(value) for key, value in VECTORS["legacy"].items()}
    fake = fake_transport(
        [legacy["absent_sd_info"]] * 3
        + [legacy[name] for name in ("absent_sd_list", "absent_sd_erase_all", "raw_info", "raw_after_sd_erase_attempt")]
    )
    async with _device(fake) as dev:
        info = await dev.flash_info()
        assert not info.mounted and info.backend == 1
        with pytest.raises(ProtocolError, match="not mounted"):
            await dev.flash_list()
        with pytest.raises(ProtocolError, match="not mounted"):
            await dev.flash_erase()
        assert fake.written == [legacy["info_request"]] * 3

        assert await dev.send_raw(legacy["list_request"]) == legacy["absent_sd_list"]
        assert await dev.send_raw(legacy["erase_all_request"]) == legacy["absent_sd_erase_all"]

        # The next pair of replies represents a separate sample with raw selected.
        slots = await dev.flash_list()
        assert [(slot.index, slot.digest) for slot in slots] == [(0, 0x10203040), (1, None)]
    assert fake.written[3:] == [
        legacy[name] for name in ("list_request", "erase_all_request", "info_request", "list_request")
    ]


async def test_qualified_unavailable_erase_does_not_fall_back_to_legacy(fake_transport, monkeypatch) -> None:
    info = _reply("available_info")
    refusal = _H(VECTORS["state_exchanges"]["temporarily_inaccessible_store"][2])
    fake = fake_transport([_IDENT, *_sealed(_INVENTORY, info, info, refusal)])
    async with _device(_ble(monkeypatch, fake)) as dev:
        _owner_session(dev)
        await dev.stores.discover()
        ref = (await dev.stores.info(7)).ref
        assert ref is not None
        with pytest.raises(StoreRefusedError) as error:
            await dev.stores.erase_all(ref)
        assert error.value.code is StoreErrorCode.UNAVAILABLE
        assert fake.is_connected
    assert _owner_commands(fake) == [
        _IDENT_REQUEST,
        _LIST,
        _request("available_info"),
        _request("available_info"),
        _request("erase_all"),
    ]


async def test_missing_qualified_capability_cannot_match_legacy_fallback_error(fake_transport, monkeypatch) -> None:
    inventory_without_capabilities = _H("00 58 01 00 00 FF 01 07")
    fake = fake_transport([_IDENT, *_sealed(inventory_without_capabilities)])
    async with _device(_ble(monkeypatch, fake)) as dev:
        _owner_session(dev)
        await dev.stores.discover()
        with pytest.raises(StoreNotSupportedError) as error:
            await dev.stores.configure_slideshow(SlideshowPreference(SlideshowMode.LEGACY))
        assert not isinstance(error.value, SlotStoreNotSupportedError)
    assert _owner_commands(fake) == [_IDENT_REQUEST, _LIST]


async def test_erase_all_timeout_accounts_for_full_raw_region(fake_transport, monkeypatch) -> None:
    info = _reply("available_info")
    info = info[:18] + (8 * 1024**2).to_bytes(4, "little") + info[22:]
    fake = fake_transport([_IDENT, *_sealed(_INVENTORY, info, info, _reply("erase_all"))])
    async with _device(_ble(monkeypatch, fake)) as dev:
        _owner_session(dev)
        await dev.stores.discover()
        ref = (await dev.stores.info(7)).ref
        assert ref is not None
        await dev.stores.erase_all(ref)
    assert _owner_commands(fake)[-1] == _request("erase_all")
    assert fake.timeouts[-1] == pytest.approx(839.2)


@pytest.mark.parametrize("result", ["detail", "out-of-range", "unsupported"])
async def test_indexed_detail_uses_current_info(fake_transport, result) -> None:
    info = _reply("available_info")
    refreshed = info
    if result == "out-of-range":
        refreshed = info[:9] + bytes([239]) + info[10:]
    elif result == "unsupported":
        refreshed = info[:7] + bytes([info[7] & ~int(StoreFlag.SLOT_DETAIL)]) + info[8:]
    detail = [_reply("slot_detail")] if result == "detail" else []
    fake = fake_transport([_IDENT, _INVENTORY, info, refreshed, *detail])
    async with _device(fake) as dev:
        await dev.stores.discover()
        with pytest.raises(ValueError, match="not present in the current directory"):
            await dev.stores.info(2)
        ref = (await dev.stores.info(7)).ref
        assert ref is not None
        if result == "detail":
            record = await dev.stores.slot_detail(ref, 239)
            assert (record.index, record.head, record.digest, record.fingerprint) == (239, 238, 0x10203040, 0x507090A0)
        elif result == "out-of-range":
            with pytest.raises(ValueError, match="outside store"):
                await dev.stores.slot_detail(ref, 239)
        else:
            with pytest.raises(ProtocolError, match="no SLOT_DETAIL capability"):
                await dev.stores.slot_detail(ref, 239)
    assert fake.written == [
        _IDENT_REQUEST,
        _LIST,
        _request("available_info"),
        _request("available_info"),
        *([_request("slot_detail")] if detail else []),
    ]


@pytest.mark.parametrize(
    ("operation", "state", "reason"),
    [
        pytest.param("erase", 0xFE, None, id="writing-uses-sentinel"),
        pytest.param("erase", 0xFF, "empty, reserved, or read-only", id="erase-free-slot"),
        pytest.param("erase", 0xFD, "unrecognized state", id="erase-unknown-state"),
        pytest.param("display", 0xFF, "no valid image to display", id="display-free-slot"),
        pytest.param("display", None, "no supported slot observation", id="no-slot-observation"),
    ],
)
async def test_ordinary_slot_guard_without_detail(fake_transport, monkeypatch, operation, state, reason) -> None:
    info = _reply("available_info")
    read_flags = StoreFlag.SLOT_DETAIL | (StoreFlag.SLOT_LIST if state is None else 0)
    info = info[:7] + bytes([info[7] & ~int(read_flags)]) + info[8:]
    ref_header = _reply("slot_list")[:12]
    page = [] if state is None else [ref_header + bytes([238, 1, 238, state]) + bytes(4)]
    ack = [_reply("erase")] if reason is None else []
    fake = fake_transport([_IDENT, *_sealed(_INVENTORY, info, info, *page, *ack)])
    async with _device(_ble(monkeypatch, fake)) as dev:
        _owner_session(dev)
        await dev.stores.discover()
        ref = (await dev.stores.info(7)).ref
        assert ref is not None
        if reason is None:
            await dev.stores.erase(ref, 238)
        else:
            with pytest.raises(ProtocolError, match=reason):
                await getattr(dev.stores, operation)(ref, 238)
    request = _request("erase")[:13] + _H("FE FF FF FF FF 00 00 00 00")
    assert _owner_commands(fake)[4:] == [
        *([ref_header + _H("EE 01")] if page else []),
        *([request] if ack else []),
    ]


async def test_reinspection_invalidates_prompt_when_medium_changes(fake_transport, monkeypatch) -> None:
    blank = _reply("blank_info")
    fake = fake_transport([_IDENT, *_sealed(_INVENTORY, blank, blank, _reply("initialized_info"))])
    async with _device(_ble(monkeypatch, fake)) as dev:
        _owner_session(dev)
        await dev.stores.discover()
        ref = (await dev.stores.info(7)).ref
        assert ref is not None
        prepared = await dev.stores.prepare_initialize(ref)
        assert (await dev.stores.info(7)).ref != ref
        before = list(fake.written)
        with pytest.raises(ValueError, match="prompt is not current"):
            await dev.stores.confirm_initialize(prepared, confirmed=True)
        assert fake.written == before


async def test_sealed_discovery_refuses_request_that_exceeds_att_budget(fake_transport, monkeypatch) -> None:
    fake = fake_transport([_IDENT])
    ble = _ble(monkeypatch, fake)
    ble._client.mtu_size = 23
    async with _device(ble) as dev:
        _owner_session(dev)
        with pytest.raises(ProtocolError, match="request requires .* link allows 20"):
            await dev.stores.discover()
        assert fake.is_connected
    assert fake.written == [_IDENT_REQUEST]


@pytest.mark.parametrize("erase", [False, True])
async def test_adopted_legacy_store_requires_owner_without_automatic_retry(fake_transport, erase):
    legacy = VECTORS["legacy"]
    operation = "adopted_erase_all_unowned" if erase else "adopted_preload_arm_unowned"
    request = "erase_all_request" if erase else "adopted_preload_arm_request"
    fake = fake_transport([_H(legacy["raw_info"]), _H(legacy[operation])])
    async with _device(fake) as dev:
        with pytest.raises(AuthenticationRequiredError):
            if erase:
                await dev.flash_erase()
            else:
                await dev.flash_preload(0)
    assert fake.written == [_H(legacy["info_request"]), _H(legacy[request])]


def _refreshing_peer(replies: dict[bytes, bytes], display: bytes):
    """Acknowledge ``display`` at once, then hold every reply for a 0.2 s refresh."""
    until = 0.0

    def peer(frame: bytes) -> tuple[float, bytes]:
        nonlocal until
        held = max(0.0, until - time.monotonic())
        if frame == display:
            until = time.monotonic() + 0.2
        return held, replies[frame]

    return peer


@pytest.mark.parametrize("ident", [None, _IDENT], ids=["unidentified", "identified"])
async def test_legacy_command_waits_for_the_refresh_after_display(ident) -> None:
    info, display, erase = _H("00 47"), _H("00 4B 00"), _H("00 49 00")
    replies = {info: _H("00 47 01 02 00 10 00 00 00 20 00 00"), display: display, erase: erase}
    async with _device(QueueLink(_refreshing_peer(replies | {_IDENT_REQUEST: _IDENT}, display))) as dev:
        dev.TIMEOUT_ACK = 0.05
        if ident is not None:
            await dev.read_ident()
        await dev.flash_display(0)
        await dev.flash_erase(0)


async def test_unidentified_store_refresh_survives_a_new_device_on_the_same_address() -> None:
    info, display, erase = _H("00 47"), _H("00 4B 00"), _H("00 49 00")
    peer = _refreshing_peer({info: _H(VECTORS["legacy"]["raw_info"]), display: display, erase: erase}, display)
    async with _device(QueueLink(peer)) as dev:
        await dev.flash_display(0)
    async with _device(QueueLink(peer)) as reconnected:
        reconnected.TIMEOUT_ACK = 0.05
        await reconnected.flash_erase(0)


async def test_unrelated_redraw_does_not_extend_an_unidentified_store_probe(fake_transport, monkeypatch) -> None:
    address = "AA:BB:CC:DD:EE:FF"
    redraw.mark_redrawing(address)
    fake = fake_transport()
    fake.mac_address = address

    async def silent(timeout: float) -> bytes:
        assert redraw.remaining(address) == 0
        raise OpenDisplayTimeoutError

    monkeypatch.setattr(fake, "read_response", silent)
    async with _device(fake) as dev:
        with pytest.raises(SlotStoreNotSupportedError):
            await dev.flash_info()


async def test_store_that_answered_before_is_not_reported_unsupported(fake_transport) -> None:
    fake = fake_transport([_H(VECTORS["legacy"]["raw_info"]), OpenDisplayTimeoutError])
    async with _device(fake) as dev:
        await dev.flash_info()
        with pytest.raises(OpenDisplayTimeoutError):
            await dev.flash_info()


async def test_store_command_waits_for_the_refresh_after_display() -> None:
    detail = _reply("slot_detail")
    head = detail[:12] + _H("EE FC 01") + detail[15:]
    exchanges = {_IDENT_REQUEST: _IDENT, _LIST: _INVENTORY, _PROBE: _H("FF 58 01 05")}
    exchanges |= {_request("available_info"): _reply("available_info")}

    until = 0.0

    def peer(frame: bytes) -> tuple[float, bytes]:
        nonlocal until
        held = max(0.0, until - time.monotonic())
        if frame in exchanges:
            return held, exchanges[frame]
        if frame[2] == 0x04:
            return held, head
        assert frame[2] == 0x09
        until = time.monotonic() + 0.2
        return held, _reply("display")

    async with _device(QueueLink(peer)) as dev:
        dev.TIMEOUT_ACK = 0.05
        await dev.stores.discover()
        ref = (await dev.stores.info(7)).ref
        await dev.stores.display(ref, 238)
        assert redraw.store_redrawing(*dev._redraw_keys())
        assert (await dev.stores.info(7)).ref == ref
        assert dev._conn.is_connected
