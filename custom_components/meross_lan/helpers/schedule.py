"""
Weekly schedule of Meross thermostats (MtsClimate) managed through HomeAssistant
Schedule helpers:
- conversion between the helper format and the native Schedule/ScheduleB payload
- MtsSchedule: the device schedule parser
- ScheduleHelperSelect: links a helper and syncs it (one-way) to the device, with
  its status sensor (ScheduleSyncSensor) and the pull/push buttons
- get_schedule/set_schedule/sync_schedule entity services

Helper format (schedule.get_schedule, meross_lan.set_schedule), times as strings
("HH:MM[:SS[.ffffff]]", "24:00" meaning end of day) or datetime.time (time.max):

    {"monday": [{"from": "06:30", "to": "08:00", "data": {"temperature": 21.5}}]}

Native format: one scaled °C value per key ([minutes, heat, cool] on the mts300),
each day summing to 1440 minutes:

    {"mon": [[duration_minutes, temperature_scaled], ...], ..., "sun": [...]}
"""

import asyncio
from collections.abc import Mapping
import dataclasses
from datetime import time
import inspect
import json
import math
import re
from typing import TYPE_CHECKING, override

from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import Platform
from homeassistant.core import SupportsResponse, callback
from homeassistant.exceptions import (
    HomeAssistantError,
    ServiceValidationError,
    Unauthorized,
    UnknownUser,
)
from homeassistant.helpers import config_validation as cv, entity_registry as er
from homeassistant.helpers.event import (
    async_track_state_added_domain,
    async_track_state_change_event,
    async_track_state_removed_domain,
)
from homeassistant.helpers.restore_state import RestoredExtraData
from homeassistant.helpers.start import async_at_started
from homeassistant.util.unit_conversion import TemperatureConverter

try:  # HA core 2024.8
    from homeassistant.helpers.event import async_track_state_report_event
except ImportError:
    async_track_state_report_event = None

try:  # HA core 2025.10
    from homeassistant.helpers.service import async_register_platform_entity_service
except ImportError:
    async_register_platform_entity_service = None

try:
    # HA core 2026.9 introduced probatio in place of voluptuous
    import probatio as vol
except ImportError:
    import voluptuous as vol

from .. import const as mlc
from ..button import Button
from ..const import hac
from ..merossclient.device.handler import NamespaceParser
from ..merossclient.protocol import const as mc, namespaces as mn
from ..select import SelectEntity
from ..sensor import EnumSensorEntity

if TYPE_CHECKING:
    from collections.abc import Collection, Iterable, Sequence
    from typing import Any, Callable

    from homeassistant.core import (
        Context,
        Event,
        HomeAssistant,
        ServiceCall,
        ServiceResponse,
    )
    from homeassistant.helpers.collection import DictStorageCollection

    from ..climate import MtsClimate
    from ..merossclient.protocol import types as mt

    HelperScheduleType = Mapping[str, Sequence[Mapping[str, Any]] | None]
    NativeEntryType = list[int]
    NativeDayType = list[NativeEntryType]
    NativeScheduleType = dict[str, NativeDayType]
    NativeMappingType = Mapping[str, Any]
    # aligned block: (begin, end, raw "HH:MM-HH:MM" range, scaled values)
    BlockType = tuple[int, int, str, list[Any]]


MTS_SCHEDULE_WEEKDAY = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")
HA_SCHEDULE_WEEKDAY = (
    "monday",
    "tuesday",
    "wednesday",
    "thursday",
    "friday",
    "saturday",
    "sunday",
)
MINUTES_PER_DAY = 1440

KEY_FROM = "from"
KEY_TO = "to"
KEY_DATA = "data"
KEY_TEMPERATURE = "temperature"
KEY_HEAT = "heat"
KEY_COOL = "cool"

_TIME_RE = re.compile(r"^([0-9]{1,2}):([0-9]{2})(?::([0-9]{2})(?:\.([0-9]{1,6}))?)?$")


class ScheduleValidationError(ValueError):
    """A schedule (helper or native) that can't be converted. Programming errors
    (inconsistent limits) raise plain ValueError."""


@dataclasses.dataclass(slots=True)
class CompileResult:
    """The native schedule (the 7 mts weekdays) and the adjustments made."""

    native: "NativeScheduleType"
    warnings: list[str]


def _fmt(minutes: float) -> str:
    """Format minutes since midnight as "HH:MM" ("HH:MM:SS" if not whole).
    1440 is rendered as "24:00"."""
    total_seconds = int(round(minutes * 60))
    h, rem = divmod(total_seconds, 3600)
    m, s = divmod(rem, 60)
    return f"{h:02d}:{m:02d}" if not s else f"{h:02d}:{m:02d}:{s:02d}"


def _fmt_range(begin: float, end: float) -> str:
    return f"{_fmt(begin)}-{_fmt(end)}"


def _round_half_up(value: float) -> int:
    return math.floor(value + 0.5)


def _round_to_unit(minutes: float, unit_time: int) -> int:
    """Rounds minutes to the nearest multiple of unit_time (ties go up)."""
    return _round_half_up(minutes / unit_time) * unit_time


def _to_grid(celsius: float, scale: int, device_fahrenheit: bool) -> int:
    """celsius on the device grid, scaled: the nearest 0.5 °C or, on a °F
    device, the nearest whole °F converted to °C and truncated to the device
    scale (as the devices store it: 75 °F is 2388 at scale 100)."""
    if device_fahrenheit:
        fahrenheit = _round_half_up(celsius * 1.8 + 32)
        return math.trunc((fahrenheit - 32) * 5 * scale / 9)
    return _round_half_up(celsius * 2) * scale // 2


def _to_helper_unit(
    scaled: int, scale: int, fahrenheit: bool, device_fahrenheit: bool = False
) -> float:
    """A device (scaled °C) value in the helper unit (°C or °F): the whole °F a
    °F device grid point represents or else the shortest decimal (up to 2
    digits) converting back to the same scaled value."""
    value = scaled / scale * 1.8 + 32 if fahrenheit else scaled / scale
    if fahrenheit and device_fahrenheit:
        whole = _round_half_up(value)
        if _to_grid((whole - 32) / 1.8, scale, True) == scaled:
            return float(whole)
    for digits in (0, 1):
        rounded = round(value, digits)
        celsius = (rounded - 32) / 1.8 if fahrenheit else rounded
        if _round_half_up(celsius * scale) == scaled:
            return rounded
    return round(value, 2)


