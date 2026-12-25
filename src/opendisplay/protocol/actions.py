"""Wire codecs for the action table and its commands."""

from collections import Counter
from collections.abc import Callable, Sequence
from struct import Struct
from struct import error as StructError

from ..exceptions import ActionRunnerNotSupportedError, ConfigParseError, InvalidResponseError
from ..models.actions import ActionEffect, ActionEntry, ActionEntryFlags, ActionInfo, ActionStep, ActionTrigger
from ..models.panel_drive import PACKET_TYPE_ACTION_TABLE, LengthPrefixedPacket
from ..models.stores import PACKET_TYPE_STORE_BINDINGS
from .commands import CommandCode
from .config_crc import require_config_crc
from .config_parser import PACKET_TYPE_WIFI_CONFIG, WIFI_CONFIG_LEGACY_SIZE, iter_config_packets
from .config_serializer import MAX_CONFIG_SIZE, calculate_config_crc

_ENTRY = Struct("<BBHBB")
_STEP = Struct("<BBBB")
_MAX_STEPS = 8
_PANEL_CANDIDATE_TYPES = (0xB4, 0xB5)
ACTION_INFO_MIN_PROTO_MINOR = 4


def _trigger(value: int) -> ActionTrigger | int:
    try:
        return ActionTrigger(value)
    except ValueError:
        return value


def _effect(value: int) -> ActionEffect | int:
    try:
        return ActionEffect(value)
    except ValueError:
        return value


def parse_action_table(body: bytes) -> tuple[ActionEntry, ...]:
    """Decode a 0xB2 body, refusing to return an editable partial table."""
    entries = []
    faults = []
    offset = 0
    while offset < len(body):
        remaining = len(body) - offset
        if remaining < _ENTRY.size:
            faults.append(f"{remaining} trailing bytes at offset {offset}")
            break
        length, trigger, arg, flags, count = _ENTRY.unpack_from(body, offset)
        if not _ENTRY.size <= length <= remaining:
            faults.append(f"invalid entry length {length} at offset {offset}")
            break
        end = offset + length
        if count > _MAX_STEPS:
            faults.append(f"too many steps ({count}) at offset {offset}")
        elif length != _ENTRY.size + _STEP.size * count:
            faults.append(f"length {length} disagrees with step count {count} at offset {offset}")
        else:
            steps = tuple(
                ActionStep(_effect(effect), arg0, arg1, delay)
                for effect, arg0, arg1, delay in _STEP.iter_unpack(body[offset + _ENTRY.size : end])
            )
            entries.append(ActionEntry(_trigger(trigger), arg, ActionEntryFlags(flags), steps))
        offset = end
    if faults:
        raise ConfigParseError(f"Cannot edit malformed 0xB2 action table ({'; '.join(faults)})")
    return tuple(entries)


def serialize_action_table(entries: Sequence[ActionEntry]) -> bytes:
    """Encode a 0xB2 body, preserving unknown trigger, effect and flag values."""
    body = bytearray()
    try:
        for entry in entries:
            count = len(entry.steps)
            if count > _MAX_STEPS:
                raise ValueError(f"An action entry can have at most {_MAX_STEPS} steps")
            body += _ENTRY.pack(_ENTRY.size + _STEP.size * count, entry.trigger, entry.trigger_arg, entry.flags, count)
            for step in entry.steps:
                body += _STEP.pack(step.effect, step.arg0, step.arg1, step.delay_cs)
    except StructError as err:
        raise ValueError(f"Action entry or step field is out of range ({err})") from err
    return bytes(body)


def added_store_action_steps(previous: Sequence[ActionEntry], updated: Sequence[ActionEntry]) -> tuple[ActionStep, ...]:
    """Identify qualified steps in new or changed entries, excluding preserved entries."""
    old = Counter(
        entry for entry in previous if any(step.effect == ActionEffect.DISPLAY_STORE_SLOT for step in entry.steps)
    )
    steps = []
    for entry in updated:
        qualified = [step for step in entry.steps if step.effect == ActionEffect.DISPLAY_STORE_SLOT]
        if qualified:
            if old[entry]:
                old[entry] -= 1
            else:
                steps.extend(qualified)
    return tuple(steps)


def _config_packets(raw: bytes) -> list[bytes]:
    if len(raw) < 5:
        raise ConfigParseError("Config is too short to contain an action table")
    body = raw[3:-2]
    packets = [packet for packet_type, packet in iter_config_packets(body) if packet_type is not None]
    if sum(map(len, packets)) != len(body):
        raise ConfigParseError("Cannot locate the action table in a config with an unparsed tail")
    if packets and packets[-1][1] == PACKET_TYPE_WIFI_CONFIG and len(packets[-1]) == 2 + WIFI_CONFIG_LEGACY_SIZE:
        raise ConfigParseError(
            "Action tables require the full-size 0x26 WiFi packet. This config has a short WiFi packet."
        )
    return packets


