"""WiFi settings (0x26): passwords of up to 61 bytes (protocol 4.2), and text that does not fit."""

from __future__ import annotations

import dataclasses
import types

import pytest
from test_profile import FW3, IDENT_NEEDS_MIGRATION, _config

from opendisplay import OpenDisplayDevice
from opendisplay.exceptions import IdentNotSupportedError, NotPermittedError
from opendisplay.models.config import WifiConfig
from opendisplay.models.config_json import config_from_json, config_to_json
from opendisplay.models.ident import DeviceIdent
from opendisplay.protocol.config_parser import parse_config_response
from opendisplay.protocol.config_serializer import serialize_config

LONG = "p" * 32 + "q" * 29


def _wifi(password: str) -> WifiConfig:
    return WifiConfig.from_strings(ssid="home", password=password, encryption_type=3)


@pytest.mark.parametrize("length", [0, 1, 31, 32, 33, 61])
def test_a_password_of_up_to_61_bytes_survives_the_wire(length: int) -> None:
    password = LONG[:length]
    data = _wifi(password).to_bytes()
    assert len(data) == 160
    assert data[32:64] == password[:32].encode().ljust(32, b"\x00")
    assert data[131:160] == password[32:].encode().ljust(29, b"\x00")
    wifi = WifiConfig.from_bytes(data)
    assert wifi == _wifi(password)
    assert wifi.password_text == password


def test_password_ext_counts_only_behind_a_password_that_fills_all_32_bytes() -> None:
    data = bytearray(_wifi("p" * 31).to_bytes())
    data[131:160] = b"q" * 29
    wifi = WifiConfig.from_bytes(bytes(data))
    assert wifi.password == b"p" * 31 + b"\x00"
    # Nor does it become the end of a password that is set afterwards.
    assert dataclasses.replace(wifi, password=b"n" * 32).to_bytes() == _wifi("n" * 32).to_bytes()


def test_text_that_does_not_fit_is_refused_and_not_cut() -> None:
    with pytest.raises(ValueError, match="WiFi password has 62 bytes; at most 61 fit"):
        _wifi(LONG + "q")
    with pytest.raises(ValueError, match="WiFi name has 34 bytes; at most 32 fit"):
        WifiConfig.from_strings(ssid="ä" * 17, password="")


@pytest.mark.parametrize(("field", "name", "size"), [("ssid", "name", 32), ("password", "password", 61)])
def test_bytes_that_do_not_fit_are_refused_and_not_cut(field: str, name: str, size: int) -> None:
    message = f"WiFi {name} has {size + 1} bytes; at most {size} fit"
    with pytest.raises(ValueError, match=message):
        dataclasses.replace(_wifi(""), **{field: b"x" * (size + 1)})
    wifi = _wifi("")
    setattr(wifi, field, b"x" * (size + 1))
    with pytest.raises(ValueError, match=message):
        wifi.to_bytes()
    setattr(wifi, field, b"x" * size + bytes(3))  # zeros at the end are no part of it
    assert getattr(WifiConfig.from_bytes(wifi.to_bytes()), field) == b"x" * size


def test_a_long_password_survives_json_and_a_change_of_another_setting() -> None:
    config = _config(wifi_config=_wifi(LONG))
    exported = config_to_json(config)
    assert next(p["fields"]["password"] for p in exported["packets"] if p["id"] == "38") == LONG
    assert config_from_json(exported).wifi_config == config.wifi_config

    read = parse_config_response(serialize_config(config))
    assert read.wifi_config is not None
    read.wifi_config.server_port = 1234
    written = parse_config_response(serialize_config(read)).wifi_config
    assert written == dataclasses.replace(_wifi(LONG), server_port=1234)


@pytest.mark.parametrize("known", [True, False], ids=["asked on connect", "not asked yet"])
@pytest.mark.parametrize(
    ("minor", "length", "refused"),
    [(None, 33, True), (10, 33, True), (10, 32, False), (11, 61, False), (12, 61, False)],
)
async def test_a_long_password_is_only_written_to_firmware_that_reads_it(
    monkeypatch: pytest.MonkeyPatch, minor: int | None, length: int, refused: bool, known: bool
) -> None:
    device = OpenDisplayDevice(mac_address="AA:BB:CC:DD:EE:FF")
    device._fw_version = FW3
    ident = None if minor is None else dataclasses.replace(IDENT_NEEDS_MIGRATION, proto_minor=minor)
    device._ident = ident if known else None
    sent: list[bytes] = []

    async def read_ident() -> DeviceIdent:
        if ident is None:
            raise IdentNotSupportedError(timed_out=True)
        return ident

    monkeypatch.setattr(device, "read_ident", read_ident)

    async def write(data: bytes) -> None:
        sent.append(data)
        raise RuntimeError("sent")

    monkeypatch.setattr(OpenDisplayDevice, "_channel", types.SimpleNamespace(write=write))
    config = _config(wifi_config=_wifi("p" * length))
    if refused:
        with pytest.raises(NotPermittedError, match="at most 32 bytes"):
            await device.write_config(config)
        assert not sent
    else:
        with pytest.raises(RuntimeError, match="sent"):
            await device.write_config(config)