def normalize_time(value: "Any") -> float:
    """(Fractional) minutes since midnight of a "HH:MM[:SS[.ffffff]]" string or a
    datetime.time, end of day ("24:00", time.max) being 1440. Raises
    ScheduleValidationError."""
    if isinstance(value, time):
        h, m, s, us = value.hour, value.minute, value.second, value.microsecond
    elif isinstance(value, str) and (match := _TIME_RE.match(value.strip())):
        hour, minute, second, fraction = match.groups()
        h, m, s = int(hour), int(minute), int(second or 0)
        us = int((fraction or "0").ljust(6, "0"))
        if (h, m, s, us) == (24, 0, 0, 0):
            return float(MINUTES_PER_DAY)
        if h > 23 or m > 59 or s > 59:
            raise ScheduleValidationError(f"Invalid time value: {value!r}")
    else:
        raise ScheduleValidationError(f"Invalid time value: {value!r}")
    if (h, m, s, us) == (23, 59, 59, 999999):
        # time.max is how HA represents 24:00
        return float(MINUTES_PER_DAY)
    return h * 60 + m + s / 60 + us / 60_000_000


def normalize_temperature(
    value: "Any",
    *,
    scale: int,
    min_temp: float,
    max_temp: float,
    fahrenheit: bool = False,
    device_fahrenheit: bool = False,
    keep: "Collection[int]" = (),
) -> tuple[int, str | None]:
    """Converts a temperature (number or numeric string, °F with fahrenheit) to the
    device scaled °C, rounded to the device grid (see _to_grid) unless its exact
    value is in keep, then clamped to [min_temp, max_temp]. Returns (scaled,
    warning), warning None when it reads back (as decompile_schedule does) as the
    input. Raises ScheduleValidationError."""
    try:
        if isinstance(value, bool):
            raise TypeError
        temperature = float(value)
        celsius = (temperature - 32) / 1.8 if fahrenheit else temperature
        # rounding raises ValueError for nan, OverflowError for inf/huge values
        result = _round_half_up(celsius * scale)
        if result not in keep:
            result = _to_grid(celsius, scale, device_fahrenheit)
    except (TypeError, ValueError, OverflowError):
        raise ScheduleValidationError(f"Invalid temperature: {value!r}") from None
    result = max(
        _round_half_up(min_temp * scale),
        min(_round_half_up(max_temp * scale), result),
    )
    adjusted = _to_helper_unit(result, scale, fahrenheit, device_fahrenheit)
    if adjusted == temperature:
        return result, None
    return result, f"temperature {temperature:g} adjusted to {adjusted:g}"


def compile_schedule(
    helper: "HelperScheduleType",
    *,
    scale: int,
    min_temp: float,
    max_temp: float,
    unit_time: int = 15,
    entry_count_max: int = 0,
    entry_count_min: int = 0,
    keys: "Sequence[str]" = (KEY_TEMPERATURE,),
    fahrenheit: bool = False,
    device_fahrenheit: bool = False,
    off_values: "Sequence[int] | None" = None,
    keep: "Collection[int]" = (),
) -> CompileResult:
    """
    Compiles an HA schedule helper into the native device payload: every block is
    an entry (equal ones are not merged) and the time not covered by any block (gaps,
    missing or empty days) is off, an entry carrying off_values (default: max_temp
    for 'cool', min_temp else). Block boundaries are rounded to the nearest
    unit_time (ties up: touching blocks keep touching, zero-length ones are dropped),
    temperatures as normalize_temperature does (helper values in °F with
    fahrenheit). Days over entry_count_max (0: unlimited) raise, those under
    entry_count_min are padded with zero-duration entries. With several keys
    (mts300 heat/cool) a missing value is carried forward (see _carry_forward) and
    heat must be below cool.
    """
    if unit_time < 1 or MINUTES_PER_DAY % unit_time:
        raise ValueError(
            f"unit_time must be a divisor of {MINUTES_PER_DAY}: {unit_time}"
        )
    if min_temp > max_temp:
        raise ValueError("min_temp cannot exceed max_temp")
    if off_values is None:
        off_values = [
            _round_half_up((max_temp if key == KEY_COOL else min_temp) * scale)
            for key in keys
        ]

    for key in helper:
        if key not in HA_SCHEDULE_WEEKDAY:
            raise ScheduleValidationError(f"Unknown weekday '{key}'")

    warnings: list[str] = []
    temp_kwargs = {
        "scale": scale,
        "min_temp": min_temp,
        "max_temp": max_temp,
        "fahrenheit": fahrenheit,
        "device_fahrenheit": device_fahrenheit,
        "keep": keep,
    }
    week = {
        day: _parse_day(
            day,
            helper.get(day) or (),
            keys=keys,
            unit_time=unit_time,
            temp_kwargs=temp_kwargs,
            warnings=warnings,
        )
        for day in HA_SCHEDULE_WEEKDAY
    }
    if not any(week.values()):
        raise ScheduleValidationError("the schedule has no blocks")
    if len(keys) > 1:
        # invalid blocks raise: fewer blocks kept means some were dropped
        dropped = sum(len(b or ()) for b in helper.values()) > sum(
            map(len, week.values())
        )
        note = f" (blocks shorter than {unit_time} minutes are dropped)"
        _carry_forward(week, keys, warnings, note if dropped else "")
    if tuple(keys) == (KEY_HEAT, KEY_COOL):
        for day, blocks in week.items():
            for _, _, rng, values in blocks:
                if values[0] >= values[1]:
                    heat, cool = (
                        _to_helper_unit(v, scale, fahrenheit, device_fahrenheit)
                        for v in values
                    )
                    raise ScheduleValidationError(
                        f"{day}: block {rng}: {KEY_HEAT} {heat:g} must be below "
                        f"{KEY_COOL} {cool:g}",
                    )
    native: NativeScheduleType = {
        mts_day: _compile_day(
            ha_day,
            week[ha_day],
            off_values,
            entry_count_max=entry_count_max,
            entry_count_min=entry_count_min,
        )
        for ha_day, mts_day in zip(HA_SCHEDULE_WEEKDAY, MTS_SCHEDULE_WEEKDAY)
    }
    return CompileResult(native, warnings)


