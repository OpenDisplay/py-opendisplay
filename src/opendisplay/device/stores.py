"""Qualified image-store operations on one connection (protocol §§ 13–14)."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Callable
from contextlib import AbstractAsyncContextManager, asynccontextmanager, suppress
from dataclasses import dataclass
from typing import TYPE_CHECKING
from weakref import WeakValueDictionary

from .. import redraw
from ..exceptions import (
    AuthenticationError,
    ClaimModeError,
    ConfigReadOnlyError,
    FrameTooLongError,
    IdentNotSupportedError,
    NotPermittedError,
    OpenDisplayConnectionError,
    OpenDisplayTimeoutError,
    ProtocolError,
    Sec2RequiredError,
    StoreDiscoveryRequiredError,
    StoreErrorCode,
    StoreNotSupportedError,
    StoreRefusedError,
)
from ..models.actions import ActionStep
from ..models.slots import FlashSlot, FlashSlotAvailability, FlashSlotDetail, FlashSlotRole, FlashSlotState
from ..models.stores import (
    SlideshowPreference,
    SlideshowStatus,
    StoreBackend,
    StoreCapability,
    StoreFlag,
    StoreInfo,
    StoreLocation,
    StoreRef,
    StoreState,
)
from ..protocol.config_parser import parse_config_response
from ..protocol.slots import validate_slot_index
from ..protocol.stores import (
    STORE_LIST_END,
    STORE_MIN_PROTO_MINOR,
    STORE_PAGE_MAX,
    build_store_access_probe_command,
    build_store_adopt_command,
    build_store_display_command,
    build_store_erase_all_command,
    build_store_erase_command,
    build_store_info_command,
    build_store_initialize_command,
    build_store_list_command,
    build_store_slideshow_config_command,
    build_store_slideshow_info_command,
    build_store_slot_detail_command,
    build_store_slot_list_command,
    parse_store_access_probe,
    parse_store_adopt,
    parse_store_display,
    parse_store_erase,
    parse_store_erase_all,
    parse_store_info,
    parse_store_initialize,
    parse_store_list,
    parse_store_slideshow_config,
    parse_store_slideshow_info,
    parse_store_slot_detail,
    parse_store_slot_list,
)
from ..sec2.errors import ClaimQuarantinedError
from ..sec2.session import H2D_OVERHEAD, Sec2Session
from ..transport import BLEConnection
from .qualified_upload import QualifiedUploadCommands
from .slots import raw_erase_timeout

if TYPE_CHECKING:
    from .channel import SecureChannel, Session
    from .facade import OpenDisplayDevice

_MIN_ERASE_TIMEOUT_S = 120.0


@dataclass(frozen=True)
class StoreDirectory:
    """The qualified extension's capabilities and configured location IDs."""

    capabilities: StoreCapability
    ids: tuple[int, ...]


@dataclass(frozen=True)
class StoreInitialization:
    """Local prompt describing a destructive initialization for the user. Nothing is sent to the device."""

    device: str
    info: StoreInfo
    _info_read: int
    scrub: bool = False

    @property
    def prompt(self) -> str:
        """Describe the inspected target, the recovery option, and the effect of confirming."""
        location = self.info.location
        label = location.name.lower() if isinstance(location, StoreLocation) else f"location code {location}"
        state = self.info.state
        state_label = state.name.lower() if isinstance(state, StoreState) else f"state code {state}"
        details = (
            f"Initialize store {self.info.id} ({label}) on device {self.device}? The observed state is {state_label}. "
        )
        if state == StoreState.BLANK:
            details += "Only the format sector was read and found erased. The rest of the region was not read. "
        details += (
            f"Initialization rewrites the format of the approved {self.info.region_bytes}-byte image region. "
            "Existing images are lost."
        )
        if self.scrub:
            details += " Full scrub requested. Every sector of the image region will be erased and verified."
        else:
            details += " No scrub requested. Only format and slot header sectors are erased. Payload bytes can remain."
        if state == StoreState.INCOMPATIBLE:
            details += " Earlier matching configuration or firmware may recover the existing images."
        return details


