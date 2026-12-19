"""LAN TLS as the owner of a claimed display: which pre-shared key connect() uses, and store changes over it."""

from __future__ import annotations

import asyncio
import json
import ssl
from pathlib import Path

import pytest
from cryptography.hazmat.primitives.ciphers.algorithms import AES
from cryptography.hazmat.primitives.cmac import CMAC
from refdevice import FW_3_0_2, RefDevice

import opendisplay
from opendisplay import DeviceKey, LegacyKey, OpenDisplayConnectionError, Sec2RequiredError
from opendisplay.device import facade
from opendisplay.sec2.errors import Sec2Error, Sec2KeyRequiredError
from opendisplay.sec2.keystore import JsonFileKeyStore, MemoryKeyStore, owner_slot

_H = bytes.fromhex
_DATA = Path(__file__).parents[1]
_VECTOR = json.loads((_DATA.parent / "fixtures" / "sec2_vectors.json").read_text())["V2_key_hierarchy"][0]
_KEY, _UID, _K_LAN = (_H(_VECTOR[name]) for name in ("k_dev", "uid", "k_lan"))
_OTHER_KEY = bytes(range(16))
_MDNS_MAC = "aa:bb:cc:dd:ee:ff"
_STORES = json.loads((_DATA / "data" / "store_vectors.json").read_text())["exchanges"]

_cmac = CMAC(AES(_KEY))
_cmac.update(b"opendisplay-tls-psk")
_PSK_2X = _cmac.finalize()


class _StopTransport(facade.TcpTransport):
    """Records the key it was given and refuses to connect."""

    psk: bytes | None = None

    async def connect(self) -> None:
        type(self).psk = self._psk
        raise OpenDisplayConnectionError("stop before any I/O")


async def _psk(monkeypatch, **kwargs) -> bytes | None:
    monkeypatch.setattr(facade, "TcpTransport", _StopTransport)
    with pytest.raises(OpenDisplayConnectionError, match="stop"):
        async with opendisplay.connect(host="192.0.2.7", port=2447, tls=True, **kwargs):
            pass
    return _StopTransport.psk


def _store(index: str, *, uid: bytes | None = _UID, kind=MemoryKeyStore, path=None):
    store = kind(path) if path is not None else kind()
    store.promote(index, _KEY, uid=uid)
    return store


@pytest.mark.parametrize(
    ("options", "expected"),
    [
        pytest.param({"encryption_key": DeviceKey(_KEY), "uid": _UID}, _K_LAN, id="device-key"),
        pytest.param({"encryption_key": _KEY, "uid": _UID}, _K_LAN, id="plain-key-with-uid"),
        pytest.param({"encryption_key": _KEY}, _PSK_2X, id="plain-key-is-2x"),
        pytest.param({"encryption_key": LegacyKey(_KEY)}, _PSK_2X, id="legacy-key"),
        pytest.param({"encryption_key": LegacyKey(_KEY), "uid": _UID}, _PSK_2X, id="legacy-key-ignores-uid"),
        pytest.param({"encryption_key": DeviceKey(_KEY), "psk": b"given"}, b"given", id="explicit-psk"),
        pytest.param({"psk": b"given"}, b"given", id="only-psk"),
    ],
)
async def test_key_selects_the_psk(monkeypatch, options, expected) -> None:
    assert await _psk(monkeypatch, **options) == expected


async def test_plain_key_stays_2x_when_the_store_does_not_know_the_display(monkeypatch) -> None:
    assert await _psk(monkeypatch, encryption_key=_KEY, key_store=MemoryKeyStore(), mac=_MDNS_MAC) == _PSK_2X


@pytest.mark.parametrize("address", [_MDNS_MAC, _MDNS_MAC.upper()])
@pytest.mark.parametrize("credential", [None, DeviceKey(_KEY), _KEY], ids=["stored", "device-key", "plain-key"])
async def test_stored_record_is_found_by_address(monkeypatch, address, credential) -> None:
    psk = await _psk(monkeypatch, encryption_key=credential, key_store=_store(address), mac=_MDNS_MAC)
    assert psk == _K_LAN


@pytest.mark.parametrize("index", [owner_slot(_UID), "OD4064C9"])
async def test_stored_record_is_found_by_uid(monkeypatch, tmp_path, index) -> None:
    store = _store(index, kind=JsonFileKeyStore, path=tmp_path / "keys.json")
    assert await _psk(monkeypatch, key_store=store, uid=_UID) == _K_LAN


