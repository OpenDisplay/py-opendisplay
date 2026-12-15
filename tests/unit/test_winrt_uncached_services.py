"""Every BleakClient the library creates skips WinRT's cached GATT services on Windows.

With WinRT's cache, a connect can return before the link is usable: the notify
subscription that follows is cancelled (``BleakError("disconnected")``), and a connect
that times out can leave a link Windows keeps up but nobody owns. Other platforms must
not be handed the option.
"""

from __future__ import annotations

import sys
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import bleak_retry_connector
import pytest
from bleak.backends.device import BLEDevice
from bleak_retry_connector import BleakClientWithServiceCache

from opendisplay.firmware import smp
from opendisplay.transport import connection as conn_mod
from opendisplay.transport.connection import BLEConnection, bleak_client_kwargs

UNCACHED = {"winrt": {"use_cached_services": False}}
OTHER_PLATFORMS = ["linux", "darwin"]


def _device() -> BLEDevice:
    return BLEDevice("AA:BB:CC:DD:EE:FF", "OD-test", {"path": "/org/bluez/hci0/dev_AA_BB_CC_DD_EE_FF"})


def test_windows_asks_for_uncached_services(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sys, "platform", "win32")
    assert bleak_client_kwargs() == UNCACHED


@pytest.mark.parametrize("platform", OTHER_PLATFORMS)
def test_other_platforms_get_no_extra_options(monkeypatch: pytest.MonkeyPatch, platform: str) -> None:
    monkeypatch.setattr(sys, "platform", platform)
    assert not bleak_client_kwargs()


def test_each_call_returns_a_fresh_dict(monkeypatch: pytest.MonkeyPatch) -> None:
    """A caller mutating the options must not change them for the next connection."""
    monkeypatch.setattr(sys, "platform", "win32")
    first = bleak_client_kwargs()
    first["winrt"]["use_cached_services"] = True
    assert bleak_client_kwargs() == UNCACHED


def test_the_installed_bleak_client_accepts_the_option() -> None:
    """The option is a real BleakClient argument that this platform's backend tolerates."""
    client = BleakClientWithServiceCache(_device(), **UNCACHED)  # type: ignore[arg-type]
    assert client is not None


async def test_establish_connection_forwards_the_option_to_the_client() -> None:
    """bleak-retry-connector hands extra keyword arguments to the client class it builds."""
    made: list[dict[str, Any]] = []

    class _Recorder:
        def __init__(self, _device: BLEDevice, **kwargs: Any) -> None:
            made.append(kwargs)
            self.is_connected = True

        async def connect(self, **_kwargs: Any) -> None:
            return None

    with patch.object(bleak_retry_connector, "get_connected_devices", AsyncMock(return_value=[])):
        await bleak_retry_connector.establish_connection(
            _Recorder,  # type: ignore[type-var]
            _device(),
            "OD-test",
            max_attempts=1,
            **UNCACHED,
        )

    assert made[0]["winrt"] == {"use_cached_services": False}


def _connect_kwargs(est: AsyncMock) -> dict[str, Any]:
    assert est.await_args is not None
    return dict(est.await_args.kwargs)


@pytest.mark.parametrize("use_services_cache", [True, False])
async def test_ble_connection_skips_the_winrt_cache_on_windows(
    monkeypatch: pytest.MonkeyPatch, use_services_cache: bool
) -> None:
    monkeypatch.setattr(sys, "platform", "win32")
    conn = BLEConnection("AA:BB:CC:DD:EE:FF", ble_device=_device(), use_services_cache=use_services_cache)
    conn._setup_notifications = AsyncMock()  # type: ignore[method-assign]
    with patch.object(conn_mod, "establish_connection", new=AsyncMock(return_value=MagicMock())) as est:
        await conn.connect()

    kwargs = _connect_kwargs(est)
    assert kwargs["winrt"] == {"use_cached_services": False}
    assert kwargs["use_services_cache"] is use_services_cache  # bleak-retry-connector's own cache is separate


@pytest.mark.parametrize("platform", OTHER_PLATFORMS)
async def test_ble_connection_passes_no_winrt_option_elsewhere(monkeypatch: pytest.MonkeyPatch, platform: str) -> None:
    monkeypatch.setattr(sys, "platform", platform)
    conn = BLEConnection("AA:BB:CC:DD:EE:FF", ble_device=_device())
    conn._setup_notifications = AsyncMock()  # type: ignore[method-assign]
    with patch.object(conn_mod, "establish_connection", new=AsyncMock(return_value=MagicMock())) as est:
        await conn.connect()

    assert "winrt" not in _connect_kwargs(est)


@pytest.mark.parametrize(("platform", "expected"), [("win32", UNCACHED["winrt"]), ("linux", None)])
async def test_smp_link_follows_the_platform(
    monkeypatch: pytest.MonkeyPatch, platform: str, expected: dict[str, bool] | None
) -> None:
    monkeypatch.setattr(sys, "platform", platform)
    est = AsyncMock(return_value=MagicMock())
    monkeypatch.setattr(bleak_retry_connector, "establish_connection", est)

    await smp.SmpClient(_device())._link()  # pylint: disable=protected-access

    assert _connect_kwargs(est).get("winrt") == expected


@pytest.mark.parametrize(("platform", "expected"), [("win32", UNCACHED["winrt"]), ("linux", None)])
async def test_nrf_dfu_link_follows_the_platform(
    monkeypatch: pytest.MonkeyPatch, platform: str, expected: dict[str, bool] | None
) -> None:
    from opendisplay.ota import perform_nrf_dfu  # pylint: disable=import-outside-toplevel

    monkeypatch.setattr(sys, "platform", platform)
    client = AsyncMock()
    svc = MagicMock()
    svc.uuid = "00001530-1212-efde-1523-785feabcd123"
    client.services = [svc]
    dfu = AsyncMock()
    dfu.read_version = AsyncMock(return_value=(0, 8))
    with (
        patch("bleak_retry_connector.establish_connection", new=AsyncMock(return_value=client)) as est,
        patch("nrf_ota.dfu.LegacyDFU", return_value=dfu),
        patch("nrf_ota._zip._parse_zip_bytes", return_value=MagicMock(firmware=b"x" * 40, init_packet=b"i")),
    ):
        await perform_nrf_dfu(b"zip", _device())

    assert _connect_kwargs(est).get("winrt") == expected
