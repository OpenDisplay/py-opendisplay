"""A Firmware_Unified release's ``manifest.json`` (schema ``opendisplay-release/1``).

The manifest lists, per board, which files each flow uses (``usb-install``, ``usb-update``,
``ble-ota``, ``ble-ota-from-2x``) and with which protocol, plus every file's size and SHA-256
(Firmware_Unified ``docs/RELEASE_ARTEFACTS.md``). From 3.1.0 on it also lists the panel drive
databases (``presets``), one per group of READ_IDENT ``fw_target`` values. No I/O: the caller
fetches the bytes.

``READ_IDENT`` does not report the board, and several ESP32 boards share a chip (flash, PSRAM and
console differ), so :meth:`ReleaseManifest.boards_for_chip` returns every candidate; a caller picks
on its own only when there is exactly one.
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, Final

from ..models.enums import ICType
from ..models.ident import FirmwareTarget

SCHEMA: Final = "opendisplay-release/1"

#: The release manifest's ``chip`` for each IC type a 3.x release is built for.
CHIP_BY_IC_TYPE: Final[dict[int, str]] = {
    ICType.NRF52840: "nrf52840",
    ICType.ESP32_S3: "esp32s3",
    ICType.ESP32_C3: "esp32c3",
    ICType.ESP32_C6: "esp32c6",
    ICType.EFR32BG22: "efr32bg22",
}

# MCUboot test-swap (nRF52840, nRF54) and ESP32's two app slots revert an image that never
# confirms; BG22 (AppLoader, one slot), nRF52811 and Telink cannot (Firmware_Unified UPGRADING.md).
_ROLLBACK_TARGETS: Final = frozenset({FirmwareTarget.ESP32, FirmwareTarget.NRF52840, FirmwareTarget.NRF54})


@dataclass(frozen=True)
class Artefact:
    """One release file: its name, board, kind (``type``), flash offset, size and SHA-256."""

    file: str
    board: str | None
    kind: str
    offset: int | None
    size: int
    sha256: str
    load_address: int | None = None  # where a serial DFU package's image starts in flash


@dataclass(frozen=True)
class FactoryConfigArea:
    """Where a USB install may leave a config for the first boot (Firmware_Unified 3.4).

    ``offset`` and ``size`` are the flash area; ``image_base`` is, for a serial DFU install
    (nRF52840), where its image starts: the record rides at the end of that image. The record is
    ``install_config.factory_config_record``; the first boot stores it and does not start claim
    mode (Firmware_Unified docs/RELEASE_ARTEFACTS.md, ``factory_config``).
    """

    offset: int
    size: int
    image_base: int | None = None


@dataclass(frozen=True)
class BoardRelease:  # pylint: disable=too-many-instance-attributes
    """What one board's release offers: its Bluetooth update, its USB install, and the first move
    from 2.x over Bluetooth where the board has one (``ble-ota-from-2x``: BG22, nRF54)."""

    board: str
    target: str
    chip: str
    ble_ota_files: tuple[str, ...]
    ble_ota_protocol: str | None  # "mcumgr-smp", "silabs-apploader"
    ble_ota_erases_config: bool | None
    usb_install_files: tuple[str, ...]
    usb_install_erases_config: bool | None
    legacy_names: tuple[str, ...] = ()
    usb_install_protocol: str | None = None  # "adafruit-serial-dfu", "swd"; None: the website flasher
    from_2x_files: tuple[str, ...] = ()
    from_2x_protocol: str | None = None
    from_2x_erases_config: bool | None = None
    usb_install_factory_config: FactoryConfigArea | None = None


#: ``presets[].type`` of a drive database (``drive_presets*.json``).
DRIVE_PRESETS: Final = "drive-presets"


@dataclass(frozen=True)
class PresetsFile:
    """One presets file of the release: its type, the READ_IDENT ``fw_target`` values it
    serves, its schema minor, size and SHA-256.

    ``type`` is :data:`DRIVE_PRESETS` for a drive database. Releases after 3.2.0 also list the
    setup tool's board, display and power presets (``"simple-config-presets"``), which serve
    every target and name none.
    """

    file: str
    ident_targets: frozenset[int]
    schema_minor: int
    size: int
    sha256: str
    type: str


def _factory_area(flow: Mapping[str, Any], artefacts: Mapping[str, Mapping[str, Any]]) -> FactoryConfigArea | None:
    """The usb-install flow's factory-config area, or ``None`` when it has none or a broken one."""
    area = flow.get("factory_config")
    if not isinstance(area, Mapping):
        return None
    offset, size = area.get("offset"), area.get("size")
    if not (isinstance(offset, int) and offset > 0 and isinstance(size, int) and size > 8):
        return None
    base = area.get("image_base")
    files = flow.get("files") or ()
    if base is None and files:
        last = artefacts.get(files[-1]) or {}
        if last.get("type") == "nrfutil-dfu-zip":
            base = last.get("load_address")
    if base is not None and not (isinstance(base, int) and 0 <= base < offset):
        return None
    return FactoryConfigArea(offset=offset, size=size, image_base=base)