def _parse_day(
    day: str,
    blocks: "Iterable[Any]",
    *,
    keys: "Sequence[str]",
    unit_time: int,
    temp_kwargs: "dict[str, Any]",
    warnings: list[str],
) -> "list[BlockType]":
    """Parses and validates the blocks of a single (HA named) weekday, then aligns
    them to unit_time. Returns the blocks kept, sorted by time. Missing values
    (multi-key mode only) are None."""
    parsed: list[tuple[float, float, str, list[Any]]] = []
    for index, block in enumerate(blocks):
        if (
            not isinstance(block, Mapping)
            or KEY_FROM not in block
            or KEY_TO not in block
        ):
            raise ScheduleValidationError(
                f"{day}: block #{index} must contain '{KEY_FROM}' and '{KEY_TO}'",
            )
        data = block.get(KEY_DATA)
        if not isinstance(data, Mapping):
            data = {}
        try:
            begin = normalize_time(block[KEY_FROM])
            end = normalize_time(block[KEY_TO])
            rng = _fmt_range(begin, end)
            values: list[int | None] = []
            for key in keys:
                if (value := data.get(key)) is None:
                    if len(keys) == 1:
                        raise ScheduleValidationError(f"no '{key}' value")
                    values.append(None)
                    continue
                scaled, warning = normalize_temperature(value, **temp_kwargs)
                if warning:
                    label = f"{key} " if len(keys) > 1 else ""
                    warnings.append(f"{day}: block {rng}: {label}{warning}")
                values.append(scaled)
        except ScheduleValidationError as e:
            raise ScheduleValidationError(f"{day}: block #{index}: {e}") from None
        if begin >= end:
            raise ScheduleValidationError(
                f"{day}: block {rng} must end after it starts "
                "(blocks cannot cross midnight)",
            )
        parsed.append((begin, end, rng, values))

    # rounding is monotonic so it cannot introduce overlaps: check the raw times
    parsed.sort(key=lambda b: (b[0], b[1]))
    for prev, cur in zip(parsed, parsed[1:]):
        if cur[0] < prev[1]:
            raise ScheduleValidationError(
                f"{day}: blocks {prev[2]} and {cur[2]} overlap"
            )

    result: list[BlockType] = []
    for begin, end, rng, values in parsed:
        r_begin = _round_to_unit(begin, unit_time)
        r_end = _round_to_unit(end, unit_time)
        if r_begin == r_end:
            warnings.append(
                f"{day}: block {rng} shorter than {unit_time} minutes dropped"
            )
            continue
        if r_begin != begin or r_end != end:
            warnings.append(
                f"{day}: block {rng} aligned to {_fmt_range(r_begin, r_end)} "
                f"({unit_time} minutes granularity)"
            )
        result.append((r_begin, r_end, rng, values))
    return result


def _carry_forward(
    week: "dict[str, list[BlockType]]",
    keys: "Sequence[str]",
    warnings: list[str],
    note: str,
):
    """Multi-key mode: a block missing a key takes the value of the previous kept
    block in time (monday wraps to sunday). Raises ScheduleValidationError
    ('note' appended) when no block carries the key."""
    timeline = [values for day in HA_SCHEDULE_WEEKDAY for *_, values in week[day]]
    for i, key in enumerate(keys):
        # the week wraps: the last value of the week precedes monday
        current = next(
            (values[i] for values in reversed(timeline) if values[i] is not None),
            None,
        )
        if current is None:
            raise ScheduleValidationError(
                f"no block in the week has a '{key}' value{note}"
            )
        count = 0
        for values in timeline:
            if values[i] is None:
                values[i] = current
                count += 1
            else:
                current = values[i]
        if count:
            plural = "s" if count > 1 else ""
            warnings.append(f"{key} carried forward into {count} block{plural}")


def _compile_day(
    day: str,
    blocks: "list[BlockType]",
    off_values: "Sequence[int]",
    *,
    entry_count_max: int,
    entry_count_min: int,
) -> "NativeDayType":
    """Builds the native entries of a single (HA named) weekday: one per aligned
    block and one carrying off_values per uncovered span."""
    entries: NativeDayType = []
    cursor = 0
    for begin, end, _, values in blocks:
        if begin > cursor:
            entries.append([begin - cursor, *off_values])
        entries.append([end - begin, *values])
        cursor = end
    if cursor < MINUTES_PER_DAY:
        entries.append([MINUTES_PER_DAY - cursor, *off_values])

    if entry_count_max and len(entries) > entry_count_max:
        raise ScheduleValidationError(
            f"{day}: {len(entries)} slots exceed the device limit of "
            f"{entry_count_max} (gaps take a slot each, blocks with the same "
            "temperature count separately)",
        )
    for _ in range(entry_count_min - len(entries)):
        entries.append([0, *entries[0][1:]])
    return entries


def decompile_schedule(
    native: "NativeMappingType",
    *,
    scale: int,
    keys: "Sequence[str]" = (KEY_TEMPERATURE,),
    fahrenheit: bool = False,
    device_fahrenheit: bool = False,
    off_values: "Sequence[int] | None" = None,
) -> "dict[str, list[dict[str, Any]]]":
    """
    Converts the weekdays of a native payload to the helper format ("HH:MM" times,
    values in °C or, with fahrenheit, °F: see _to_helper_unit). Every entry is a
    block except zero-duration ones and, with off_values, off entries (gaps): an
    off entry following another one stays a block (two gaps would compile to one
    entry), as all do when the week would have no blocks. Raises
    ScheduleValidationError for malformed payloads.
    """
    off = None if off_values is None else list(off_values)
    shape = f"[minutes, {', '.join(keys)}]"
    result: dict[str, list[dict[str, Any]]] = {}
    for ha_day, mts_day in zip(HA_SCHEDULE_WEEKDAY, MTS_SCHEDULE_WEEKDAY):
        if mts_day not in native:
            continue
        day_entries = native[mts_day]
        if not isinstance(day_entries, (list, tuple)):
            raise ScheduleValidationError(f"{mts_day}: entries must be a list")
        blocks = result[ha_day] = []
        cursor = 0
        previous = None
        for index, entry in enumerate(day_entries):
            if not (
                isinstance(entry, (list, tuple))
                and len(entry) == 1 + len(keys)
                and all(type(value) is int for value in entry)
            ):
                raise ScheduleValidationError(
                    f"{mts_day}: entry #{index} is not {shape}"
                )
            duration, *values = entry
            if duration < 0 or cursor + duration > MINUTES_PER_DAY:
                raise ScheduleValidationError(
                    f"{mts_day}: entry #{index} has an invalid duration {duration}",
                )
            if duration == 0:
                continue
            begin, cursor = cursor, cursor + duration
            gap = values == off and previous != off
            previous = values
            if gap:
                continue
            blocks.append(
                {
                    KEY_FROM: _fmt(begin),
                    KEY_TO: _fmt(cursor),
                    KEY_DATA: {
                        key: _to_helper_unit(
                            value, scale, fahrenheit, device_fahrenheit
                        )
                        for key, value in zip(keys, values)
                    },
                }
            )
        if day_entries and cursor != MINUTES_PER_DAY:
            raise ScheduleValidationError(
                f"{mts_day}: entries cover {cursor} minutes "
                f"instead of {MINUTES_PER_DAY}",
            )
    if off is not None and not any(result.values()):
        # only off entries: kept as blocks
        return decompile_schedule(
            native,
            scale=scale,
            keys=keys,
            fahrenheit=fahrenheit,
            device_fahrenheit=device_fahrenheit,
        )
    return result


def _native_week(
    native: "NativeMappingType", merge: bool
) -> "list[NativeDayType | None]":
    """The 7 mts weekdays of a native payload (None when missing) without zero
    (or negative) duration entries and, with merge, with consecutive entries
    carrying equal values merged."""
    week: list[NativeDayType | None] = []
    for day in MTS_SCHEDULE_WEEKDAY:
        if (entries := native.get(day)) is not None:
            result: NativeDayType = []
            for duration, *values in entries:
                if duration <= 0:
                    continue
                if merge and result and result[-1][1:] == values:
                    result[-1][0] += duration
                else:
                    result.append([duration, *values])
            entries = result
        week.append(entries)
    return week


