"""MsdWakeInfo block (structs 2.24) decode, config slot, and wake tracking."""

import pytest

from opendisplay import (
    WakeCause,
    WakeTracker,
    decode_sleep_span,
    decode_wake_cause,
    decode_wake_info,
    encode_sleep_span,
    parse_advertisement,
)
from opendisplay.models.config import PowerOption

INDEX = 6
UNKNOWN_SPAN = 0xFFFF


def _adv(
    cause: int | None = None,
    *,
    until: int = 0xFF,
    span: int = UNKNOWN_SPAN,
    reboot_flag: bool = False,
):
    dynamic = bytearray(11)
    if cause is not None:
        dynamic[INDEX : INDEX + 4] = bytes([cause, until, span & 0xFF, span >> 8])
    status = 0x02 if reboot_flag else 0x00
    return parse_advertisement(bytes(dynamic) + bytes([124, 0x90, status]))


def _power(index: int, *, enabled: bool = True) -> PowerOption:
    data = bytearray(30)
    data[7] = PowerOption.SLEEP_FLAG_ADV_WAKE_INFO if enabled else 0
    data[26] = index
    return PowerOption.from_bytes(bytes(data))


class TestDecode:
    @pytest.mark.parametrize(
        ("raw", "expected"),
        [
            (0, WakeCause.UNKNOWN),
            (1, WakeCause.POWER_ON),
            (2, WakeCause.TIMER),
            (3, WakeCause.BUTTON),
            (4, WakeCause.RTC_POWER_ON),
            (7, WakeCause.WATCHDOG),
            (9, WakeCause.NFC_FIELD),
            (12, WakeCause.UNKNOWN),  # reserved value
            (15, WakeCause.OTHER),
            (0x34, WakeCause.RTC_POWER_ON),  # flags in the high nibble
        ],
    )
    def test_cause(self, raw, expected):
        assert decode_wake_cause(raw) is expected

    @pytest.mark.parametrize(
        ("raw", "seconds"),
        [
            (0x0000, 0),
            (600, 600),
            (0x7FFF, 32767),
            (0x8000 | 1440, 86400),
            (0x8000 | 10080, 604800),
            (0xFFFF, None),
        ],
    )
    def test_sleep_span(self, raw, seconds):
        assert decode_sleep_span(raw) == seconds

    @pytest.mark.parametrize("seconds", [0, 1, 600, 32767, 32768, 65535, 604800])
    def test_sleep_span_round_trip_rounds_up(self, seconds):
        decoded = decode_sleep_span(encode_sleep_span(seconds))
        assert decoded is not None
        assert seconds <= decoded < seconds + 60

    def test_sleep_span_never_encodes_unknown(self):
        assert encode_sleep_span(2**32) == 0xFFFE
        assert encode_sleep_span(None) == UNKNOWN_SPAN

    def test_block(self):
        info = decode_wake_info(bytes([0x24, 17, 0x58, 0x02]))
        assert info.cause is WakeCause.RTC_POWER_ON
        assert info.sleep_override
        assert not info.external_power
        assert info.seconds_until_sleep == 17
        assert info.sleep_seconds == 600

    def test_not_sleeping(self):
        info = decode_wake_info(bytes([0x11, 0xFF, 0xFF, 0xFF]))
        assert info.external_power
        assert info.seconds_until_sleep is None
        assert info.sleep_seconds is None

    def test_short_block_rejected(self):
        with pytest.raises(ValueError):
            decode_wake_info(bytes(3))

    def test_advertisement_block_must_fit(self):
        adv = _adv(2, until=10, span=600)
        info = adv.wake_info(INDEX)
        assert info is not None
        assert info.seconds_until_sleep == 10
        assert adv.wake_info(8) is None  # 8 + 4 > 11
        assert adv.wake_info(-1) is None

    def test_unconfigured_advertisement_has_none(self):
        adv = parse_advertisement(b"\xff" * 11 + bytes([124, 0x90, 0]))
        assert adv.wake_info(0) is None

    def test_legacy_advertisement_has_none(self):
        legacy = parse_advertisement(bytes([0x02, 0x36, 0x00, 0x6C, 0x00, 0xC3, 0x01, 0x55, 0x0F, 0x16, 0x4D]))
        assert legacy.wake_info(0) is None


class TestConfigSlot:
    def test_flag_clear_is_off(self):
        """Configs from before the field existed (flag and byte 0) publish nothing."""
        assert _power(0, enabled=False).published_wake_info_byte_index is None
        assert _power(3, enabled=False).published_wake_info_byte_index is None

    def test_index_zero_is_valid(self):
        assert _power(0).published_wake_info_byte_index == 0
        assert _power(7).published_wake_info_byte_index == 7

    def test_block_must_fit(self):
        assert _power(8).published_wake_info_byte_index is None
        assert _power(0xFF).published_wake_info_byte_index is None

    def test_raw_byte_round_trips(self):
        assert _power(5).wake_info_byte_index == 5
        assert _power(5).reserved[0] == 5