async def test_uid_completes_a_record_without_one(monkeypatch) -> None:
    store = _store(_MDNS_MAC, uid=None)
    assert await _psk(monkeypatch, key_store=store, mac=_MDNS_MAC, uid=_UID) == _K_LAN


async def test_verified_owner_key_wins_over_an_older_record_for_the_address(monkeypatch) -> None:
    store = _store(owner_slot(_UID))
    store.promote(_MDNS_MAC, _OTHER_KEY, uid=_UID)
    assert await _psk(monkeypatch, key_store=store, mac=_MDNS_MAC, uid=_UID) == _K_LAN


@pytest.mark.parametrize(
    ("options", "error", "match"),
    [
        pytest.param({}, Sec2Error, "Pass uid=", id="nothing"),
        pytest.param({"encryption_key": DeviceKey(_KEY)}, Sec2Error, "Pass uid=", id="device-key-only"),
        pytest.param({"key_store": _store(owner_slot(_UID))}, Sec2Error, "Pass uid=", id="store-only"),
        pytest.param({"key_store": _store("other"), "mac": _MDNS_MAC}, Sec2Error, "Pass uid=", id="unknown-address"),
        pytest.param({"uid": _UID}, Sec2KeyRequiredError, "no key", id="uid-only"),
        pytest.param(
            {"uid": _UID, "key_store": _store("other", uid=None)}, Sec2KeyRequiredError, "no key", id="no-key"
        ),
        pytest.param(
            {"uid": bytes(8), "key_store": _store(_MDNS_MAC), "mac": _MDNS_MAC}, Sec2Error, "not the UID", id="mismatch"
        ),
        pytest.param(
            {"uid": bytes(8), "encryption_key": DeviceKey(_KEY), "key_store": _store(_MDNS_MAC), "mac": _MDNS_MAC},
            Sec2Error,
            "not the UID",
            id="mismatch-with-a-given-key",
        ),
        pytest.param({"uid": bytes(7), "encryption_key": DeviceKey(_KEY)}, ValueError, "uid must be", id="short-uid"),
    ],
)
def test_missing_or_contradicting_identity_fails_before_connecting(options, error, match) -> None:
    with pytest.raises(error, match=match):
        opendisplay.connect(host="192.0.2.7", tls=True, **options)


_PROBE = _H("00 58 05")
_ERASE_ALL = _H(_STORES["erase_all"]["request"])
_REPLIES = {
    _H("00 43"): FW_3_0_2,
    _H("00 46"): _H("00 46 0A 03 00"),
    _H("00 54"): RefDevice(uid=_UID, k_dev=_KEY).status_frame(),
    _H("00 40"): _H("FF 40 00 00"),
    _H("00 58 01 00 20"): _H("00 58 01 00 00 FF 01 07"),
    _H(_STORES["available_info"]["request"]): _H(_STORES["available_info"]["reply"]),
    _ERASE_ALL: _H(_STORES["erase_all"]["reply"]),
}


async def _claimed_display(probe_reply: bytes, received: list[bytes]) -> asyncio.Server:
    """A loopback claimed display that serves framed commands over ECDHE-PSK, as the firmware does."""
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.maximum_version = ssl.TLSVersion.TLSv1_2
    context.set_ciphers("ECDHE-PSK-AES128-CBC-SHA256")
    context.set_psk_server_callback(lambda identity: _K_LAN if identity == "opendisplay" else b"")

    async def serve(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            while header := await reader.read(2):
                received.append(await reader.readexactly(int.from_bytes(header, "little")))
                reply = probe_reply if received[-1] == _PROBE else _REPLIES[received[-1]]
                writer.write(len(reply).to_bytes(2, "little") + reply)
        finally:
            writer.close()

    return await asyncio.start_server(serve, "127.0.0.1", 0, ssl=context)


def _has_firmware_cipher() -> bool:
    try:
        ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER).set_ciphers("ECDHE-PSK-AES128-CBC-SHA256")
    except ssl.SSLError:
        return False
    return ssl.HAS_PSK


