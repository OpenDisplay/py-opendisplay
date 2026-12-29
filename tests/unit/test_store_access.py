"""Store changes without a SEC2 BLE session: the access probe, unclaimed BLE and plain LAN (protocol § 13.2)."""

from __future__ import annotations

import pytest
from test_device_slots import _sealed
from test_qualified_store_upload import _FRAME, _info, _qualified_detail, _start_ack
from test_qualified_stores import (
    _FORBIDDEN,
    _IDENT,
    _IDENT_REQUEST,
    _INVENTORY,
    _LIST,
    _PROBE,
    _ble,
    _device,
    _owner_commands,
    _owner_session,
    _reply,
    _request,
    _tcp,
)

from opendisplay import (
    AuthenticationRequiredError,
    ClaimModeError,
    InvalidResponseError,
    OpenDisplayTimeoutError,
    ProtocolError,
    Sec2RequiredError,
    SlideshowMode,
    SlideshowPreference,
    StoreDiscoveryRequiredError,
    StoreRefusedError,
)
from opendisplay.models.stores import StoreFlag
from opendisplay.sec2.errors import ClaimQuarantinedError

_H = bytes.fromhex
_MALFORMED = _H("FF 58 01 05")
_UNSUPPORTED = _H("FF 58 02 05")
_QUARANTINED = _H("FF 58 FB")
_AVAILABLE = _reply("available_info")
_CONFIG = _H("00 58 10 00 00")


async def _ref(dev, store_id: int = 7):
    await dev.stores.discover()
    ref = (await dev.stores.info(store_id)).ref
    assert ref is not None
    return ref


@pytest.mark.parametrize(
    ("answer", "error", "keeps_link"),
    [
        pytest.param(_FORBIDDEN, Sec2RequiredError, True, id="forbidden"),
        pytest.param(_H("00 58 FE"), AuthenticationRequiredError, True, id="session-required"),
        pytest.param(_H("FF 58 FD"), ClaimModeError, True, id="claim-mode"),
        pytest.param(_QUARANTINED, ClaimQuarantinedError, True, id="quarantined"),
        pytest.param(_H("FF 58 07 05"), StoreRefusedError, True, id="other-refusal"),
        pytest.param(_H("00 58 05"), InvalidResponseError, False, id="acknowledged"),
        pytest.param(_H("FF 58 01 08"), InvalidResponseError, False, id="other-subcommand"),
        pytest.param(_H("FF 58"), InvalidResponseError, False, id="unknown-opcode"),
        pytest.param(OpenDisplayTimeoutError, OpenDisplayTimeoutError, False, id="timeout"),
    ],
)
async def test_no_change_is_sent_unless_the_probe_is_authorized(
    fake_transport, monkeypatch, answer, error, keeps_link
) -> None:
    # INFO offers ERASE_ALL, which does not authorize anything by itself.
    fake = fake_transport([_IDENT, _INVENTORY, _AVAILABLE, answer])
    async with _device(_ble(monkeypatch, fake)) as dev:
        ref = await _ref(dev)
        with pytest.raises(error):
            await dev.stores.erase_all(ref)
        assert fake.is_connected is keeps_link
    assert fake.written == [_IDENT_REQUEST, _LIST, _request("available_info"), _PROBE]


async def test_changes_need_discovery_before_the_probe(fake_transport, monkeypatch) -> None:
    fake = fake_transport()
    async with _device(_tcp(monkeypatch, fake)) as dev:
        with pytest.raises(StoreDiscoveryRequiredError):
            await dev.stores.configure_slideshow(SlideshowPreference(SlideshowMode.LEGACY))
    assert not fake.written


async def _initialize(dev, ref) -> None:
    await dev.stores.confirm_initialize(await dev.stores.prepare_initialize(ref), confirmed=True)


_HEAD = _reply("slot_detail")[:12] + _H("EE FC 01") + _reply("slot_detail")[15:]
_OPERATIONS = {
    "adopt": (_reply("unadopted_info"), [], lambda dev, ref: dev.stores.adopt(ref, confirmed=True)),
    "initialize": (_reply("blank_info"), [], _initialize),
    "display": (_AVAILABLE, [_HEAD], lambda dev, ref: dev.stores.display(ref, 238)),
    "erase": (_AVAILABLE, [_HEAD], lambda dev, ref: dev.stores.erase(ref, 238)),
    "erase_all": (_AVAILABLE, [], lambda dev, ref: dev.stores.erase_all(ref)),
}


@pytest.mark.parametrize(("link", "answer"), [(_ble, _MALFORMED), (_tcp, _MALFORMED), (_tcp, _UNSUPPORTED)])
@pytest.mark.parametrize("operation", _OPERATIONS)
async def test_unclaimed_display_accepts_changes_in_plaintext(
    fake_transport, monkeypatch, operation, link, answer
) -> None:
    info, extra, run = _OPERATIONS[operation]
    fake = fake_transport([_IDENT, _INVENTORY, info, answer, info, *extra, _reply(operation)])
    async with _device(link(monkeypatch, fake)) as dev:
        await run(dev, await _ref(dev))
    assert fake.written[3] == _PROBE
    assert fake.written[-1] == _request(operation)
    assert len(fake.written) == 6 + len(extra)