class TestWakeTrackerWithBlock:
    def test_first_advertisement_only_primes(self):
        tracker = WakeTracker(INDEX)
        assert tracker.update("AA", _adv(4), timestamp=0.0) is None
        assert tracker.current("AA") == "rtc_power_on"

    def test_same_window_no_event(self):
        tracker = WakeTracker(INDEX)
        tracker.update("AA", _adv(4, until=20), timestamp=0.0)
        assert tracker.update("AA", _adv(4, until=10), timestamp=10.0) is None

    def test_repeat_cause_after_gap_is_new_wake(self):
        tracker = WakeTracker(INDEX, gap_seconds=60)
        tracker.update("AA", _adv(4), timestamp=0.0)
        event = tracker.update("AA", _adv(4, until=19, span=900), timestamp=900.0)
        assert event is not None
        assert (event.cause, event.previous_cause, event.reason) == ("rtc_power_on", "rtc_power_on", "gap")
        assert event.info is not None
        assert event.info.sleep_seconds == 900

    def test_cause_change_without_gap(self):
        tracker = WakeTracker(INDEX)
        tracker.update("AA", _adv(4), timestamp=0.0)
        event = tracker.update("AA", _adv(1, reboot_flag=True), timestamp=5.0)
        assert event is not None
        assert (event.cause, event.reason) == ("power_on", "cause_changed")

    def test_reboot_edge_same_cause(self):
        tracker = WakeTracker(INDEX)
        tracker.update("AA", _adv(1, reboot_flag=False), timestamp=0.0)
        event = tracker.update("AA", _adv(1, reboot_flag=True), timestamp=5.0)
        assert event is not None
        assert event.reason == "rebooted"
        assert tracker.update("AA", _adv(1, reboot_flag=True), timestamp=6.0) is None

    def test_touch_bridges_a_connection(self):
        """Silence while the host is connected is not a sleep."""
        tracker = WakeTracker(INDEX, gap_seconds=60)
        tracker.update("AA", _adv(4), timestamp=0.0)
        tracker.touch("AA", timestamp=50.0)
        tracker.touch("AA", timestamp=100.0)
        assert tracker.update("AA", _adv(4), timestamp=130.0) is None

    def test_per_address_and_reset(self):
        tracker = WakeTracker(INDEX)
        tracker.update("AA", _adv(4), timestamp=0.0)
        assert tracker.update("BB", _adv(2), timestamp=1.0) is None
        tracker.reset("AA")
        assert tracker.current("AA") is None
        assert tracker.update("AA", _adv(1), timestamp=2.0) is None


class TestWakeTrackerRebootFlag:
    """No wake-info block: the cause comes from the reboot flag."""

    def test_prime_from_flag(self):
        tracker = WakeTracker()
        tracker.update("AA", _adv(reboot_flag=False), timestamp=0.0)
        assert tracker.current("AA") == "scheduled"

    def test_scheduled_wake_after_gap(self):
        tracker = WakeTracker(gap_seconds=60)
        tracker.update("AA", _adv(reboot_flag=False), timestamp=0.0)
        event = tracker.update("AA", _adv(reboot_flag=False), timestamp=900.0)
        assert event is not None
        assert (event.cause, event.reason) == ("scheduled", "gap")
        assert event.info is None

    def test_restart_after_gap(self):
        tracker = WakeTracker(gap_seconds=60)
        tracker.update("AA", _adv(reboot_flag=False), timestamp=0.0)
        event = tracker.update("AA", _adv(reboot_flag=True), timestamp=900.0)
        assert event is not None
        assert event.cause == "restart"

    def test_flag_cleared_by_connection_keeps_cause(self):
        """The firmware clears the flag on the first connection inside the window."""
        tracker = WakeTracker(gap_seconds=60)
        tracker.update("AA", _adv(reboot_flag=False), timestamp=0.0)
        tracker.update("AA", _adv(reboot_flag=True), timestamp=900.0)
        assert tracker.update("AA", _adv(reboot_flag=False), timestamp=905.0) is None
        assert tracker.current("AA") == "restart"

    def test_mid_window_flag_rise_is_restart(self):
        tracker = WakeTracker()
        tracker.update("AA", _adv(reboot_flag=False), timestamp=0.0)
        event = tracker.update("AA", _adv(reboot_flag=True), timestamp=5.0)
        assert event is not None
        assert (event.cause, event.reason) == ("restart", "rebooted")
