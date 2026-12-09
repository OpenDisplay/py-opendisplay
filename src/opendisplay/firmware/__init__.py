"""Firmware 3.x updates: release manifests, transfers and ``update()`` (piece 5).

Today's ``opendisplay.ota`` and ``opendisplay.models.firmware`` keep their names (Home Assistant
imports them); their names are also re-exported here.
"""

from ..models.firmware import FirmwareVersion, firmware_ota_asset, firmware_release_repo
from ..ota import find_nrf_dfu_device, perform_nrf_dfu, perform_silabs_ota
from .releases import CHIP_BY_IC_TYPE, Artefact, BoardRelease, ReleaseManifest, can_roll_back
from .updater import UpdateOutcome, UpdateRefusedError, UpdateResult, enable_ota, flash_apploader, update
from .usb_install import SerialxPorts, UsbInstallError, UsbPort, UsbPorts, install_over_usb

__all__ = [
    "CHIP_BY_IC_TYPE",
    "Artefact",
    "BoardRelease",
    "FirmwareVersion",
    "ReleaseManifest",
    "SerialxPorts",
    "UpdateOutcome",
    "UpdateRefusedError",
    "UpdateResult",
    "UsbInstallError",
    "UsbPort",
    "UsbPorts",
    "can_roll_back",
    "enable_ota",
    "flash_apploader",
    "install_over_usb",
    "find_nrf_dfu_device",
    "firmware_ota_asset",
    "firmware_release_repo",
    "perform_nrf_dfu",
    "perform_silabs_ota",
    "update",
]