@pytest.mark.skipif(not _has_firmware_cipher(), reason="OpenSSL build lacks the firmware's PSK ciphersuite")
@pytest.mark.parametrize("accepted", [True, False])
async def test_owner_changes_stores_over_tls(caplog, accepted) -> None:
    received: list[bytes] = []
    server = await _claimed_display(_H("FF 58 01 05") if accepted else _H("FF 58 06 05"), received)
    port = server.sockets[0].getsockname()[1]
    async with server:
        async with opendisplay.connect(
            host="127.0.0.1", port=port, tls=True, key_store=_store(_MDNS_MAC), mac=_MDNS_MAC
        ) as dev:
            assert not dev.security.sec2_session_open
            await dev.stores.discover()
            ref = (await dev.stores.info(7)).ref
            assert ref is not None
            if accepted:
                await dev.stores.erase_all(ref)
            else:
                with pytest.raises(Sec2RequiredError) as refused:
                    await dev.stores.erase_all(ref)
                assert "unclaimed" not in str(refused.value)
    assert received.count(_PROBE) == 1
    assert (received[-1] == _ERASE_ALL) is accepted
    assert not caplog.records


@pytest.mark.skipif(not _has_firmware_cipher(), reason="OpenSSL build lacks the firmware's PSK ciphersuite")
async def test_wrong_device_key_fails_the_handshake() -> None:
    received: list[bytes] = []
    server = await _claimed_display(b"", received)
    async with server:
        with pytest.raises(OpenDisplayConnectionError):
            async with opendisplay.connect(
                host="127.0.0.1",
                port=server.sockets[0].getsockname()[1],
                tls=True,
                encryption_key=DeviceKey(_OTHER_KEY),
                uid=_UID,
            ):
                pass
    assert not received


async def test_claimed_display_on_plain_lan_points_to_tls(monkeypatch, caplog) -> None:
    class Plain(RefDevice, facade.TcpTransport):
        tls = False

    device = Plain(uid=_UID, k_dev=_KEY)
    with pytest.raises(opendisplay.AuthenticationRequiredError):
        async with opendisplay.connect(transport=device):
            pass
    assert "tls=True" in caplog.text


class _Lan(RefDevice, facade.TcpTransport):
    """The reference display on LAN, where TLS takes the place of a session on a claimed display."""

    def __init__(self, *, tls: bool, major: int = 3, **kwargs) -> None:
        super().__init__(uid=_UID, **kwargs)
        self.tls, self.major = tls, major

    async def write_command(self, data: bytes, response: bool = True, drain_stale: bool = True) -> None:
        if data[:2] == _H("00 43"):
            self.written.append(data)
            self._queue.append(FW_3_0_2[:2] + bytes([self.major]) + FW_3_0_2[3:])
        elif self.tls and data[:2] == _H("00 40"):
            self.written.append(data)
            self._reply_plain(0x40, data[2:])
        else:
            await super().write_command(data, response, drain_stale)


@pytest.mark.parametrize(
    ("device", "owner", "lan"),
    [
        pytest.param(RefDevice(uid=_UID, k_dev=_KEY), True, False, id="claimed-bluetooth"),
        pytest.param(RefDevice(uid=_UID), False, False, id="unclaimed-bluetooth"),
        pytest.param(_Lan(tls=True, k_dev=_KEY), True, True, id="claimed-tls"),
        pytest.param(_Lan(tls=False), False, True, id="unclaimed-lan"),
        pytest.param(_Lan(tls=True), False, True, id="unclaimed-tls"),
        pytest.param(_Lan(tls=True, major=2), False, True, id="2x-tls"),
    ],
)
async def test_owner_connection(device, owner, lan) -> None:
    async with opendisplay.connect(transport=device, encryption_key=DeviceKey(_KEY)) as dev:
        assert (dev.security.connected_as_owner, dev.security.over_lan) == (owner, lan)
        assert dev.security.sec2_session_open == (owner and not lan)


async def test_claimed_state_reported_on_plain_lan_is_not_an_owner_connection() -> None:
    connection = opendisplay.connect(transport=_Lan(tls=False, k_dev=_KEY), encryption_key=DeviceKey(_KEY))
    with pytest.raises(opendisplay.AuthenticationRequiredError):
        async with connection:
            pass
    assert connection.security.status is not None and not connection.security.connected_as_owner


@pytest.mark.parametrize("key_store", [None, _store(owner_slot(_UID))], ids=["key-only", "store"])
@pytest.mark.parametrize("operation", ["rotate_key", "unclaim"])
async def test_key_changes_over_tls_point_to_bluetooth(operation, key_store) -> None:
    device = _Lan(tls=True, k_dev=_KEY)
    async with opendisplay.connect(transport=device, encryption_key=DeviceKey(_KEY), key_store=key_store) as dev:
        sent = len(device.written)
        with pytest.raises(Sec2Error, match="over Bluetooth only"):
            await getattr(dev.security, operation)()
        assert len(device.written) == sent