def _first_action_table(packets: Sequence[bytes]) -> tuple[int, tuple[ActionEntry, ...] | None]:
    for index, packet in enumerate(packets):
        if packet[1] == PACKET_TYPE_ACTION_TABLE and len(packet) > LengthPrefixedPacket.HEADER_SIZE:
            return index, parse_action_table(packet[LengthPrefixedPacket.HEADER_SIZE :])
    return len(packets), None


def action_table_from_config(raw: bytes) -> tuple[ActionEntry, ...] | None:
    """Read the first non-empty 0xB2 from a stored config container."""
    return _first_action_table(_config_packets(raw))[1]


def edit_action_table_config(
    raw: bytes,
    edit: Callable[[tuple[ActionEntry, ...] | None], Sequence[ActionEntry] | None],
    *,
    uid: bytes | None = None,
) -> bytes:
    """Edit only the singleton action-table packet of a stored config container.

    ``uid`` is the display's, needed to check the CRC of a claimed display's config.

    Raises:
        ConfigParseError: If the config does not match its CRC or cannot be edited safely.
    """
    packets = edit_action_packets(raw, edit, uid=uid)
    return raw if packets is None else serialize_action_config(raw, packets)


def edit_action_packets(
    raw: bytes,
    edit: Callable[[tuple[ActionEntry, ...] | None], Sequence[ActionEntry] | None],
    *,
    uid: bytes | None = None,
) -> list[bytes] | None:
    """Return the edited packets before write policy is applied, or None for a no-op."""
    packets = _config_packets(raw)
    require_config_crc(raw, uid)
    first_table, current = _first_action_table(packets)
    entries = edit(current)
    new_packets = [packet for packet in packets if packet[1] != PACKET_TYPE_ACTION_TABLE]
    if entries is not None:
        first_candidate = next(
            (i for i, packet in enumerate(packets) if packet[1] in _PANEL_CANDIDATE_TYPES), len(packets)
        )
        number = packets[first_table][0] if first_table < len(packets) else 0
        table = LengthPrefixedPacket(number, PACKET_TYPE_ACTION_TABLE, serialize_action_table(entries))
        # The bounded firmware index must see the action table before any panel candidates.
        insertion = sum(
            packet[1] != PACKET_TYPE_ACTION_TABLE for packet in packets[: min(first_table, first_candidate)]
        )
        new_packets.insert(insertion, table.to_bytes())
    if new_packets == packets:
        return None
    # Old readers can stop at 0xB6. They must see every baseline record first.
    new_packets.sort(key=lambda packet: packet[1] == PACKET_TYPE_STORE_BINDINGS)
    # Sorting can restore the original order when an empty table preceded the bindings.
    return None if new_packets == packets else new_packets


def serialize_action_config(raw: bytes, packets: Sequence[bytes]) -> bytes:
    """Wrap the final packets with the original version byte, size and write CRC."""
    body = raw[2:3] + b"".join(packets)
    size = len(body) + 4  # length and CRC
    if size > MAX_CONFIG_SIZE:
        raise ValueError(f"Config size {size} bytes exceeds maximum {MAX_CONFIG_SIZE} bytes")
    data = size.to_bytes(2, "little") + body
    return data + calculate_config_crc(data).to_bytes(2, "little")


def build_action_fire_command(host_id: int) -> bytes:
    """Build FIRE with an ID whose ACK cannot collide with a plaintext refusal."""
    if not 0 <= host_id <= 0xFD:
        raise ValueError("Action host ID must be between 0 and 253")
    return bytes([0, CommandCode.ACTION_FIRE, host_id])


def _check_action_support(data: bytes, command: CommandCode) -> None:
    if data == bytes([0xFF, command]):
        raise ActionRunnerNotSupportedError(f"Action runner is not supported ({command.name} refused)")


def parse_action_info(data: bytes) -> ActionInfo:
    """Read the legacy or current ACTION_INFO fields, ignoring unknown extensions."""
    _check_action_support(data, CommandCode.ACTION_INFO)
    if len(data) < 9 or data[:2] != bytes([0, CommandCode.ACTION_INFO]):
        raise InvalidResponseError(f"Invalid ACTION_INFO response: {data.hex(' ')}")
    entries, active, inactive, rejected, trigger, fire_count = data[2:8]
    temp = int.from_bytes(data[8:9], "little", signed=True)
    tables = data[9] if len(data) >= 10 else None
    return ActionInfo(entries, active, inactive, rejected, _trigger(trigger), fire_count, temp, tables)


def validate_action_fire_response(data: bytes, request: bytes) -> None:
    """Check that FIRE acknowledged and echoed the requested host ID."""
    _check_action_support(data, CommandCode.ACTION_FIRE)
    if data != request:
        raise InvalidResponseError(f"Invalid ACTION_FIRE response: {data.hex(' ')}")