def native_equal(a: "NativeMappingType", b: "NativeMappingType") -> bool:
    """
    True when two native payloads run the same schedule: their 7 mts weekdays
    are compared ignoring padding and borders between entries with equal values
    (other keys like channel/section/id are ignored; a weekday present on one
    side only makes them different).
    """
    return _native_week(a, True) == _native_week(b, True)


def native_same(a: "NativeMappingType", b: "NativeMappingType") -> bool:
    """
    True when two native payloads carry the same entries: like native_equal but
    split entries with equal values differ from a single one.
    """
    return _native_week(a, False) == _native_week(b, False)


SCHEDULE_DOMAIN = "schedule"
SCHEDULE_SERVICE_GET = "get_schedule"
READBACK_DELAY = 1
"""Delay (s) before querying a stale schedule again (see async_write_schedule)."""


class ScheduleWriteError(HomeAssistantError):
    """The schedule write request failed (not a device rejection): retried."""


class MtsSchedule(NamespaceParser):
    """The device weekly schedule (climate.SCHEDULE_NS) and its limits. Not an
    entity: shut down with its climate."""

    if TYPE_CHECKING:
        ns_value: Mapping[str, Any]
        """Empty while not known (e.g. device offline)."""
        _schedule_unit_time: int
        _schedule_entry_count_max: int
        _schedule_entry_count_min: int
        """Entries per day (0: no check)."""
        state_callback: Callable[[], Any] | None
        """Invoked on every schedule update or loss and on every climate flush."""

    _INIT__schedule_unit_time = 15
    _INIT__schedule_entry_count_max = 0
    _INIT__schedule_entry_count_min = 0
    _AUTO_INIT = (
        "_schedule_unit_time",
        "_schedule_entry_count_max",
        "_schedule_entry_count_min",
        "state_callback",
    )
    _AUTO_DESTROY = ("state_callback",)
    # Final (never mixed-in) so we fix the slots
    __slots__ = NamespaceParser._calc_slots(*_AUTO_INIT, *_AUTO_DESTROY)

    def __init__(self, climate: "MtsClimate", /):
        ns = climate.SCHEDULE_NS
        super().__init__(climate.id, climate.parent, ns=ns, index=climate.index)
        climate.shutdown_broadcast.add(self.shutdown)
        api = climate.parent.parent
        async_register_services(api.hass)
        # the calendar entity formerly exposing the schedule
        ent_reg = api.entity_registry
        if entity_id := ent_reg.async_get_entity_id(
            Platform.CALENDAR,
            mlc.DOMAIN,
            f"{climate.parent.id}_{climate.index.slug}_{ns.key}",
        ):
            ent_reg.async_remove(entity_id)

    @property
    def limits(self) -> "dict[str, int]":
        """The device schedule limits (named as the compile_schedule kwargs)."""
        return {
            "unit_time": self._schedule_unit_time,
            "entry_count_max": self._schedule_entry_count_max,
            "entry_count_min": self._schedule_entry_count_min,
        }

    def flush_state(self):
        if self.state_callback:
            self.state_callback()

    def set_unavailable(self):
        """Device offline: the schedule is unknown, its limits are kept."""
        self.ns_value = self._INIT_ns_value
        self.flush_state()

    @override
    def __call__(self, payload: "mt.JsonMapping", /):
        if len(payload) < len(self.ns_value):
            # partial update: the device PUSH only carries the updated day
            payload = self.ns_value | payload  # type: ignore
            if payload == self.ns_value:
                return
        elif not self.ns_value and any(d not in payload for d in MTS_SCHEDULE_WEEKDAY):
            # partial update while the schedule is not known: wait for the polled one
            return
        self.ns_value = payload
        if mc.KEY_SECTION in payload:
            # mts200/mts960 entries per day (TODO: check if they accept fewer)
            self._schedule_entry_count_min = self._schedule_entry_count_max = payload[
                mc.KEY_SECTION
            ]
        self.flush_state()


class ScheduleSyncSensor(EnumSensorEntity):
    """Diagnostic sensor reporting the state of the schedule helper -> device sync."""

    if TYPE_CHECKING:
        native_value: str

    STATE_OFF = "off"
    STATE_PENDING = "pending"
    STATE_SYNCED = "synced"
    STATE_DRIFT = "drift"
    STATE_ERROR = "error"

    ATTR_HELPER = "helper"
    ATTR_REASON = "reason"
    ATTR_WARNINGS = "warnings"

    _INIT_entity_key = "schedule_sync"
    _INIT_native_value = STATE_OFF
    _INIT_extra_state_attributes = dict

    # HA core entity attributes:
    _attr_available = True
    _attr_entity_category = EnumSensorEntity.EntityCategory.DIAGNOSTIC
    _attr_icon = "mdi:calendar-sync"
    _unrecorded_attributes = frozenset((ATTR_WARNINGS, ATTR_REASON))

    options: list[str] = [
        STATE_OFF,
        STATE_PENDING,
        STATE_SYNCED,
        STATE_DRIFT,
        STATE_ERROR,
    ]

    _AUTO_INIT = ("extra_state_attributes",)
    __slots__ = _AUTO_INIT

    # interface: self
    def update_status(
        self,
        state: str,
        /,
        *,
        reason: str | None = None,
        warnings: "Iterable[str]" = (),
        helper: str | None = None,
    ):
        """Sets the sync status (empty attributes are removed) and flushes it when
        changed."""
        attrs = {
            key: value
            for key, value in (
                (self.ATTR_HELPER, helper),
                (self.ATTR_REASON, reason),
                (self.ATTR_WARNINGS, list(warnings)),
            )
            if value
        }
        if state != self.native_value or attrs != self.extra_state_attributes:
            self.native_value = state
            self.extra_state_attributes = attrs
            self.flush_state()


