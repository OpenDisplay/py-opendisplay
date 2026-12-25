"""Drive image-slot exchanges through OpenDisplayDevice and the fake transport."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest
from PIL import Image
from test_profile import _config, _display
from test_slot_protocol import (
    DIRECT_STORE_REFUSAL,
    FULL_PAGE,
    PIPE_STORE_REFUSAL,
    RAW_INFO,
    UNMOUNTED_SD_INFO,
)

from opendisplay import (
    AuthenticationRequiredError,
    BLEConnectionError,
    BLETimeoutError,
    ClaimModeError,
    ColorScheme,
    DitherMode,
    FlashSlotState,
    FrameTooLongError,
    IntegrityCheckError,
    InvalidResponseError,
    OpenDisplayDevice,
    OpenDisplayTimeoutError,
    PanelBusyError,
    ProtocolError,
    SlotStoreNotSupportedError,
    SlotStoreStartError,
)
from opendisplay.crypto import decrypt_response, encrypt_command
from opendisplay.device.channel import LegacySession
from opendisplay.sec2.errors import Sec2RecordError
from opendisplay.sec2.session import Sec2Session, open_h2d, seal_d2h
from opendisplay.transport import BLEConnection

_H = bytes.fromhex
_INFO_36 = _H("00 47 01 24 00 10 00 00 00 10 03 00 01")
_LAST_PAGE = _H("00 48 04 20 fc 38 ef a3 37 21 fe ff ff ff ff 22 00 00 00 00 00 23 fd 01 02 03 04")
_PIPE_ACK = _H("00 80 01 10 08 f4 00 01")
_PIPE_DATA_ACK = _H("00 81 00 01 00 00 00")
_DIRECT_UPLOAD = [_H("00 70"), _H("00 71"), _H("00 72"), _H("00 73")]
_DIRECT_WRITES = [_H("00 70"), _H("00 71 a5 27"), _H("00 72 00")]
_KEY_H2D = bytes(16)
_KEY_D2H = bytes(range(16))
_LEGACY_SESSION_ID = bytes(8)


def _device(transport, *, pipe: bool = False) -> OpenDisplayDevice:
    modes = 0x19 if pipe else 0x09
    display = _display(
        pixel_width=8, pixel_height=2, rotation=0, color_scheme=ColorScheme.MONO, transmission_modes=modes
    )
    return OpenDisplayDevice(transport=transport, config=_config(displays=[display]), max_queue_size=4)


def _sealed(*frames: bytes) -> list[bytes]:
    return [seal_d2h(_KEY_D2H, index, frame) for index, frame in enumerate(frames, 1)]


def _legacy_sealed(*frames: bytes) -> list[bytes]:
    return [
        encrypt_command(_KEY_H2D, _LEGACY_SESSION_ID, index, frame[:2], frame[2:])
        for index, frame in enumerate(frames, 1)
    ]


def _ident(minor: int) -> bytes:
    return _H("00 46") + bytes([minor]) + _H("03 00")


@pytest.fixture
def slot_image() -> Image.Image:
    # Same uncompressed frame as Firmware_Unified tests/host/flash_cmd_test.c.
    return Image.frombytes("1", (8, 2), _H("a5 27"))


async def test_list_pages_from_info_count(fake_transport) -> None:
    fake = fake_transport([_INFO_36, FULL_PAGE, _LAST_PAGE])
    async with _device(fake) as dev:
        slots = await dev.flash_list()
    assert [slot.index for slot in slots] == list(range(36))
    assert slots[32].state is FlashSlotState.VALID and slots[32].digest == 0x37A3EF38
    assert slots[35].state == 0xFD and slots[35].digest is None
    assert fake.written == [_H("00 47"), _H("00 48"), _H("00 48 20")]


@pytest.mark.parametrize(
    ("pages", "start"),
    [
        ([_H("00 48 01 00 ff 00 00 00 00")], 0),  # firmware's truncated read vector
        ([FULL_PAGE, _H("00 48 00")], 32),
        ([FULL_PAGE, _H("00 48 04") + FULL_PAGE[3:27]], 32),  # a peer ignored the cursor
    ],
)
async def test_short_or_wrong_page_is_a_read_failure(fake_transport, pages, start) -> None:
    fake = fake_transport([_INFO_36, *pages])
    async with _device(fake) as dev:
        with pytest.raises(InvalidResponseError, match=f"read failure at slot {start}"):
            await dev.flash_list()
    assert len(fake.written) == 2 + bool(start)


@pytest.mark.parametrize(("sec2", "required_mtu"), [(False, 198), (True, 215)])
@pytest.mark.parametrize("fits", [False, True])
async def test_list_checks_plaintext_and_sec2_mtu(fake_transport, sec2: bool, required_mtu: int, fits: bool) -> None:
    replies = _sealed(RAW_INFO, FULL_PAGE) if sec2 else [RAW_INFO, FULL_PAGE]
    fake = fake_transport(replies, max_frame=required_mtu - 3 - (not fits))
    async with _device(fake) as dev:
        if sec2:
            dev._channel.session = Sec2Session(_KEY_H2D, _KEY_D2H)
        if fits:
            assert len(await dev.flash_list()) == 32
        else:
            with pytest.raises(ProtocolError, match=f"ATT MTU {required_mtu}"):
                await dev.flash_list()
    assert [frame[:2] for frame in fake.written] == ([_H("00 47"), _H("00 48")] if fits else [_H("00 47")])


@pytest.mark.parametrize("max_frame", [223, 224])
async def test_legacy_session_list_accounts_for_ccm_envelope(fake_transport, max_frame) -> None:
    replies = _legacy_sealed(RAW_INFO, FULL_PAGE)
    assert len(replies[-1]) == 224  # 195 bytes plus the 29-byte CCM envelope
    fake = fake_transport(replies, max_frame=max_frame)
    async with _device(fake) as dev:
        dev._channel.session = LegacySession(_KEY_H2D, _LEGACY_SESSION_ID)
        if max_frame == 224:
            assert len(await dev.flash_list()) == 32
        else:
            with pytest.raises(ProtocolError, match="requires 224 bytes"):
                await dev.flash_list()
    assert [frame[:2] for frame in fake.written] == ([_H("00 47"), _H("00 48")] if max_frame == 224 else [_H("00 47")])


class BleakClientBlueZDBus:
    def __init__(self) -> None:
        self._mtu_size = None
        self.acquisitions = 0

    async def _acquire_mtu(self) -> None:
        self.acquisitions += 1
        self._mtu_size = 198


async def test_get_att_mtu_acquires_bluez_mtu_once() -> None:
    backend = BleakClientBlueZDBus()

    class Client:
        is_connected = True
        _backend = backend

        @property
        def mtu_size(self) -> int:
            return backend._mtu_size or 23

    ble = BLEConnection("AA:BB:CC:DD:EE:FF")
    ble._client = Client()
    assert await ble.get_att_mtu() == 198
    assert await ble.get_att_mtu() == 198
    assert backend.acquisitions == 1


async def test_get_att_mtu_is_unknown_when_bluez_hook_is_missing(monkeypatch) -> None:
    monkeypatch.delattr(BleakClientBlueZDBus, "_acquire_mtu")
    ble = BLEConnection("AA:BB:CC:DD:EE:FF")
    ble._client = SimpleNamespace(is_connected=True, _backend=BleakClientBlueZDBus(), mtu_size=23)
    assert await ble.get_att_mtu() is None
    ble._client.is_connected = False
    with pytest.raises(BLEConnectionError, match="not connected"):
        await ble.get_att_mtu()


@pytest.mark.parametrize(
    ("max_frame", "mtu", "fits"),
    [(244, 197, False), (194, 247, False), (195, 198, True), (194, None, False), (195, None, True)],
)
async def test_ble_list_uses_smaller_of_frame_cap_and_att_payload(fake_transport, monkeypatch, max_frame, mtu, fits):
    fake = fake_transport([RAW_INFO, FULL_PAGE])
    ble = BLEConnection("AA:BB:CC:DD:EE:FF")
    if mtu is None:
        monkeypatch.delattr(BleakClientBlueZDBus, "_acquire_mtu")
        ble._client = SimpleNamespace(is_connected=True, _backend=BleakClientBlueZDBus(), mtu_size=23)
    else:
        ble._client = SimpleNamespace(is_connected=True, mtu_size=mtu)
    monkeypatch.setattr(ble, "max_frame", max_frame)
    monkeypatch.setattr(ble, "connect", fake.connect)
    monkeypatch.setattr(ble, "disconnect", fake.disconnect)
    monkeypatch.setattr(ble, "write_command", fake.write_command)
    monkeypatch.setattr(ble, "read_response", fake.read_response)
    async with _device(ble) as dev:
        if fits:
            assert len(await dev.flash_list()) == 32
        else:
            with pytest.raises(ProtocolError, match="ATT MTU 198"):
                await dev.flash_list()
    assert fake.written == ([_H("00 47"), _H("00 48")] if fits else [_H("00 47")])


async def test_short_page_needs_only_its_own_mtu(fake_transport) -> None:
    fake = fake_transport([_H("00 47 01 01 00 10 00 00 00 20 00 00"), _H("00 48 01 00 ff 00 00 00 00")], max_frame=20)
    async with _device(fake) as dev:
        assert len(await dev.flash_list()) == 1


@pytest.mark.parametrize("mtu", [None, 198], ids=["unknown", "known"])
async def test_ble_list_timeout_mentions_an_unknown_mtu(fake_transport, monkeypatch, mtu) -> None:
    timeout = BLETimeoutError("No response received within 5s")
    fake = fake_transport([RAW_INFO, timeout])
    ble = BLEConnection("AA:BB:CC:DD:EE:FF")
    if mtu is None:
        monkeypatch.delattr(BleakClientBlueZDBus, "_acquire_mtu")
        ble._client = SimpleNamespace(is_connected=True, _backend=BleakClientBlueZDBus(), mtu_size=23)
    else:
        ble._client = SimpleNamespace(is_connected=True, mtu_size=mtu)
    monkeypatch.setattr(ble, "connect", fake.connect)
    monkeypatch.setattr(ble, "disconnect", fake.disconnect)
    monkeypatch.setattr(ble, "write_command", fake.write_command)
    monkeypatch.setattr(ble, "read_response", fake.read_response)
    async with _device(ble) as dev:
        with pytest.raises(BLETimeoutError) as error:
            await dev.flash_list()
    if mtu is None:
        assert "the connection's MTU may be too small for the FLASH_LIST reply" in str(error.value)
        assert error.value.__cause__ is timeout
    else:
        assert error.value is timeout
    assert fake.written == [_H("00 47"), _H("00 48")]


async def test_unmounted_info_allows_disarm_probe(fake_transport) -> None:
    fake = fake_transport([UNMOUNTED_SD_INFO, UNMOUNTED_SD_INFO, _H("00 4a")])
    async with _device(fake) as dev:
        info = await dev.flash_info()
        assert not info.mounted and info.backend == 1
        await dev.flash_preload(None)
    assert fake.written == [_H("00 47"), _H("00 47"), _H("00 4a ff")]


@pytest.mark.parametrize(
    ("reply", "expected"),
    [
        (_H("ff 47"), SlotStoreNotSupportedError),
        (OpenDisplayTimeoutError, SlotStoreNotSupportedError),
        (_H("00 47 fe"), AuthenticationRequiredError),
        (_H("ff 47 fd"), ClaimModeError),
        (_H("ff 47 fe"), FrameTooLongError),
        (_H("00 47 ff"), IntegrityCheckError),
        (_H("00 47 01"), InvalidResponseError),
    ],
)
async def test_disarm_probes_only_after_admitted_info(fake_transport, reply, expected) -> None:
    fake = fake_transport([reply])
    async with _device(fake) as dev:
        with pytest.raises(expected):
            await dev.flash_preload(None)
    assert fake.written == [_H("00 47")]


async def test_ident_older_than_the_slot_family_is_unsupported(fake_transport) -> None:
    fake = fake_transport([_H("00 46 03 03 00")])
    async with _device(fake) as dev:
        await dev.read_ident()
        with pytest.raises(SlotStoreNotSupportedError, match=r"protocol 2\.3"):
            await dev.flash_info()
    assert fake.written == [_H("00 46")]


async def test_first_flash_info_timeout_with_supported_ident(fake_transport) -> None:
    timeout = BLETimeoutError("No FLASH_INFO reply")
    fake = fake_transport([_ident(4), timeout])
    async with _device(fake) as dev:
        await dev.read_ident()
        with pytest.raises(BLETimeoutError) as error:
            await dev.flash_info()
    assert error.value is timeout


async def test_sec2_record_refusal_does_not_mark_the_store_unsupported(fake_transport) -> None:
    fake = fake_transport(_sealed(_H("ff 47 00")))
    async with _device(fake) as dev:
        dev._channel.session = Sec2Session(_KEY_H2D, _KEY_D2H)
        with pytest.raises(Sec2RecordError):
            await dev.flash_preload(None)
    assert [frame[:2] for frame in fake.written] == [_H("00 47")]


@pytest.mark.parametrize("unsealed_refusal", [False, True], ids=["silence", "discarded-refusal"])
async def test_flash_info_timeout_reports_discarded_refusal(fake_transport, unsealed_refusal) -> None:
    timeout = BLETimeoutError("No response received within 5s")
    timeout.__cause__ = TimeoutError()
    replies = [_H("ff 47 fe"), timeout] if unsealed_refusal else [timeout]
    fake = fake_transport(replies)
    async with _device(fake) as dev:
        dev._channel.session = Sec2Session(_KEY_H2D, _KEY_D2H)
        with pytest.raises(SlotStoreNotSupportedError) as error:
            await dev.flash_info()
    message = "Image slot store is not supported (no FLASH_INFO reply)"
    if unsealed_refusal:
        assert str(error.value).startswith(f"{message}: {timeout}")
        assert "unsealed refusal ff47fe" in str(error.value)
    else:
        assert str(error.value) == message
    assert [frame[:2] for frame in fake.written] == [_H("00 47")]


async def test_ident_before_paging_can_still_access_the_legacy_store(fake_transport) -> None:
    fake = fake_transport([_H("00 46 09 03 00"), RAW_INFO, FULL_PAGE])
    async with _device(fake) as dev:
        await dev.read_ident()
        assert len(await dev.flash_list()) == 32
    assert fake.written == [_H("00 46"), _H("00 47"), _H("00 48")]


async def test_erase_display_and_preload_requests(fake_transport) -> None:
    fake = fake_transport(
        [RAW_INFO, _H("00 49 03"), RAW_INFO, _H("00 49 ff"), RAW_INFO, _H("00 4b 05"), RAW_INFO, _H("00 4a 03")]
    )
    async with _device(fake) as dev:
        await dev.flash_erase(3)
        await dev.flash_erase()
        await dev.flash_display(5)
        await dev.flash_preload(3)
    assert fake.written == [
        _H(cmd) for cmd in ("00 47", "00 49 03", "00 47", "00 49 ff", "00 47", "00 4b 05", "00 47", "00 4a 03")
    ]
    assert fake.timeouts == [5, 20.4, 5, 32.8, 5, 5, 5, 5]


@pytest.mark.parametrize("slot", [3, None], ids=["one", "all"])
async def test_sd_erase_uses_120_second_floor(fake_transport, slot) -> None:
    index = bytes([slot if slot is not None else 0xFF])
    fake = fake_transport([_INFO_36, _H("00 49") + index])
    async with _device(fake) as dev:
        await dev.flash_erase(slot)
    assert fake.written == [_H("00 47"), _H("00 49") + index]
    assert fake.timeouts == [5, 120]


@pytest.mark.parametrize(
    ("reply", "error"),
    [
        (_sealed(RAW_INFO, _H("00 49 ff"))[1], None),
        (_sealed(RAW_INFO, _H("ff 49 fd"))[1], ClaimModeError),
        (_sealed(RAW_INFO, _H("ff 49 fe"))[1], FrameTooLongError),
        (_sealed(RAW_INFO, _H("ff 49 f3"))[1], Sec2RecordError),
    ],
)
async def test_sec2_erase_all_disambiguates_sealed_ack_and_gate_refusal(fake_transport, reply, error) -> None:
    fake = fake_transport([_sealed(RAW_INFO)[0], reply])
    async with _device(fake) as dev:
        dev._channel.session = Sec2Session(_KEY_H2D, _KEY_D2H)
        if error is None:
            await dev.flash_erase()
        else:
            with pytest.raises(error):
                await dev.flash_erase()
    assert fake.written[-1][:2] + open_h2d(_KEY_H2D, fake.written[-1]) == _H("00 49 ff")


@pytest.mark.parametrize("sealed", [True, False], ids=["sealed-ack", "plaintext-gate"])
async def test_legacy_session_erase_all_requires_sealed_ack(fake_transport, sealed) -> None:
    info, ack = _legacy_sealed(RAW_INFO, _H("00 49 ff"))
    fake = fake_transport([info, ack if sealed else _H("00 49 ff")])
    async with _device(fake) as dev:
        dev._channel.session = LegacySession(_KEY_H2D, _LEGACY_SESSION_ID)
        if sealed:
            await dev.flash_erase()
        else:
            with pytest.raises(IntegrityCheckError):
                await dev.flash_erase()
    assert [decrypt_response(_KEY_H2D, frame) for frame in fake.written] == [(0x47, b""), (0x49, b"\xff")]


@pytest.mark.parametrize("minor", [4, 9, 10])
@pytest.mark.parametrize("pipe", [False, True], ids=["direct", "pipe"])
async def test_successful_store_then_panel_upload_needs_no_disarm(fake_transport, slot_image, minor, pipe) -> None:
    transfer = [_PIPE_ACK, _PIPE_DATA_ACK, _H("00 82"), _H("00 73")] if pipe else _DIRECT_UPLOAD
    fake = fake_transport([_ident(minor), RAW_INFO, _H("00 4a 03"), *transfer, *transfer])
    async with _device(fake, pipe=pipe) as dev:
        assert (await dev.read_ident()).proto_minor == minor
        await dev.store_image(3, slot_image, dither_mode=DitherMode.NONE, compress=False)
        await dev.upload_image(slot_image, dither_mode=DitherMode.NONE, compress=False)
    if pipe:
        tail = _H("f4 00 02 00 00 00")
        writes = [
            _H("00 80 01 00 04 01") + tail,
            _H("00 81 00 a5 27"),
            _H("00 80 01 00 04 08") + tail,
            _H("00 81 00 a5 27"),
        ]
    else:
        writes = _DIRECT_WRITES * 2
    assert fake.written == [_H("00 46"), _H("00 47"), _H("00 4a 03"), *writes]
    assert fake.timeouts[3] == 20.4
    assert fake.timeouts[6] == 130


@pytest.mark.parametrize("compress", [False, True])
async def test_store_image_pipe(fake_transport, slot_image: Image.Image, compress: bool) -> None:
    fake = fake_transport([RAW_INFO, _H("00 4a 07"), _PIPE_ACK, _PIPE_DATA_ACK, _H("00 82"), _H("00 73")])
    async with _device(fake, pipe=True) as dev:
        processed = await dev.store_image(7, slot_image, dither_mode=DitherMode.NONE, compress=compress)
    assert processed.size == (8, 2)
    info, preload, start, data, *end = fake.written
    assert (info, preload) == (_H("00 47"), _H("00 4a 07"))
    assert start == _H("00 80 01") + bytes([compress]) + _H("04 01 f4 00 02 00 00 00")
    # Both firmware PIPE DATA vectors in flash_cmd_test.c, including sequence zero.
    assert data == (_H("00 81 00 18 95 5b aa 0e 00 01 73 00 cd") if compress else _H("00 81 00 a5 27"))
    assert end == ([_H("00 82 00")] if compress else [])
    assert fake.timeouts[2] == 20.4


@pytest.mark.parametrize(
    ("pipe", "start_reply", "error"),
    [
        (False, DIRECT_STORE_REFUSAL, SlotStoreStartError),
        (True, PIPE_STORE_REFUSAL, SlotStoreStartError),
        (False, _H("ff 70 09 00"), PanelBusyError),
        (False, _H("ff 70"), InvalidResponseError),
        (True, _H("ff 80 02 00"), InvalidResponseError),
        (True, _H("ff 80 03 00"), InvalidResponseError),
        (False, OpenDisplayTimeoutError, OpenDisplayTimeoutError),
        (True, OpenDisplayTimeoutError, OpenDisplayTimeoutError),
        (False, _H("00 70 00"), InvalidResponseError),
        (True, _H("00 80 01"), InvalidResponseError),
    ],
)
async def test_failed_armed_start_has_no_retry_or_plain_fallback(fake_transport, slot_image, pipe, start_reply, error):
    fake = fake_transport([RAW_INFO, _H("00 4a 03"), start_reply, RAW_INFO, _H("00 4a 03"), start_reply])
    start = _H("00 80" if pipe else "00 70")
    async with _device(fake, pipe=pipe) as dev:
        for attempt in (1, 2):
            with pytest.raises(error):
                await dev.store_image(3, slot_image)  # compressed START must have no fallback either
            assert [cmd[:2] for cmd in fake.written] == [_H("00 47"), _H("00 4a"), start] * attempt


@pytest.mark.parametrize("arm_reply", [_H("00 4a 03"), OpenDisplayTimeoutError], ids=["lost-start", "lost-arm"])
async def test_uncertain_legacy_arm_blocks_panel_after_disarm_nack(fake_transport, slot_image, arm_reply) -> None:
    initial = [OpenDisplayTimeoutError] if isinstance(arm_reply, bytes) else []
    fake = fake_transport([_ident(9), RAW_INFO, arm_reply, *initial, RAW_INFO, _H("ff 4a"), RAW_INFO, _H("ff 4a")])
    async with _device(fake) as dev:
        await dev.read_ident()
        with pytest.raises(OpenDisplayTimeoutError):
            await dev.store_image(3, slot_image, compress=False)
        assert dev._slots.needs_disarm
        before = len(fake.written)
        for _ in range(2):
            with pytest.raises(SlotStoreNotSupportedError, match="clearance is unconfirmed"):
                await dev.upload_prepared_image((_H("a5 27"), None, slot_image), compress=False)
            assert dev._slots.needs_disarm
    assert fake.written[before:] == [_H("00 47"), _H("00 4a ff")] * 2


@pytest.mark.parametrize(
    ("pipe", "minor", "reply", "error", "pending"),
    [
        (False, None, DIRECT_STORE_REFUSAL, SlotStoreStartError, False),
        (True, None, PIPE_STORE_REFUSAL, SlotStoreStartError, False),
        (False, 10, _H("ff 70"), InvalidResponseError, False),
        (False, 10, _H("ff 70 09 00"), PanelBusyError, False),
        (True, 10, _H("ff 80 02 00"), InvalidResponseError, False),
        (True, 10, _H("ff 80 03 00"), InvalidResponseError, False),
        (False, 9, _H("ff 70"), InvalidResponseError, True),
        (False, None, _H("ff 70"), InvalidResponseError, True),
        (True, 9, _H("ff 80 03 00"), InvalidResponseError, True),
        (False, 10, _H("ff 70 fe"), FrameTooLongError, True),
        (True, 10, _H("ff 80 fd"), ClaimModeError, True),
        (True, 10, _H("00 80 fe"), AuthenticationRequiredError, True),
        (False, 10, _H("00 70 ff"), IntegrityCheckError, True),
        (True, 10, _H("ff 80"), InvalidResponseError, True),
        (True, 10, _H("ff 80 01 00"), InvalidResponseError, True),
        (True, 10, _H("ff 80 03 01"), InvalidResponseError, True),
        (True, 10, OpenDisplayTimeoutError, OpenDisplayTimeoutError, True),
        (False, 10, _H("ff 80 0a 00"), InvalidResponseError, True),
        (False, 10, _H("00 70 00"), InvalidResponseError, True),
        (True, 10, _H("00 80 01"), InvalidResponseError, True),
        (True, 10, _H("00 80 01 10 08 f4 00 02"), InvalidResponseError, True),
    ],
)
async def test_only_start_replies_that_prove_arm_take_clear_belief(
    fake_transport, slot_image, pipe, minor, reply, error, pending
) -> None:
    info = [_ident(minor)] if minor is not None else []
    recovery = [RAW_INFO, _H("00 4a")] if pending else []
    transfer = [_PIPE_ACK, _PIPE_DATA_ACK, _H("00 82"), _H("00 73")] if pipe else _DIRECT_UPLOAD
    fake = fake_transport([*info, RAW_INFO, _H("00 4a 03"), reply, *recovery, *transfer])
    async with _device(fake, pipe=pipe) as dev:
        if info:
            await dev.read_ident()
        with pytest.raises(error):
            await dev.store_image(3, slot_image, compress=False)
        assert dev._slots.needs_disarm is pending
        before = len(fake.written)
        await dev.upload_image(slot_image, dither_mode=DitherMode.NONE, compress=False)
    disarm_writes = [_H("00 47"), _H("00 4a ff")] if pending else []
    panel_writes = [_H("00 80 01 00 04 08 f4 00 02 00 00 00"), _H("00 81 00 a5 27")] if pipe else _DIRECT_WRITES
    assert fake.written[before:] == [*disarm_writes, *panel_writes]


async def test_explicitly_refused_preload_preserves_cleared_arm(fake_transport, slot_image) -> None:
    fake = fake_transport([RAW_INFO, _H("ff 4a"), *_DIRECT_UPLOAD])
    async with _device(fake) as dev:
        with pytest.raises(ProtocolError, match="refused FLASH_PRELOAD"):
            await dev.flash_preload(3)
        await dev.upload_prepared_image((_H("a5 27"), None, slot_image), compress=False)
    assert [cmd[:2] for cmd in fake.written] == [_H(cmd) for cmd in ("00 47", "00 4a", "00 70", "00 71", "00 72")]


async def test_refused_preload_preserves_pending_arm(fake_transport, slot_image) -> None:
    fake = fake_transport([RAW_INFO, _H("00 4a 03"), RAW_INFO, _H("ff 4a"), RAW_INFO, _H("00 4a"), *_DIRECT_UPLOAD])
    async with _device(fake) as dev:
        await dev.flash_preload(3)
        with pytest.raises(ProtocolError, match="refused FLASH_PRELOAD"):
            await dev.flash_preload(4)
        assert dev._slots.needs_disarm
        await dev.upload_image(slot_image, dither_mode=DitherMode.NONE, compress=False)
    assert fake.written == [
        _H("00 47"),
        _H("00 4a 03"),
        _H("00 47"),
        _H("00 4a 04"),
        _H("00 47"),
        _H("00 4a ff"),
        *_DIRECT_WRITES,
    ]


async def test_reconnect_resets_arm_belief(fake_transport, slot_image) -> None:
    fake = fake_transport([RAW_INFO, _H("00 4a 03"), *_DIRECT_UPLOAD])
    dev = _device(fake)
    async with dev:
        await dev.flash_preload(3)
        assert dev._slots.needs_disarm
    async with dev:
        assert not dev._slots.needs_disarm
        await dev.upload_image(slot_image, dither_mode=DitherMode.NONE, compress=False)
    assert fake.written == [_H("00 47"), _H("00 4a 03"), *_DIRECT_WRITES]


@pytest.mark.parametrize(
    ("step", "pipe"), [(0, False), (1, False), (1, True)], ids=["arm", "start-direct", "start-pipe"]
)
async def test_store_cancelled_before_start_ack_requires_disarm(fake_transport, slot_image, step, pipe) -> None:
    transfer = [_PIPE_ACK, _PIPE_DATA_ACK, _H("00 82"), _H("00 73")] if pipe else _DIRECT_UPLOAD
    arm_ack = [_H("00 4a 03")] if step else []
    fake = fake_transport([RAW_INFO, *arm_ack, asyncio.CancelledError, RAW_INFO, _H("00 4a"), *transfer])
    async with _device(fake, pipe=pipe) as dev:
        with pytest.raises(asyncio.CancelledError):
            await dev.store_image(3, slot_image, dither_mode=DitherMode.NONE, compress=False)
        assert dev._slots.needs_disarm
        await dev.upload_image(slot_image, dither_mode=DitherMode.NONE, compress=False)
    if pipe:
        stored_start = [_H("00 80 01 00 04 01 f4 00 02 00 00 00")]
        panel_writes = [_H("00 80 01 00 04 08 f4 00 02 00 00 00"), _H("00 81 00 a5 27")]
    else:
        stored_start = _DIRECT_WRITES[:step]
        panel_writes = _DIRECT_WRITES
    assert fake.written == [
        _H("00 47"),
        _H("00 4a 03"),
        *stored_start,
        _H("00 47"),
        _H("00 4a ff"),
        *panel_writes,
    ]


@pytest.mark.parametrize("minor", [4, 9, 10])
@pytest.mark.parametrize("pipe", [False, True], ids=["direct", "pipe"])
async def test_store_cancelled_during_data_leaves_arm_spent(fake_transport, slot_image, minor, pipe) -> None:
    transfer = [_PIPE_ACK, _PIPE_DATA_ACK, _H("00 82"), _H("00 73")] if pipe else _DIRECT_UPLOAD
    ordinary = fake_transport(transfer)
    async with _device(ordinary, pipe=pipe) as dev:
        await dev.upload_image(slot_image, dither_mode=DitherMode.NONE, compress=False)

    upload_opcodes = [_H("00 80"), _H("00 81")] if pipe else [_H("00 70"), _H("00 71")]
    fake = fake_transport([_ident(minor), RAW_INFO, _H("00 4a 03"), transfer[0], asyncio.CancelledError, *transfer])
    async with _device(fake, pipe=pipe) as dev:
        await dev.read_ident()
        with pytest.raises(asyncio.CancelledError):
            await dev.store_image(3, slot_image, dither_mode=DitherMode.NONE, compress=False)
        assert [frame[:2] for frame in fake.written[-2:]] == upload_opcodes
        assert not dev._slots.needs_disarm
        before = len(fake.written)
        await dev.upload_image(slot_image, dither_mode=DitherMode.NONE, compress=False)
    assert fake.written[before:] == ordinary.written


@pytest.mark.parametrize("step", [1, 2], ids=["data", "end"])
async def test_direct_store_refusal_stops_before_completion_wait(fake_transport, slot_image, step) -> None:
    nack = bytes([0xFF, 0x70 + step])
    fake = fake_transport([RAW_INFO, _H("00 4a 03"), *_DIRECT_UPLOAD[:step], nack, OpenDisplayTimeoutError])
    async with _device(fake) as dev:
        with pytest.raises(InvalidResponseError):
            await dev.store_image(3, slot_image, dither_mode=DitherMode.NONE, compress=False)
        assert not dev._slots.needs_disarm  # START already took the arm
    assert fake.written == [_H("00 47"), _H("00 4a 03"), *_DIRECT_WRITES[: step + 1]]
    assert len(fake.timeouts) == step + 3
    assert 130 not in fake.timeouts


async def test_stored_pipe_does_not_retry_a_lost_data_ack(fake_transport, slot_image) -> None:
    fake = fake_transport([RAW_INFO, _H("00 4a 03"), _PIPE_ACK, OpenDisplayTimeoutError])
    async with _device(fake, pipe=True) as dev:
        with pytest.raises(OpenDisplayTimeoutError):
            await dev.store_image(3, slot_image, compress=True)
    assert [cmd[:2] for cmd in fake.written] == [_H(cmd) for cmd in ("00 47", "00 4a", "00 80", "00 81")]


async def test_stored_pipe_aborts_on_missing_data_without_retransmit(fake_transport, slot_image) -> None:
    # A 9-byte frame leaves six bytes for compressed DATA. The ACK receives seq 1 only.
    fake = fake_transport([RAW_INFO, _H("00 4a 03"), _PIPE_ACK, _H("00 81 01 00 00 00 00")], max_frame=9)
    async with _device(fake, pipe=True) as dev:
        with pytest.raises(ProtocolError, match="device reported missing DATA"):
            await dev.store_image(3, slot_image, dither_mode=DitherMode.NONE, compress=True)
    assert fake.written == [
        _H("00 47"),
        _H("00 4a 03"),
        _H("00 80 01 01 04 01 09 00 02 00 00 00"),
        _H("00 81 00 18 95 5b aa 0e 00"),
        _H("00 81 01 01 73 00 cd"),
    ]


@pytest.mark.parametrize(
    ("pipe", "completion", "error"),
    [
        (False, _H("00 74"), ProtocolError),
        (False, _H("ff 72"), ProtocolError),
        (True, _H("ff 82"), ProtocolError),
        (True, OpenDisplayTimeoutError, OpenDisplayTimeoutError),
    ],
)
async def test_store_requires_completion_even_after_end_ack(
    fake_transport, slot_image, pipe, completion, error
) -> None:
    transfer = [_PIPE_ACK, _PIPE_DATA_ACK, _H("00 82")] if pipe else _DIRECT_UPLOAD[:-1]
    fake = fake_transport([RAW_INFO, _H("00 4a 03"), *transfer, completion])
    async with _device(fake, pipe=pipe) as dev:
        with pytest.raises(error, match="FLASH_LIST"):
            await dev.store_image(3, slot_image, compress=False)
    assert fake.timeouts[-1] == 130


async def test_store_holds_the_command_lock_through_completion(fake_transport, slot_image) -> None:
    fake = fake_transport([RAW_INFO, _H("00 4a 03"), *_DIRECT_UPLOAD, RAW_INFO])
    async with _device(fake) as dev:
        await asyncio.gather(dev.store_image(3, slot_image, compress=False), dev.flash_info())
    assert fake.written[-1] == _H("00 47")
    assert len(fake.written) == 6