def _flow(flows: Mapping[str, Any], name: str) -> tuple[tuple[str, ...], str | None, bool | None]:
    flow = flows.get(name) or {}
    return tuple(flow.get("files") or ()), flow.get("protocol"), flow.get("erases_config")


@dataclass(frozen=True)
class ReleaseManifest:
    """A parsed ``manifest.json``."""

    version: str
    commit: str
    signing: Mapping[str, str]
    boards: tuple[BoardRelease, ...]
    artefacts: tuple[Artefact, ...]
    presets: tuple[PresetsFile, ...] = ()

    @property
    def drive_presets(self) -> tuple[PresetsFile, ...]:
        """The release's drive databases: the ``presets`` of type :data:`DRIVE_PRESETS`."""
        return tuple(p for p in self.presets if p.type == DRIVE_PRESETS)

    @classmethod
    def parse(cls, data: bytes) -> ReleaseManifest:
        """Parse a manifest.

        Raises:
            ValueError: Not JSON, or another schema than ``opendisplay-release/1``.
        """
        doc = json.loads(data)
        if doc.get("schema") != SCHEMA:
            raise ValueError(f"Unsupported release manifest schema {doc.get('schema')!r} (expected {SCHEMA})")
        by_file = {a["file"]: a for a in doc["artefacts"]}
        boards = []
        for entry in doc["boards"]:
            ota_files, ota_protocol, ota_erases = _flow(entry["flows"], "ble-ota")
            usb_files, usb_protocol, usb_erases = _flow(entry["flows"], "usb-install")
            from_2x_files, from_2x_protocol, from_2x_erases = _flow(entry["flows"], "ble-ota-from-2x")
            boards.append(
                BoardRelease(
                    board=entry["board"],
                    target=entry["target"],
                    chip=entry["chip"],
                    ble_ota_files=ota_files,
                    ble_ota_protocol=ota_protocol,
                    ble_ota_erases_config=ota_erases,
                    usb_install_files=usb_files,
                    usb_install_erases_config=usb_erases,
                    legacy_names=tuple(entry.get("legacy_names") or ()),
                    usb_install_protocol=usb_protocol,
                    from_2x_files=from_2x_files,
                    from_2x_protocol=from_2x_protocol,
                    from_2x_erases_config=from_2x_erases,
                    usb_install_factory_config=_factory_area(entry["flows"].get("usb-install") or {}, by_file),
                )
            )
        artefacts = tuple(
            Artefact(
                file=a["file"],
                board=a.get("board"),
                kind=a["type"],
                offset=a.get("offset"),
                size=a["size"],
                sha256=a["sha256"],
                load_address=a.get("load_address"),
            )
            for a in doc["artefacts"]
        )
        presets = tuple(
            PresetsFile(
                file=p["file"],
                ident_targets=frozenset(int(t) for t in p.get("ident_targets") or ()),
                schema_minor=int(p.get("schema_minor", 0)),
                size=p["size"],
                sha256=p["sha256"],
                type=p["type"],
            )
            for p in doc.get("presets") or ()
        )
        # The presets are release files too, so whatever fetches and checks artefacts takes them.
        artefacts += tuple(
            Artefact(file=p.file, board=None, kind=p.type, offset=None, size=p.size, sha256=p.sha256)
            for p in presets
            if all(a.file != p.file for a in artefacts)
        )
        return cls(
            version=doc["version"],
            commit=doc.get("commit", ""),
            signing=dict(doc.get("signing") or {}),
            boards=tuple(boards),
            artefacts=artefacts,
            presets=presets,
        )

    def board(self, name: str) -> BoardRelease | None:
        """The board called ``name``, or ``None``."""
        return next((b for b in self.boards if b.board == name), None)

    def boards_for_chip(self, chip: str) -> list[BoardRelease]:
        """Every board built for ``chip`` (``"esp32s3"``, ``"efr32bg22"``, ...)."""
        return [b for b in self.boards if b.chip == chip]

    def ble_ota_file(self, board: str) -> str | None:
        """The file a 3.x device of ``board`` takes over Bluetooth, or ``None``.

        ``board`` is what READ_IDENT reports (``DeviceIdent.board``, Firmware_Unified #107).
        """
        release = self.board(board)
        return release.ble_ota_files[0] if release is not None and release.ble_ota_files else None

    def move_from_2x(self, ic_type: int) -> BoardRelease | None:
        """The board whose release moves a 2.x display of ``ic_type`` to 3.x over Bluetooth.

        The first board of the chip with a ``ble-ota-from-2x`` flow; ``None`` for an IC type no
        release is built for, or a chip whose move needs USB.
        """
        chip = CHIP_BY_IC_TYPE.get(ic_type)
        return next((b for b in self.boards_for_chip(chip) if b.from_2x_files), None) if chip else None

    def artefact(self, file: str) -> Artefact | None:
        """The release file called ``file``, or ``None``."""
        return next((a for a in self.artefacts if a.file == file), None)


def can_roll_back(target: FirmwareTarget | int | None) -> bool:
    """Whether this target returns to its old image when a new one never confirms."""
    return target in _ROLLBACK_TARGETS