class ScheduleHelperSelect(SelectEntity.RestoreEntity, SelectEntity):
    """
    Lists the HA Schedule helpers to link one to the thermostat and syncs it: the
    linked helper is compiled and written to the device when selected and when it
    changes. A device schedule changed elsewhere is flagged (drift), not enforced.
    """

    if TYPE_CHECKING:
        climate: "MtsClimate"
        _sync_lock: asyncio.Lock
        _unsubs: list[Callable[[], None]]
        _helper_unsubs: list[Callable[[], None]]
        _sync_gen: int
        """Bumped when the link is stopped/restarted: a run bails out after any
        await when it changed (superseded)."""
        _last_helper_native: dict[str, Any] | None
        """The compiled helper last written (and confirmed) or adopted: the drift
        check reference. None until synced."""
        _last_helper: str | None
        """The helper content (json) last synced or adopted: edited when it differs."""
        _last_inputs: tuple | None
        """The _compile_inputs of the reference."""
        _ha_fahrenheit: bool | None
        """The HA unit (°F) of the reference: helper values carry no unit."""
        _last_warnings: tuple[str, ...]
        _adopt: bool
        """set_schedule was called: the helper, as next read, is not written."""
        _retry_reason: str | None
        """Why the run was deferred to the retry timer (REASON_* or write error)."""
        _force_pending: bool
        """The deferred run was a forced one (sync_schedule)."""
        _status: tuple[str, str | None]
        """The (state, reason) last sent to the sync sensor."""

    _INIT_entity_key = "schedule_helper"
    SYNC_DELAY = 2
    """Debounce delay before syncing after a helper change/(re)selection."""
    RETRY_DELAY = 60
    """Retry delay of a deferred run (see _retry_reason)."""
    REASON_OFFLINE = "device offline"
    REASON_UNKNOWN = "device schedule not yet known"
    REASON_WRITING = "writing the schedule to the device"
    REASON_CONFIRM = "waiting for device confirmation"
    REASON_DRIFT = "device schedule differs from the linked helper"
    REASON_HA_UNIT = (
        "Home Assistant unit system changed: edit the helper temperatures, or press "
        "'Sync schedule to device' to write them as they are"
    )

    # HA core entity attributes:
    _attr_available = True
    _attr_icon = "mdi:calendar-sync"

    _INIT__sync_gen = 0
    _INIT__last_warnings = ()
    _INIT__adopt = False
    _INIT__force_pending = False
    _INIT__status = (ScheduleSyncSensor.STATE_OFF, None)
    _AUTO_INIT = (
        "_sync_gen",
        "_last_helper_native",
        "_last_helper",
        "_last_inputs",
        "_ha_fahrenheit",
        "_last_warnings",
        "_adopt",
        "_retry_reason",
        "_force_pending",
        "_status",
    )
    _AUTO_DESTROY = ("climate",)
    __slots__ = (
        "_sync_lock",
        "_unsubs",
        "_helper_unsubs",
        *_AUTO_INIT,
        *_AUTO_DESTROY,
    )

    def __init__(self, climate: "MtsClimate", /):
        self.climate = climate
        self._sync_lock = asyncio.Lock()
        self._unsubs = []
        self._helper_unsubs = []
        super().__init__(climate)
        # (released at the schedule shutdown)
        climate.schedule.state_callback = self._on_schedule_state

    @override
    async def async_shutdown(self):
        self._stop()
        await super().async_shutdown()

    @override
    async def async_added_to_hass(self):
        if not self.current_option and (
            restore_data := self._async_get_restored_data()
        ):
            self.current_option = restore_data.state.state
            extra_data = restore_data.extra_data
            data = extra_data.as_dict() if extra_data else {}
            if isinstance(reference := data.get("reference"), dict):
                self._last_helper_native = reference
            if isinstance(helper := data.get("helper"), str):
                self._last_helper = helper
            if isinstance(inputs := data.get("inputs"), (list, tuple)):
                self._last_inputs = tuple(inputs)
            if isinstance(fahrenheit := data.get("fahrenheit"), bool):
                self._ha_fahrenheit = fahrenheit
        # (the state is 'unknown', and stored as such, while the link isn't listed)
        self.options = self._build_options()
        # runs now or once HA started (before super: its flush is then a no-op)
        self._unsubs.append(async_at_started(self.hass, self._setup_options))
        await super().async_added_to_hass()

    @override
    async def async_will_remove_from_hass(self):
        self._stop()
        if self.parent.config_entry.state is ConfigEntryState.LOADED:
            # removed (e.g. disabled), not unloaded: no sync anymore
            self.climate.sensor_schedule_sync.update_status(
                ScheduleSyncSensor.STATE_OFF
            )
        await super().async_will_remove_from_hass()

    @property
    @override
    def extra_restore_state_data(self):
        return RestoredExtraData(
            {
                "reference": self._last_helper_native,
                "helper": self._last_helper,
                "inputs": self._last_inputs,
                "fahrenheit": self._ha_fahrenheit,
            }
        )

    # interface: SelectEntity
    @override
    async def async_select_option(self, option: str):
        self.update_option(option)
        self._sync_start(True)

    # interface: self
    @property
    def linked_helper(self) -> str | None:
        """The entity_id of the linked schedule helper (None when not linked)."""
        option = self.current_option
        if option in (
            None,
            hac.STATE_OFF,
            hac.STATE_UNKNOWN,
            hac.STATE_UNAVAILABLE,
        ):
            return None
        return option

    async def async_sync(self, force: bool = False) -> tuple[str, str | None]:
        """Runs a (serialized) sync pass: the compiled linked helper is written when
        changed or, with force, anyway (overwriting drift). Returns the resulting
        status (state, reason)."""
        async with self._sync_lock:
            # a pending (debounced/retry) run is superseded by this one
            self.cancel_callback(self.async_sync)
            force = force or self._force_pending
            self._retry_reason = None
            self._force_pending = False
            gen = self._sync_gen
            try:
                await self._async_sync(gen, force)
                return self._status
            except (ScheduleValidationError, HomeAssistantError) as error:
                reason = str(error)
            except Exception as error:
                # programming error: logged, the status only points to the log
                self.log_exception(self.WARNING, error, "schedule sync")
                reason = "unexpected error (see log)"
            if not self._stale(gen):
                # (the log dedupe is by message and args: name the thermostat)
                self.log(
                    self.WARNING,
                    "Schedule sync failed for %s: %s",
                    self.climate.entity_id,
                    reason,
                    timeout=14400,
                )
                self._update_status(ScheduleSyncSensor.STATE_ERROR, reason=reason)
            return self._status

    async def async_write(self, native: "Mapping[str, Any]", /):
        """Writes a compiled schedule to the device (set_schedule service) serialized
        with the sync runs. set_schedule wins: the linked helper is then adopted
        (replacing any pending run), not written."""
        async with self._sync_lock:
            gen = self._sync_gen
            await async_write_schedule(self.climate, native)
            if self.linked_helper and not self._stale(gen):
                self._force_pending = False
                self._adopt = True
                self.schedule_callback(0, self.async_sync)

    async def async_push(self):
        """'Sync schedule to device' (button, sync_schedule): writes the linked helper
        now, even when unchanged. Raises when not linked, not written (a deferred run
        is retried) or not kept."""
        if not self.hass_connected:
            raise HomeAssistantError("The schedule helper select is disabled")
        if not self.linked_helper:
            raise ServiceValidationError("No schedule helper linked to this thermostat")
        state, reason = await self.async_sync(force=True)
        if state == ScheduleSyncSensor.STATE_ERROR:
            raise HomeAssistantError(reason or "Schedule sync failed")
        if state == ScheduleSyncSensor.STATE_DRIFT:
            raise HomeAssistantError("The device did not keep the written schedule")
        if (
            state == ScheduleSyncSensor.STATE_PENDING
            and self._retry_reason != self.REASON_CONFIRM
        ):
            # deferred or superseded (link changed or entity removed meanwhile)
            raise HomeAssistantError(
                f"{reason or 'Schedule sync superseded'}, sync will be retried"
            )

    async def async_pull(self, context: "Context | None" = None, /):
        """'Sync schedule from device' (button): copies the device schedule into the
        linked helper (keeping its name and icon) or into a new one, then linked. Like
        helper editing in HA, reserved to admin users (or no user, e.g. automations).
        Raises HomeAssistantError."""
        if not self.hass_connected:
            raise HomeAssistantError("The schedule helper select is disabled")
        hass = self.hass
        if context and context.user_id:
            user = await hass.auth.async_get_user(context.user_id)
            if user is None:
                raise UnknownUser(context=context)
            if not user.is_admin:
                raise Unauthorized(context=context)
        storage = _helper_storage(hass)
        climate = self.climate
        schedule = climate.schedule
        async with self._sync_lock:
            if not climate.available:
                raise HomeAssistantError("Device offline")
            try:
                await schedule.handler_ns.async_get(schedule.index)
            except Exception as error:
                raise HomeAssistantError(
                    f"unable to read the device schedule: {error}"
                ) from error
            # the helper storage format ("HH:MM:SS")
            days = {
                day: [
                    block
                    | {KEY_FROM: f"{block[KEY_FROM]}:00", KEY_TO: f"{block[KEY_TO]}:00"}
                    for block in blocks
                ]
                for day, blocks in helper_schedule(
                    climate, schedule_compile_kwargs(climate, hass)
                ).items()
            }
            if entity_id := self.linked_helper:
                entry = er.async_get(hass).async_get(entity_id)
                if not (entry and (item := storage.data.get(entry.unique_id))):
                    raise HomeAssistantError(
                        f"{entity_id} is not a helper created in the UI: "
                        "it can't be written"
                    )
                # the update replaces the whole item
                keep = {k: item[k] for k in (hac.CONF_NAME, hac.CONF_ICON) if k in item}
                await storage.async_update_item(item[hac.CONF_ID], keep | days)
                return
            device = self.device_entry
            name = f"{device.name_by_user or device.name} schedule"  # type: ignore
            item = await storage.async_create_item({hac.CONF_NAME: name, **days})
        # the helper entity is registered by now
        entity_id = er.async_get(hass).async_get_entity_id(
            SCHEDULE_DOMAIN, SCHEDULE_DOMAIN, item[hac.CONF_ID]
        )
        if not entity_id:
            raise HomeAssistantError(f"helper {item[hac.CONF_NAME]} not found")
        if self.hass_connected:  # not removed (e.g. disabled) meanwhile
            await self.async_select_option(entity_id)

    async def _async_read_helper(self, entity_id: str, /) -> "Mapping[str, Any]":
        """The helper schedule (schedule.get_schedule). Raises HomeAssistantError."""
        try:
            response = await self.hass.services.async_call(
                SCHEDULE_DOMAIN,
                SCHEDULE_SERVICE_GET,
                {hac.ATTR_ENTITY_ID: entity_id},
                blocking=True,
                return_response=True,
            )
            return response[entity_id]  # type: ignore[index]
        except (HomeAssistantError, KeyError, TypeError) as error:
            raise HomeAssistantError(f"unable to read {entity_id}: {error}") from error

    async def _async_sync(self, gen: int, force: bool, /):
        if self._stale(gen):
            return
        if not (entity_id := self.linked_helper):
            self._update_status(ScheduleSyncSensor.STATE_OFF)
            return
        # read first: helper errors are reported also while the device is offline
        ha_schedule = await self._async_read_helper(entity_id)
        if self._stale(gen):
            return
        helper = json.dumps(ha_schedule, default=str, sort_keys=True)
        if self._adopt:
            # set_schedule wins: the helper as it is now counts as synced and
            # its next compile becomes the reference
            self._adopt = False
            self._last_helper = helper
            self._last_helper_native = None
        edited = helper != self._last_helper
        climate = self.climate
        if not climate.available:
            return self._retry(self.REASON_OFFLINE, force)
        if not climate.schedule_limits_known():
            return self._retry(self.REASON_UNKNOWN, force)

        kwargs = schedule_compile_kwargs(climate, self.hass)
        inputs = _compile_inputs(climate)
        if self._last_inputs and self._last_inputs[0] != inputs[0]:
            # device unit switched: every value moves to the new grid
            kwargs["keep"] = ()
        fahrenheit = kwargs["fahrenheit"]
        if self._ha_fahrenheit not in (None, fahrenheit) and not (edited or force):
            # the helper values now read in the other unit
            raise HomeAssistantError(self.REASON_HA_UNIT)
        result = compile_schedule(ha_schedule, **kwargs)
        native = result.native
        warnings = tuple(result.warnings)

        reference = self._last_helper_native
        device = climate.schedule.ns_value
        if force or not (
            # already on the device (entry by entry: moved borders are written)
            native_same(native, device)
            # compiles as at the last sync
            or (reference and native_same(native, reference))
            # not edited: adopted (set_schedule) or drifted, which is not enforced
            or not (edited or (reference and native_equal(device, reference)))
        ):
            self._update_status(
                ScheduleSyncSensor.STATE_PENDING,
                reason=self.REASON_WRITING,
                warnings=warnings,
            )
            try:
                confirmed = await async_write_schedule(climate, native)
            except ScheduleWriteError as error:
                if not self._stale(gen):
                    self._retry(str(error), force)
                return
            if self._stale(gen):
                return
            if not confirmed:
                # the retry writes again unless the device schedule matches by then
                return self._retry(self.REASON_CONFIRM)
        self._last_helper_native = native
        self._last_helper = helper
        self._last_inputs = inputs
        self._ha_fahrenheit = fahrenheit
        self._last_warnings = warnings
        self._check_device_state()

    def _stale(self, gen: int, /) -> bool:
        """True when the sync run started at 'gen' was superseded (link stopped or
        changed) or the entity was removed: the run must not touch any state."""
        return gen != self._sync_gen or not self.hass_connected

    def _retry(self, reason: str, force: bool = False, /):
        """Defers the run to the retry timer (status pending)."""
        self._retry_reason = reason
        self._force_pending = force
        self.schedule_callback(self.RETRY_DELAY, self.async_sync)
        self._update_status(ScheduleSyncSensor.STATE_PENDING, reason=reason)

    def _check_device_state(self):
        """Sets the status to synced or drift comparing (native_equal) the device
        schedule with the reference, when both are known."""
        reference = self._last_helper_native
        ns_value = self.climate.schedule.ns_value
        if not (reference and ns_value):
            return
        if native_equal(ns_value, reference):
            self._update_status(
                ScheduleSyncSensor.STATE_SYNCED, warnings=self._last_warnings
            )
        else:
            self._update_status(
                ScheduleSyncSensor.STATE_DRIFT,
                reason=self.REASON_DRIFT,
                warnings=self._last_warnings,
            )

    def _on_schedule_state(self):
        """Called on every schedule or climate flush: keep it cheap."""
        with self.exception_warning("schedule state check"):
            if not self._helper_unsubs:  # not syncing
                return
            climate = self.climate
            ready = climate.available and climate.schedule_limits_known()
            if self._retry_reason in (self.REASON_OFFLINE, self.REASON_UNKNOWN):
                if ready:
                    self.schedule_callback(0, self.async_sync)
            elif (
                self._retry_reason or self._status[0] == ScheduleSyncSensor.STATE_ERROR
            ):
                # left to the retry timer or (error) to the next helper change: a
                # run now would repeat on every climate update
                pass
            elif ready and self._last_inputs not in (None, _compile_inputs(climate)):
                # the run writes if the compiled helper changed (not over drift)
                self.schedule_callback(0, self.async_sync)
            elif self._status[1] != self.REASON_WRITING:
                self._check_device_state()

    # link management
    def _build_options(self):
        """The schedule helpers in HA: a missing linked helper stays listed (and
        linked) so that the sync reports it and recovers when it comes back."""
        options = [
            hac.STATE_OFF,
            *sorted(self.hass.states.async_entity_ids(SCHEDULE_DOMAIN)),
        ]
        if (linked_helper := self.linked_helper) and (linked_helper not in options):
            options.append(linked_helper)
        return options

    @callback
    def _setup_options(self, *_):
        hass = self.hass
        # keep the options updated when schedule helpers are added/removed
        self._unsubs.append(
            async_track_state_added_domain(
                hass, SCHEDULE_DOMAIN, self._on_helpers_changed
            )
        )
        self._unsubs.append(
            async_track_state_removed_domain(
                hass, SCHEDULE_DOMAIN, self._on_helpers_changed
            )
        )
        self.options = self._build_options()
        if not self.linked_helper:
            self.current_option = hac.STATE_OFF
        self.flush_state()
        # restoring the link: keep the restored reference
        self._sync_start(False)

    @callback
    def _on_helpers_changed(self, event: "Event[Any]", /):
        """A schedule helper was added to/removed from HA: refresh the options."""
        if (options := self._build_options()) != self.options:
            self.options = options
            self.flush_state()

    def _update_status(self, state: str, /, **kwargs: "Any"):
        """Forwards a status update to the sync sensor adding the linked helper."""
        self._status = (state, kwargs.get("reason"))
        kwargs.setdefault("helper", self.linked_helper)
        self.climate.sensor_schedule_sync.update_status(state, **kwargs)

    def _sync_start(self, write: bool, /):
        """(Re)starts the sync of the linked helper. With write=False (link restored)
        a helper still compiling to the restored reference is not written."""
        self._sync_stop()
        if write:
            self._last_helper_native = None
            self._last_helper = None
            self._ha_fahrenheit = None
            self._adopt = False
        self._last_warnings = ()
        if not (entity_id := self.linked_helper):
            self._update_status(ScheduleSyncSensor.STATE_OFF)
            return
        self._helper_unsubs = [
            track(self.hass, entity_id, self._on_helper_event)
            for track in (
                async_track_state_change_event,
                async_track_state_report_event,
            )
            if track
        ]
        self._update_status(ScheduleSyncSensor.STATE_PENDING)
        self.schedule_callback(self.SYNC_DELAY, self.async_sync)

    def _sync_cancel(self):
        """Cancels the pending run and supersedes the one in progress (if any)."""
        self._sync_gen += 1
        self._retry_reason = None
        self._force_pending = False
        self.cancel_callback(self.async_sync)

    def _sync_stop(self):
        """Stops the sync controller: runs and helper subscriptions."""
        self._sync_cancel()
        for unsub in self._helper_unsubs:
            unsub()
        self._helper_unsubs = []

    def _stop(self):
        """Stops everything (entity removal/shutdown)."""
        self._sync_stop()
        for unsub in self._unsubs:
            unsub()
        self._unsubs = []

    @callback
    def _on_helper_event(self, event: "Event[Any]", /):
        if event.data["new_state"] is None:
            # keep the subscriptions: the helper might come back (e.g. YAML reload)
            self._sync_cancel()
            self._update_status(
                ScheduleSyncSensor.STATE_ERROR,
                reason=f"{self.linked_helper} was removed from Home Assistant",
            )
            return
        # debounced: every helper edit (and the helper own state transitions
        # at block boundaries) lands here
        self.schedule_callback(self.SYNC_DELAY, self.async_sync)


