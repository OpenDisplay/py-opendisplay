"""WiFi settings (0x26): long passwords, and a password the display keeps to itself (protocol 4.2)."""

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

STORED = b"\x01" + bytes(28)


def _wifi(password: str, **kwargs: object) -> WifiConfig:
    return WifiConfig.from_strings(ssid="home", password=password, encryption_type=3, **kwargs)  # type: ignore[arg-type]


@pytest.mark.parametrize("length", [0, 1, 31, 32, 33, 61])
def test_a_password_of_up_to_61_bytes_survives_the_wire(length: int) -> None:
    password = "p" * min(length, 32) + "q" * max(length - 32, 0)
    data = _wifi(password).to_bytes()
    assert len(data) == 160
    assert data[32:64] == b"p" * min(length, 32) + bytes(32 - min(length, 32))
    assert data[131:160] == b"q" * max(length - 32, 0) + bytes(29 - max(length - 32, 0))
    wifi = WifiConfig.from_bytes(data)
    assert wifi == _wifi(password)
    assert wifi.password_text == password
    assert not wifi.password_stored


def test_text_that_does_not_fit_is_refused_and_not_cut() -> None:
    with pytest.raises(ValueError, match="WiFi password has 62 bytes; at most 61 fit"):
        _wifi("p" * 62)
    with pytest.raises(ValueError, match="WiFi name has 34 bytes; at most 32 fit"):
        WifiConfig.from_strings(ssid="ä" * 17, password="")
    with pytest.raises(ValueError, match="WiFi password has 62 bytes; at most 61 fit"):
        dataclasses.replace(_wifi(""), password=b"p" * 62)


def test_a_password_the_display_keeps_is_shown_as_stored() -> None:
    data = bytearray(_wifi("").to_bytes())
    data[131] = 1
    wifi = WifiConfig.from_bytes(bytes(data))
    assert wifi.password_stored
    assert wifi.password_text == ""
    # Only the display gives this sign: firmware below level 11 would store and return it.
    assert wifi.to_bytes() == _wifi("").to_bytes()
    typed = dataclasses.replace(wifi, password=b"new".ljust(32, b"\x00"))
    assert typed.password_text == "new" and not typed.password_stored
    assert typed.to_bytes() == _wifi("new").to_bytes()


def test_the_json_file_says_that_a_password_is_stored() -> None:
    config = _config(wifi_config=_wifi("", reserved=STORED))
    exported = config_to_json(config)
    fields = next(p["fields"] for p in exported["packets"] if p["id"] == "38")
    assert fields["password"] == "" and fields["password_stored"] == "1"
    assert config_from_json(exported).wifi_config == config.wifi_config
    plain = config_to_json(_config(wifi_config=_wifi("hunter2")))
    assert "password_stored" not in next(p["fields"] for p in plain["packets"] if p["id"] == "38")


def test_a_long_password_survives_json_and_a_config_blob() -> None:
    config = _config(wifi_config=_wifi("p" * 32 + "q" * 29))
    assert config_from_json(config_to_json(config)).wifi_config == config.wifi_config
    assert parse_config_response(serialize_config(config)).wifi_config == config.wifi_config


@pytest.mark.parametrize("known", [True, False], ids=["asked on connect", "not asked yet"])
@pytest.mark.parametrize(
    ("minor", "length", "refused"), [(None, 33, True), (10, 33, True), (10, 32, False), (11, 61, False)]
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