@pytest.mark.parametrize("link", [_ble, _tcp])
async def test_unclaimed_display_accepts_a_slideshow_in_plaintext(fake_transport, monkeypatch, link) -> None:
    fake = fake_transport([_IDENT, _H("00 58 01 08 00 FF 01 07"), _MALFORMED, _CONFIG])
    async with _device(link(monkeypatch, fake)) as dev:
        await dev.stores.discover()
        await dev.stores.configure_slideshow(SlideshowPreference(SlideshowMode.LEGACY))
    assert fake.written == [_IDENT_REQUEST, _LIST, _PROBE, _CONFIG]


@pytest.mark.parametrize(("link", "pipe"), [(_ble, False), (_ble, True), (_tcp, False)])
async def test_unclaimed_display_accepts_uploads_in_plaintext(fake_transport, monkeypatch, link, pipe) -> None:
    info = _info()
    if pipe:
        transfer = [_start_ack(_H("00 80"), _H("01 04 08 f4 00 01")), _H("00 81 00 00 00 00 00"), _H("00 82")]
    else:
        transfer = [_start_ack(_H("00 70")), _H("00 71"), _H("00 72")]
    fake = fake_transport(
        [_IDENT, _H("00 58 01 00 00 ff 01 02"), info, _MALFORMED, info, _qualified_detail(1), *transfer, _H("00 73")]
    )
    async with _device(link(monkeypatch, fake)) as dev:
        await dev.stores.write(await _ref(dev, 2), 1, _FRAME, pipe=pipe)
    assert fake.written[3] == _PROBE
    sent = [frame[:2] for frame in fake.written[7:]]
    assert sent == ([_H("00 81")] if pipe else [_H("00 71"), _H("00 72")])


async def test_lan_never_uses_pipe(fake_transport, monkeypatch) -> None:
    info = _info(flags=StoreFlag.ADOPTED | StoreFlag.SLOT_DETAIL | StoreFlag.WRITE_DIRECT)
    fake = fake_transport([_IDENT, _H("00 58 01 00 00 ff 01 02"), info, _MALFORMED, info])
    async with _device(_tcp(monkeypatch, fake)) as dev:
        with pytest.raises(ProtocolError, match="no WRITE_PIPE"):
            await dev.stores.write(await _ref(dev, 2), 1, _FRAME, pipe=True)
    assert fake.written[-1] == _H("00 58 02 02")


async def test_probe_runs_once_per_connection(fake_transport, monkeypatch) -> None:
    change = [_AVAILABLE, _reply("erase_all")]
    fake = fake_transport(2 * [_IDENT, _INVENTORY, _AVAILABLE, _MALFORMED, *change, *change])
    dev = _device(_ble(monkeypatch, fake))
    for connections in (1, 2):
        async with dev:
            ref = await _ref(dev)
            await dev.stores.erase_all(ref)
            await dev.stores.erase_all(ref)
        assert fake.written.count(_PROBE) == connections


async def test_claim_ends_references_and_the_owner_session_needs_no_probe(fake_transport, monkeypatch) -> None:
    plain = [_IDENT, _INVENTORY, _AVAILABLE, _MALFORMED, _AVAILABLE, _reply("erase_all")]
    fake = fake_transport([*plain, _IDENT, *_sealed(_INVENTORY, _AVAILABLE, _AVAILABLE, _reply("erase_all"))])
    async with _device(_ble(monkeypatch, fake)) as dev:
        ref = await _ref(dev)
        await dev.stores.erase_all(ref)
        _owner_session(dev)
        with pytest.raises(StoreDiscoveryRequiredError):
            await dev.stores.erase_all(ref)
        assert len(fake.written) == len(plain)
        new_ref = await _ref(dev)
        with pytest.raises(ProtocolError, match="from this device and session"):
            await dev.stores.erase_all(ref)
        await dev.stores.erase_all(new_ref)
    fake.written = fake.written[len(plain) :]
    info = _request("available_info")
    assert _owner_commands(fake) == [_IDENT_REQUEST, _LIST, info, info, _request("erase_all")]


async def test_access_is_asked_again_when_the_session_changes(fake_transport, monkeypatch) -> None:
    plain = [_IDENT, _INVENTORY, _AVAILABLE, _MALFORMED, _AVAILABLE, _reply("erase_all")]
    fake = fake_transport([*plain, _IDENT, *_sealed(_INVENTORY, _AVAILABLE, _FORBIDDEN)])
    async with _device(_tcp(monkeypatch, fake)) as dev:
        await dev.stores.erase_all(await _ref(dev))
        _owner_session(dev)
        with pytest.raises(Sec2RequiredError):
            await dev.stores.erase_all(await _ref(dev))


async def test_quarantine_refuses_a_change_and_keeps_the_link(fake_transport, monkeypatch) -> None:
    fake = fake_transport([_IDENT, _INVENTORY, _AVAILABLE, _MALFORMED, _AVAILABLE, _QUARANTINED])
    async with _device(_ble(monkeypatch, fake)) as dev:
        with pytest.raises(ClaimQuarantinedError, match="power-cycle"):
            await dev.stores.erase_all(await _ref(dev))
        assert fake.is_connected


async def test_initialization_prompt_names_a_lan_display_by_host(fake_transport, monkeypatch) -> None:
    blank = _reply("blank_info")
    fake = fake_transport([_IDENT, _INVENTORY, blank, _MALFORMED, blank])
    async with _device(_tcp(monkeypatch, fake)) as dev:
        prepared = await dev.stores.prepare_initialize(await _ref(dev))
    assert "on device 192.0.2.7?" in prepared.prompt