class SchedulePullButton(Button):
    """'Sync schedule from device' (see ScheduleHelperSelect.async_pull)."""

    _attr_entity_category = Button.EntityCategory.CONFIG
    _attr_icon = "mdi:calendar-import"

    __slots__ = ()

    def __init__(self, select: ScheduleHelperSelect, /):
        async def _async_press():
            # the press context (who pressed it) for the admin check
            await select.async_pull(self._context)

        super().__init__(
            select.climate, entity_key="schedule_pull", async_press=_async_press
        )


class SchedulePushButton(Button):
    """'Sync schedule to device' (see ScheduleHelperSelect.async_push)."""

    _attr_entity_category = Button.EntityCategory.CONFIG
    _attr_icon = "mdi:calendar-export"

    __slots__ = ()

    def __init__(self, select: ScheduleHelperSelect, /):
        super().__init__(
            select.climate, entity_key="schedule_push", async_press=select.async_push
        )


def schedule_device_fahrenheit(climate: "MtsClimate", /) -> bool | None:
    """True when the thermostat displays °F (Appliance.Control.TempUnit), None
    while not known. Devices without it (e.g. hub valves) are °C only."""
    try:
        handler = climate.parent.ns_handlers[mn.Appliance_Control_TempUnit]
        unit = handler.parsers[climate.index].ns_value  # type: ignore
    except (KeyError, AttributeError):
        return False
    return None if unit is None else unit == mc.TEMPUNIT_FAHRENHEIT


