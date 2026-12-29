"""BlueZ connections wait for the services instead of starting with remembered ones.

BlueZ before 5.88 replaces the GATT objects of a display on every connection once its services
have changed (a BG22 back from its update mode), after the link is up. A connection that starts
with the services of an earlier one then writes to an object that is gone and waits for ever.
"""

from __future__ import annotations

import sys
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import bleak_retry_connector
import pytest
from bleak.backends.device import BLEDevice

from opendisplay.firmware import smp
from opendisplay.transport import connection as conn_mod
from opendisplay.transport.connection import BLEConnection, may_use_services_cache

ADDRESS = "AA:BB:CC:DD:EE:FF"
BLUEZ = {"path": "/org/bluez/hci0/dev_AA_BB_CC_DD_EE_FF", "props": {}}
PROXY = {"source": "11:22:33:44:55:66", "address_type": 0}

#: platform, BLEDevice.details, whether remembered services may be used
CASES = [
    ("linux", BLUEZ, False),
    ("linux", PROXY, True),
    ("linux", None, True),
    ("darwin", ("peripheral", "delegate"), True),
    ("win32", MagicMock(), True),
]


def _device(details: Any) -> BLEDevice:
    return BLEDevice(ADDRESS, "OD-test", details)


@pytest.mark.parametrize(("platform", "details", "allowed"), CASES)
def test_only_bluez_reads_the_services_every_time(
    monkeypatch: pytest.MonkeyPatch, platform: str, details: Any, allowed: bool
) -> None:
    monkeypatch.setattr(sys, "platform", platform)
    assert may_use_services_cache(_device(details)) is allowed


@pytest.mark.parametrize("asked", [True, False])
@pytest.mark.parametrize(("platform", "details", "allowed"), CASES)
async def test_ble_connection(
    monkeypatch: pytest.MonkeyPatch, platform: str, details: Any, allowed: bool, asked: bool
) -> None:
    monkeypatch.setattr(sys, "platform", platform)
    conn = BLEConnection(ADDRESS, ble_device=_device(details), use_services_cache=asked)
    conn._setup_notifications = AsyncMock()  # type: ignore[method-assign]
    with patch.object(conn_mod, "establish_connection", new=AsyncMock(return_value=MagicMock())) as est:
        await conn.connect()

    assert est.await_args is not None
    assert est.await_args.kwargs["use_services_cache"] is (asked and allowed)


@pytest.mark.parametrize(("platform", "details", "allowed"), CASES)
async def test_smp_link(monkeypatch: pytest.MonkeyPatch, platform: str, details: Any, allowed: bool) -> None:
    monkeypatch.setattr(sys, "platform", platform)
    est = AsyncMock(return_value=MagicMock())
    monkeypatch.setattr(bleak_retry_connector, "establish_connection", est)

    await smp.SmpClient(_device(details))._link()  # pylint: disable=protected-access

    assert est.await_args is not None
    assert est.await_args.kwargs["use_services_cache"] is allowed