class QualifiedStoreView(QualifiedUploadCommands):  # pylint: disable=too-many-public-methods
    """Discover and operate on explicitly chosen stores through one device connection."""

    def __init__(self, device: OpenDisplayDevice) -> None:
        self._device = device
        self._link: tuple[SecureChannel, tuple[int, object], int] | None = None
        self._session: Session | None = None
        self._directory: StoreDirectory | None = None
        self._issued: WeakValueDictionary[int, StoreRef] = WeakValueDictionary()
        self._prepared: StoreInitialization | None = None
        self._may_mutate: bool | None = None
        self._info_reads = 0

    @property
    def _channel(self) -> SecureChannel:
        return self._device._channel  # pylint: disable=protected-access

    def _invalidate(self) -> None:
        self._directory = None
        self._issued.clear()
        self._prepared = None
        self._may_mutate = None

    @asynccontextmanager
    async def _operation(self, *, mutation: bool = False) -> AsyncIterator[None]:
        async with self._device._transaction():  # pylint: disable=protected-access
            channel = self._channel
            link = channel.link_identity
            channel.require_link(link)
            await channel.prepare_session()
            session = channel.session
            scope = (channel, link, channel.configuration_generation)
            if self._link != scope or self._session is not session:
                self._invalidate()
                self._link, self._session = scope, session
            if mutation:
                self._require_discovery()

            def require_link() -> None:
                if self._channel is not channel:
                    raise OpenDisplayConnectionError("The qualified store connection changed")
                channel.require_link(link)

            with channel.pin_session(require_link):
                if mutation:
                    await self._require_mutation_access()
                yield

    def _mutation(self) -> AbstractAsyncContextManager[None]:
        return self._operation(mutation=True)

    async def _require_mutation_access(self) -> None:
        """Ask the device once per connection and session, unless a SEC2 BLE session proves ownership.

        Firmware before protocol 4.1 refuses every other connection. No version or INFO flag tells.
        """
        channel = self._channel
        if isinstance(channel.session, Sec2Session) and isinstance(channel.transport, BLEConnection):
            return
        if self._may_mutate is None:
            self._may_mutate = await self._exchange(build_store_access_probe_command(), parse_store_access_probe)
        if not self._may_mutate:
            raise Sec2RequiredError(
                "The display refuses store changes on this connection. Update its firmware, "
                "or connect over Bluetooth as its owner, claiming it first if needed."
            )

    async def _retire(self) -> None:
        self._invalidate()
        if self._link is not None:
            channel, identity, _ = self._link
            with suppress(Exception):
                await channel.retire(identity)

    async def _frame_budget(self) -> tuple[int, bool]:
        return await self._device._slots.frame_budget()  # pylint: disable=protected-access

    async def _exchange[T](self, command: bytes, parse: Callable[[bytes], T], *, timeout: float | None = None) -> T:
        channel = self._channel
        budget, _ = await self._frame_budget()
        overhead = H2D_OVERHEAD if isinstance(channel.session, Sec2Session) else channel.response_overhead()
        if len(command) + overhead > budget:
            raise ProtocolError(
                f"Qualified store request requires {len(command) + overhead} bytes; link allows {budget}"
            )
        reply = None
        try:
            await channel.write(command)
            reply = await channel.read_store_reply(self._device.TIMEOUT_ACK if timeout is None else timeout)
            return parse(reply)
        except StoreRefusedError as err:
            if err.code in (StoreErrorCode.STALE, StoreErrorCode.UNKNOWN_STORE):
                self._invalidate()
            raise
        except (StoreNotSupportedError, ClaimModeError, ClaimQuarantinedError, FrameTooLongError):
            raise
        except AuthenticationError:
            if reply is None:
                await self._retire()
            else:
                self._invalidate()
            raise
        except BaseException:
            # The reply stream has no transaction ID. Late replies may only reach the old link.
            await self._retire()
            raise

    def _require_discovery(self) -> StoreDirectory:
        if self._directory is None:
            raise StoreDiscoveryRequiredError("Discover qualified stores on the current connection and session first")
        return self._directory

    async def _can_probe_list(self) -> bool:
        """Check the protocol level before LIST, including on a bare OpenDisplayDevice."""
        device = self._device
        try:
            # A direct caller may lack both clues that distinguish legacy silence from a timeout.
            if device._fw_version is None and device._ident is None:  # pylint: disable=protected-access
                await device.read_firmware_version()
            ident = await device.read_ident()
        except (IdentNotSupportedError, OpenDisplayTimeoutError) as err:
            if isinstance(err, IdentNotSupportedError) and (
                not err.timed_out or not device._expects_ident  # pylint: disable=protected-access
            ):
                return False
            # Like LIST, these replies have no transaction ID. A late IDENT can be
            # taken for the next discovery's IDENT, leaving its actual reply for LIST.
            await self._retire()
            raise OpenDisplayTimeoutError(
                "The display did not answer during image store discovery. Reconnect and discover again"
            ) from err
        except asyncio.CancelledError:
            await self._retire()
            raise
        return ident.proto_minor >= STORE_MIN_PROTO_MINOR

    async def discover(self, *, bench_minor_10: bool = False) -> StoreDirectory | None:
        """Read IDENT and enumerate configured IDs. Return None for devices without support.

        The bench_minor_10 keyword is accepted for compatibility and has no effect.

        Raises:
            OpenDisplayTimeoutError: An expected reply did not arrive. Reconnect before
                retrying discovery. Firmware before 3.0 may ignore READ_IDENT, in which
                case discovery returns None if the device has never answered it.
        """
        del bench_minor_10
        async with self._operation():
            self._invalidate()
            if not await self._can_probe_list():
                return None

            start = 0
            ids: list[int] = []
            capabilities: StoreCapability | None = None
            while True:
                try:
                    page = await self._exchange(
                        build_store_list_command(start, STORE_PAGE_MAX),
                        lambda data: parse_store_list(data, start, STORE_PAGE_MAX),
                    )
                except StoreNotSupportedError:
                    if start == 0:
                        return None
                    await self._retire()
                    raise
                if capabilities is not None and page.capabilities != capabilities:
                    await self._retire()
                    raise ProtocolError("Store capabilities changed during discovery. Reconnect and discover again")
                capabilities = page.capabilities
                ids.extend(page.ids)
                if page.next_start == STORE_LIST_END:
                    self._directory = StoreDirectory(capabilities, tuple(ids))
                    return self._directory
                start = page.next_start

    async def slideshow_info(self) -> SlideshowStatus:
        """Read persisted source order and the independently known cursor and completed draw."""
        async with self._operation():
            self._require_capability(StoreCapability.SLIDESHOW)
            return await self._exchange(build_store_slideshow_info_command(), parse_store_slideshow_info)

    async def configure_slideshow(self, preference: SlideshowPreference) -> SlideshowPreference:
        """Persist playback order after qualified discovery."""
        async with self._mutation():
            self._require_capability(StoreCapability.SLIDESHOW)
            directory = self._require_discovery()
            for store_id in preference.ids:
                if store_id not in directory.ids:
                    raise ValueError(f"Store {store_id} was not present in the current directory")
            return await self._exchange(
                build_store_slideshow_config_command(preference),
                lambda data: parse_store_slideshow_config(data, preference),
            )

    @asynccontextmanager
    async def _qualified_action_write(self, raw: bytes, steps: tuple[ActionStep, ...]) -> AsyncIterator[None]:
        async with self._operation():
            self._require_capability(StoreCapability.ACTION)
            if parse_config_response(raw, require_display=False).manufacturer.config_read_only:
                raise ConfigReadOnlyError()
            if self._device._third_party:  # pylint: disable=protected-access
                raise NotPermittedError("Third-party displays only accept plain config packets")
            for step in steps:
                if not 0 <= step.arg0 < STORE_LIST_END:
                    raise ValueError("Store action ID must be between 0 and 254")
                validate_slot_index(step.arg1)
            yield

    async def info(self, store_id: int) -> StoreInfo:
        """Inspect one configured store without mounting or writing it."""
        async with self._operation():
            directory = self._require_discovery()
            if store_id not in directory.ids:
                raise ValueError(f"Store {store_id} was not present in the current directory")
            info = await self._read_info(store_id)
            if info.ref is not None:
                self._issue(info.ref)
            return info

    def _issue(self, ref: StoreRef) -> StoreRef:
        self._issued[id(ref)] = ref
        return ref

    def _forget(self, ref: StoreRef) -> None:
        for key, issued in list(self._issued.items()):
            if issued == ref:
                self._issued.pop(key, None)
        if self._prepared is not None and self._prepared.info.ref == ref:
            self._prepared = None

    async def _read_info(self, store_id: int) -> StoreInfo:
        # Every INFO replaces the device's single initialization offer for this session.
        self._info_reads += 1
        info = await self._exchange(build_store_info_command(store_id), lambda data: parse_store_info(data, store_id))
        for key, issued in list(self._issued.items()):
            if issued.id == store_id and issued != info.ref:
                self._issued.pop(key, None)
        prepared = self._prepared
        if prepared is not None and prepared.info.id == store_id and prepared.info.ref != info.ref:
            self._prepared = None
        return info

    async def _require_info(self, ref: StoreRef, flag: StoreFlag) -> StoreInfo:
        self._require_discovery()
        if self._issued.get(id(ref)) is not ref:
            raise ProtocolError("Use a StoreRef from this device and session; discover and inspect the target again")
        info = await self._read_info(ref.id)
        if info.ref != ref:
            raise ProtocolError(f"Store {ref.id} changed; inspect the new medium before choosing an operation")
        if not info.supports(flag):
            raise ProtocolError(f"Store {ref.id} has no {flag.name} capability on the inspected medium")
        return info

    @staticmethod
    def _validate_slot(info: StoreInfo, slot: int) -> None:
        validate_slot_index(slot)
        if slot >= info.slot_count:
            raise ValueError(f"Slot {slot} is outside store {info.id}'s range of {info.slot_count} slots")

    async def _read_slot_list(self, info: StoreInfo, ref: StoreRef, start: int, limit: int) -> list[FlashSlot]:
        return await self._exchange(
            build_store_slot_list_command(ref, start, limit),
            lambda data: parse_store_slot_list(data, ref, start, limit, info.slot_count),
        )

    async def list_slots(self, ref: StoreRef) -> list[FlashSlot]:
        """Read all slots on the inspected medium, following the returned page sizes."""
        async with self._operation():
            info = await self._require_info(ref, StoreFlag.SLOT_LIST)
            slots: list[FlashSlot] = []
            while len(slots) < info.slot_count:
                slots.extend(await self._read_slot_list(info, ref, len(slots), STORE_PAGE_MAX))
            return slots

    async def _read_slot_detail(self, ref: StoreRef, slot: int) -> FlashSlotDetail:
        return await self._exchange(
            build_store_slot_detail_command(ref, slot), lambda data: parse_store_slot_detail(data, ref, slot)
        )

    async def slot_detail(self, ref: StoreRef, slot: int) -> FlashSlotDetail:
        """Read state, role and replay guards for one slot."""
        async with self._operation():
            info = await self._require_info(ref, StoreFlag.SLOT_DETAIL)
            self._validate_slot(info, slot)
            return await self._read_slot_detail(ref, slot)

    async def adopt(self, ref: StoreRef, *, confirmed: bool) -> StoreRef:
        """Adopt a compatible inspected medium after an explicit user decision."""
        if confirmed is not True:
            raise ValueError("Adoption needs explicit user consent after inspection")
        async with self._mutation():
            await self._require_info(ref, StoreFlag.ADOPT)
            replacement = await self._exchange(
                build_store_adopt_command(ref), lambda data: parse_store_adopt(data, ref)
            )
            self._forget(ref)
            return self._issue(replacement)

    async def prepare_initialize(self, ref: StoreRef, *, scrub: bool = False) -> StoreInitialization:
        """Read INFO and prepare a prompt. The scrub option requests full erasure only on confirmation."""
        if not isinstance(scrub, bool):
            raise ValueError("Scrub must be a boolean")
        async with self._mutation():
            self._prepared = None
            info = await self._require_info(ref, StoreFlag.INITIALIZE)
            if info.backend != StoreBackend.RAW or info.state not in (
                StoreState.BLANK,
                StoreState.FOREIGN,
                StoreState.INCOMPATIBLE,
            ):
                raise ProtocolError("Initialization requires inspected blank, foreign or incompatible raw storage")
            transport = self._channel.transport
            device = (
                self._device.mac_address
                or getattr(transport, "mac_address", None)
                or getattr(transport, "host", None)  # LAN
            )
            if not device:
                raise ProtocolError("Initialization requires a device address to show the user")
            self._prepared = StoreInitialization(device, info, self._info_reads, scrub)
            return self._prepared

    async def confirm_initialize(self, prepared: StoreInitialization, *, confirmed: bool) -> StoreRef:
        """Initialize the prompted store once after the user consented. Never retried; a refusal needs a new prompt."""
        async with self._mutation():
            if prepared is not self._prepared:
                raise ValueError("Initialization prompt is not current on this connection and session")
            self._prepared = None
            if confirmed is not True:
                raise ValueError("Initialization needs separate explicit consent after showing the prompt")
            seen = prepared.info
            ref = seen.ref
            assert ref is not None and isinstance(seen.state, StoreState)  # Checked when the prompt was made.
            if self._info_reads != prepared._info_read:  # pylint: disable=protected-access
                # Another INFO replaced the device's offer; re-read to restore it for the same evidence.
                info = await self._read_info(ref.id)
                if info != seen:
                    raise ProtocolError(
                        f"Store {ref.id} changed since the user saw it; inspect it and ask for consent again"
                    )
            timeout = raw_erase_timeout(seen.region_bytes, seen.erase_bytes)
            if prepared.scrub:
                timeout += 2.0 * seen.region_bytes / (1024**2)
            replacement = await self._exchange(
                build_store_initialize_command(ref, seen.state, scrub=prepared.scrub),
                lambda data: parse_store_initialize(data, ref),
                timeout=max(_MIN_ERASE_TIMEOUT_S, timeout),
            )
            self._forget(ref)
            return self._issue(replacement)

    async def _slot_guard(self, info: StoreInfo, ref: StoreRef, slot: int) -> FlashSlotDetail | FlashSlot:
        self._validate_slot(info, slot)
        if info.supports(StoreFlag.SLOT_DETAIL):
            return await self._read_slot_detail(ref, slot)
        if not info.supports(StoreFlag.SLOT_LIST):
            raise ProtocolError("The store has no supported slot observation for a guarded operation")
        (record,) = await self._read_slot_list(info, ref, slot, 1)
        return record

    async def display(self, ref: StoreRef, slot: int) -> None:
        """Queue the observed image on this store. The acknowledgement does not confirm a draw.

        The device answers nothing while the panel refreshes, so the next command waits for that.
        """
        async with self._mutation():
            info = await self._require_info(ref, StoreFlag.DISPLAY)
            record = await self._slot_guard(info, ref, slot)
            if record.state != FlashSlotState.VALID:
                raise ProtocolError(f"Slot {slot} has no valid image to display")
            fingerprint = 0
            if isinstance(record, FlashSlotDetail):
                if record.role == FlashSlotRole.MEMBER or record.availability not in (
                    FlashSlotAvailability.ELIGIBLE,
                    FlashSlotAvailability.READ_ONLY,
                ):
                    raise ProtocolError(f"Slot {slot} is not eligible for display")
                fingerprint = record.fingerprint
            assert record.digest is not None  # Valid SLOT_LIST records carry a digest.
            await self._exchange(
                build_store_display_command(ref, slot, record.digest, fingerprint),
                lambda data: parse_store_display(data, ref, slot),
            )
            redraw.mark_redrawing(*self._device._redraw_keys(), store_display=True)  # pylint: disable=protected-access

    async def erase(self, ref: StoreRef, slot: int) -> None:
        """Logically delete the observed slot in the selected store."""
        async with self._mutation():
            info = await self._require_info(ref, StoreFlag.ERASE)
            record = await self._slot_guard(info, ref, slot)
            if not isinstance(record.state, FlashSlotState):
                raise ProtocolError(f"Slot {slot} reports an unrecognized state")
            if record.state in (FlashSlotState.FREE, FlashSlotState.MEMBER) or (
                isinstance(record, FlashSlotDetail)
                and (record.role == FlashSlotRole.MEMBER or record.availability == FlashSlotAvailability.READ_ONLY)
            ):
                raise ProtocolError(f"Slot {slot} is empty, reserved, or read-only")
            if isinstance(record, FlashSlotDetail):
                digest, fingerprint = record.digest, record.fingerprint
            else:
                digest = 0xFFFFFFFF if record.state == FlashSlotState.WRITING else record.digest or 0
                fingerprint = 0
            passes = record.passes if isinstance(record, FlashSlotDetail) and record.role == FlashSlotRole.HEAD else 1
            await self._exchange(
                build_store_erase_command(ref, slot, record.state, digest, fingerprint),
                lambda data: parse_store_erase(data, ref, slot),
                timeout=max(_MIN_ERASE_TIMEOUT_S, raw_erase_timeout(info.stride_bytes * passes, info.erase_bytes)),
            )

    async def erase_all(self, ref: StoreRef) -> None:
        """Logically delete the images in the selected store."""
        async with self._mutation():
            info = await self._require_info(ref, StoreFlag.ERASE_ALL)
            await self._exchange(
                build_store_erase_all_command(ref),
                lambda data: parse_store_erase_all(data, ref),
                timeout=max(_MIN_ERASE_TIMEOUT_S, raw_erase_timeout(info.region_bytes, info.erase_bytes)),
            )

    def _require_capability(self, capability: StoreCapability) -> None:
        if not self._require_discovery().capabilities & capability:
            raise StoreNotSupportedError(f"The device does not advertise {capability.name}")