def _compile_inputs(climate: "MtsClimate", /) -> tuple:
    """The device state feeding the compile besides its schedule and limits."""
    return (
        schedule_device_fahrenheit(climate),
        climate.min_temp,
        climate.max_temp,
        *climate.schedule_off_values(),
    )


def schedule_compile_kwargs(
    climate: "MtsClimate", hass: "HomeAssistant", /
) -> "dict[str, Any]":
    """The compile_schedule kwargs of the climate in the HA unit system, keeping
    the values the device holds or held at the last sync."""
    fahrenheit = hass.config.units.temperature_unit == hac.UnitOfTemperature.FAHRENHEIT
    keep = {
        value
        for native in (
            climate.schedule.ns_value,
            climate.select_schedule_helper._last_helper_native or {},
        )
        for day in MTS_SCHEDULE_WEEKDAY
        for entry in native.get(day, ())
        for value in entry[1:]
    }
    return {
        "scale": climate.temperature_scale,
        "min_temp": climate.min_temp,
        "max_temp": climate.max_temp,
        "keys": climate.SCHEDULE_KEYS,
        "fahrenheit": fahrenheit,
        "device_fahrenheit": bool(schedule_device_fahrenheit(climate)),
        "off_values": climate.schedule_off_values(),
        "keep": keep,
        **climate.schedule.limits,
    }


def helper_schedule(
    climate: "MtsClimate", kwargs: "Mapping[str, Any]", /
) -> "dict[str, list[dict[str, Any]]]":
    """The device schedule in the helper format, off entries as gaps (it compiles
    back to it). Raises HomeAssistantError when not known or not supported."""
    if not (ns_value := climate.schedule.ns_value):
        raise HomeAssistantError("Schedule not available yet")
    try:
        return decompile_schedule(
            ns_value,
            scale=kwargs["scale"],
            keys=kwargs["keys"],
            fahrenheit=kwargs["fahrenheit"],
            device_fahrenheit=kwargs["device_fahrenheit"],
            off_values=kwargs["off_values"],
        )
    except ScheduleValidationError as error:
        # device data, not user input
        raise HomeAssistantError(f"Unsupported device schedule: {error}") from error


def _helper_storage(hass: "HomeAssistant", /) -> "DictStorageCollection":
    """The storage collection of the UI schedule helpers. HA has no public API to
    write helpers: it is reached through the schedule/create websocket command."""
    try:
        handler = hass.data["websocket_api"]["schedule/create"][0]
        return inspect.unwrap(handler).__self__.storage_collection
    except (KeyError, AttributeError, TypeError) as error:
        raise HomeAssistantError(
            "schedule helpers can't be written (schedule integration not loaded "
            "or unsupported Home Assistant version)"
        ) from error


async def async_write_schedule(
    climate: "MtsClimate", native: "Mapping[str, Any]", /
) -> bool:
    """Writes a compiled schedule and queries it back. Raises ScheduleWriteError
    when the request fails, HomeAssistantError when the device rejects it. Returns
    False when only the confirmation query failed."""
    schedule = climate.schedule
    payload = dict(native)
    if (pre := schedule.ns_value.get("pre")) is not None:
        # mts300: echo its 'pre' block unchanged (unconfirmed whether needed)
        payload["pre"] = pre
    try:
        response = await schedule.async_request_payload(payload)
    except Exception as error:
        raise ScheduleWriteError(f"device write failed: {error}") from error
    if response.method == mc.METHOD_ERROR:
        raise HomeAssistantError(
            f"device rejected the schedule: {response.payload.get(mc.KEY_ERROR)}"
        )
    # a device still reporting the old schedule is queried once more (else drift
    # until its next update)
    try:
        await schedule.handler_ns.async_get(schedule.index)
        if not native_same(schedule.ns_value, native):
            await asyncio.sleep(READBACK_DELAY)
            await schedule.handler_ns.async_get(schedule.index)
    except Exception as error:
        climate.log(
            climate.WARNING,
            "Unable to query the device schedule after writing it (%s)",
            error,
        )
        return False
    return True


# Entity services (HA core 2025.10) targeting the meross_lan climate entities. HA
# skips the unavailable (offline) ones: set_schedule and sync_schedule do nothing
# on them while get_schedule fails (no response).
ATTR_SCHEDULE = "schedule"

_BLOCK_SCHEMA = {
    vol.Required(KEY_FROM): cv.string,
    vol.Required(KEY_TO): cv.string,
    vol.Optional(KEY_DATA): dict,
}
# a missing day is off (see compile_schedule)
SET_SCHEDULE_SCHEMA = {
    vol.Required(ATTR_SCHEDULE): {
        vol.Optional(day): [_BLOCK_SCHEMA] for day in HA_SCHEDULE_WEEKDAY
    }
}


async def async_service_get_schedule(
    entity: "MtsClimate", call: "ServiceCall", /
) -> "ServiceResponse":
    if not entity.schedule_limits_known():  # e.g. the device unit
        raise HomeAssistantError("Schedule not available yet")
    kwargs = schedule_compile_kwargs(entity, entity.hass)
    celsius = hac.UnitOfTemperature.CELSIUS
    fahrenheit = hac.UnitOfTemperature.FAHRENHEIT
    ha_unit = fahrenheit if kwargs["fahrenheit"] else celsius
    limits = {
        # in the HA unit (as the schedule values)
        "min_temp": round(
            TemperatureConverter.convert(kwargs["min_temp"], celsius, ha_unit), 2
        ),
        "max_temp": round(
            TemperatureConverter.convert(kwargs["max_temp"], celsius, ha_unit), 2
        ),
        # the device grid the values are rounded to
        "device_unit": fahrenheit if kwargs["device_fahrenheit"] else celsius,
        "keys": list(kwargs["keys"]),
        "unit_time": kwargs["unit_time"],
        "entry_count_max": kwargs["entry_count_max"],
    }
    select = entity.select_schedule_helper
    return {
        ATTR_SCHEDULE: helper_schedule(entity, kwargs),  # type: ignore[dict-item]
        "limits": limits,
        # a select removed from HA (e.g. disabled) keeps its option but doesn't sync
        "linked_helper": select.linked_helper if select.hass_connected else None,
    }


async def async_service_set_schedule(
    entity: "MtsClimate", call: "ServiceCall", /
) -> "ServiceResponse":
    if not entity.schedule_limits_known():
        raise HomeAssistantError("Schedule not available yet")
    try:
        result = compile_schedule(
            call.data[ATTR_SCHEDULE], **schedule_compile_kwargs(entity, entity.hass)
        )
    except ScheduleValidationError as error:
        raise ServiceValidationError(str(error)) from error
    await entity.select_schedule_helper.async_write(result.native)
    return {"warnings": list(result.warnings)}


async def async_service_sync_schedule(entity: "MtsClimate", call: "ServiceCall", /):
    await entity.select_schedule_helper.async_push()


SERVICES = (
    (
        mlc.SERVICE_GET_SCHEDULE,
        async_service_get_schedule,
        None,
        SupportsResponse.ONLY,
    ),
    (
        mlc.SERVICE_SET_SCHEDULE,
        async_service_set_schedule,
        SET_SCHEDULE_SCHEMA,
        SupportsResponse.OPTIONAL,
    ),
    (
        mlc.SERVICE_SYNC_SCHEDULE,
        async_service_sync_schedule,
        None,
        SupportsResponse.NONE,
    ),
)


def async_register_services(hass: "HomeAssistant", /):
    """Registers (once) the schedule services targeting the meross_lan climate
    entities. They're removed when HA stops."""
    if not async_register_platform_entity_service or hass.services.has_service(
        mlc.DOMAIN, mlc.SERVICE_GET_SCHEDULE
    ):
        return
    for name, func, schema, supports_response in SERVICES:
        async_register_platform_entity_service(
            hass,
            mlc.DOMAIN,
            name,
            entity_domain=Platform.CLIMATE,
            func=func,
            schema=schema,
            supports_response=supports_response,
        )

    @callback
    def _unregister(event: "Event", /):
        for name, *_ in SERVICES:
            hass.services.async_remove(mlc.DOMAIN, name)

    hass.bus.async_listen_once(hac.EVENT_HOMEASSISTANT_STOP, _unregister)
