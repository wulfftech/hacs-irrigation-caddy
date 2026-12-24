"""Pure schedule model for the Irrigation Caddy. No homeassistant imports.

Everything here is derived from what was observed on firmware ICEthS1-2.0.197
(see docs/design-schedule-v2.md, sections 2 and 7):

* Start slot 0 has no arm checkbox in the controller's web UI: it is always on.
  Slots 1-4 have one, and a disarmed slot keeps its time ("parked").
* The firmware reads ``stHr/stMin/merid`` for the start times and ignores the
  ``startTime{i}`` text.
* An omitted ``evenodd`` or ``everyNDays`` clears that filter, so both are
  always echoed. They are mutually exclusive on the device; even/odd wins.
* Days of the week are independent of the filter.
"""
from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import date, datetime, time, timedelta
from typing import Any, Iterator, Mapping, Sequence

DAYS = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")
DAY_LABELS = {
    "mon": "Mon", "tue": "Tue", "wed": "Wed", "thu": "Thu",
    "fri": "Fri", "sat": "Sat", "sun": "Sun",
}
SLOTS = 5
ZONES = 9

FILTER_NONE = "none"
FILTER_EVEN = "even"
FILTER_ODD = "odd"
FILTER_EVERY_N = "every_n"
FILTERS = (FILTER_NONE, FILTER_EVEN, FILTER_ODD, FILTER_EVERY_N)

# indexVarsDyn.js ``evenOdd`` values
EVEN_ODD_ODD = 0
EVEN_ODD_EVEN = 1
EVEN_ODD_OFF = 2

MAX_EVERY_N = 30

# Validation error codes (the options flow maps these to translated messages)
ERR_NO_DAYS = "no_days"
ERR_NO_ZONES = "no_zones"
ERR_TOO_LONG = "zone_too_long"
ERR_BAD_EVERY_N = "bad_every_n"
ERR_BAD_TIME = "bad_time"
ERR_BAD_REQUEST = "bad_request"


class ScheduleError(Exception):
    """Base class for schedule write failures."""


class ScheduleConflict(ScheduleError):
    """The stored schedule changed since the caller read it."""

    def __init__(self, live: "Schedule") -> None:
        super().__init__("The schedule was changed on the controller since it was loaded")
        self.live = live


class ScheduleBusy(ScheduleError):
    """The program is running right now, so it is not rewritten."""


class ScheduleInvalid(ScheduleError):
    """The requested schedule failed validation."""

    def __init__(self, errors: list[str]) -> None:
        super().__init__("Invalid schedule: " + ", ".join(errors))
        self.errors = errors


class ScheduleUnverified(ScheduleError):
    """The controller stored something different from what was sent."""

    def __init__(self, actual: "Schedule") -> None:
        super().__init__("The controller did not store the schedule as sent")
        self.actual = actual


@dataclass(frozen=True)
class Slot:
    """One of the five start-time slots."""

    hour: int = 0
    minute: int = 0
    armed: bool = False

    @property
    def label(self) -> str:
        return f"{self.hour:02d}:{self.minute:02d}"

    @property
    def time(self) -> time:
        return time(self.hour, self.minute)


@dataclass(frozen=True)
class Schedule:
    """A program's whole editable schedule."""

    enabled: bool
    days: frozenset[str]
    day_filter: str                  # FILTER_*
    every_n: int                     # 1..30 when day_filter == every_n, else 0
    slots: tuple[Slot, ...]          # exactly SLOTS; slot 0 is always armed
    durations: tuple[int, ...]       # exactly ZONES; minutes, 0 = skipped

    @property
    def total_minutes(self) -> int:
        return sum(self.durations)

    @property
    def armed_slots(self) -> tuple[Slot, ...]:
        return tuple(s for s in self.slots if s.armed)

    @property
    def is_advanced(self) -> bool:
        """A day filter combined with a partial day mask.

        The controller's own UI can store this; how it combines the two is
        unverified, so editors pass it through unchanged unless the user picks
        a mode explicitly.
        """
        return self.day_filter != FILTER_NONE and len(self.days) != 7


def _minutes(entry: Mapping[str, Any]) -> int:
    return int(entry.get("hr", 0)) * 60 + int(entry.get("min", 0))


def from_device(
    program: Mapping[str, Any], every_n: int = 0, even_odd: int = EVEN_ODD_OFF
) -> Schedule:
    """Build a Schedule from a programData.json entry plus indexVarsDyn values."""
    days_raw = program.get("daysToRun", {}) or {}
    days = frozenset(d for d in DAYS if days_raw.get(d))

    times = list(program.get("startTimes", []) or [])
    slots = []
    for i in range(SLOTS):
        st = times[i] if i < len(times) and isinstance(times[i], Mapping) else {}
        slots.append(
            Slot(
                hour=int(st.get("hr", 0)),
                minute=int(st.get("min", 0)),
                # Slot 0 reports isOn=false but is always armed.
                armed=True if i == 0 else bool(st.get("isOn")),
            )
        )

    raw = list(program.get("zoneDuration", []) or [])[:ZONES]
    durations = [_minutes(d) if isinstance(d, Mapping) else 0 for d in raw]
    durations += [0] * (ZONES - len(durations))

    if even_odd == EVEN_ODD_EVEN:
        day_filter, n = FILTER_EVEN, 0
    elif even_odd == EVEN_ODD_ODD:
        day_filter, n = FILTER_ODD, 0
    elif every_n > 0:
        day_filter, n = FILTER_EVERY_N, int(every_n)
    else:
        day_filter, n = FILTER_NONE, 0

    return Schedule(
        enabled=bool(program.get("allowRun", False)),
        days=days,
        day_filter=day_filter,
        every_n=n,
        slots=tuple(slots),
        durations=tuple(durations),
    )


def _to_12h(hour_24: int) -> tuple[int, str]:
    hour_24 %= 24
    meridiem = "am" if hour_24 < 12 else "pm"
    hour_12 = hour_24 % 12
    return (hour_12 if hour_12 else 12, meridiem)


def to_payload(program: int, schedule: Schedule, max_programs: int = 3) -> dict[str, str]:
    """The /program.htm form body, mirroring the controller's own web UI.

    Rejects any program outside 1..max_programs: pgmNum=4 is the Run Now
    pseudo-program and posting it starts watering.
    """
    if not 1 <= program <= max_programs:
        raise ValueError(f"Program must be 1-{max_programs}, got {program}")
    payload: dict[str, str] = {
        "doProgram": "1",
        "pgmNum": str(program),
        "allowRun": "yes" if schedule.enabled else "no",
        "everyNDays": str(schedule.every_n if schedule.day_filter == FILTER_EVERY_N else 0),
    }
    if schedule.day_filter == FILTER_EVEN:
        payload["evenodd"] = str(EVEN_ODD_EVEN)
    elif schedule.day_filter == FILTER_ODD:
        payload["evenodd"] = str(EVEN_ODD_ODD)

    for day in DAYS:
        if day in schedule.days:
            payload[f"day_{day.capitalize()}"] = "1"

    for i, slot in enumerate(schedule.slots[:SLOTS]):
        hour_12, meridiem = _to_12h(slot.hour)
        payload[f"stHr{i}"] = str(hour_12)
        payload[f"stMin{i}"] = str(slot.minute)
        payload[f"merid{i}"] = meridiem
        # The firmware ignores this text but the web UI always sends it.
        payload[f"startTime{i}"] = f"{hour_12:02d}:{slot.minute:02d} {meridiem}"
        if i >= 1 and slot.armed:
            payload[f"stStat{i}"] = "1"

    for z in range(1, ZONES + 1):
        minutes = schedule.durations[z - 1] if z <= len(schedule.durations) else 0
        payload[f"z{z}durHr"] = str(minutes // 60)
        payload[f"z{z}durMin"] = str(minutes % 60)
    return payload


def validate(
    schedule: Schedule, max_run: int = 40, strict: bool = False, check_cap: bool = True
) -> list[str]:
    """Error codes for a schedule; empty means it can be saved.

    Structural problems are always errors. ``strict`` adds the "this enabled
    program can never water" checks, which editors apply but the enable switch
    does not (flipping a program on must work on whatever is already stored).
    ``check_cap`` False skips the ``max_run`` limit, for the same reason.
    """
    errors: list[str] = []
    if schedule.day_filter == FILTER_EVERY_N and not 1 <= schedule.every_n <= MAX_EVERY_N:
        errors.append(ERR_BAD_EVERY_N)
    for slot in schedule.slots:
        if not (0 <= slot.hour <= 23 and 0 <= slot.minute <= 59):
            errors.append(ERR_BAD_TIME)
            break
    if any(m < 0 or (check_cap and m > max_run) for m in schedule.durations):
        errors.append(ERR_TOO_LONG)
    if strict and schedule.enabled:
        if not schedule.days:
            errors.append(ERR_NO_DAYS)
        if schedule.total_minutes == 0:
            errors.append(ERR_NO_ZONES)
    return errors


# --- Editing helpers --------------------------------------------------------


def apply_changes(
    current: Schedule,
    *,
    enabled: bool | None = None,
    days: Sequence[str] | None = None,
    start_times: Sequence[tuple[int, int]] | None = None,
    day_filter: str | None = None,
    every_n: int | None = None,
    zone_durations: Mapping[int, int] | None = None,
    shown_zones: Sequence[int] | None = None,
) -> Schedule:
    """Merge a partial update into the current schedule (the service's semantics).

    * ``start_times``: the armed start times in order. The first goes in slot 0
      (always on); the rest fill slots 1.. armed. Any slot not listed keeps its
      time but is disarmed ("parked"), so nothing is lost. At least one time is
      required because slot 0 cannot be turned off.
    * ``zone_durations``: zones listed are set; other zones in ``shown_zones``
      become 0; zones hidden from HA keep their current minutes. With
      ``shown_zones`` None every zone counts as shown.
    * choosing a day filter without ``days`` ticks all seven days (the only
      combination observed to behave predictably).
    """
    new = current
    if enabled is not None:
        new = replace(new, enabled=bool(enabled))

    if days is not None:
        new = replace(new, days=frozenset(d for d in days if d in DAYS))

    if day_filter is not None:
        if day_filter not in FILTERS:
            raise ValueError(f"Unknown day filter {day_filter!r}")
        n = 0
        if day_filter == FILTER_EVERY_N:
            n = int(every_n if every_n is not None else current.every_n or 2)
        new = replace(new, day_filter=day_filter, every_n=n)
        if days is None and day_filter != FILTER_NONE:
            new = replace(new, days=frozenset(DAYS))
    elif every_n is not None and new.day_filter == FILTER_EVERY_N:
        new = replace(new, every_n=int(every_n))

    if start_times is not None:
        times = list(start_times)
        if not times:
            raise ValueError("At least one start time is required (the first slot is always on)")
        if len(times) > SLOTS:
            raise ValueError(f"At most {SLOTS} start times are supported")
        slots = list(new.slots)
        for i in range(SLOTS):
            if i < len(times):
                slots[i] = Slot(times[i][0], times[i][1], True)
            else:
                slots[i] = replace(slots[i], armed=False)
        slots[0] = replace(slots[0], armed=True)
        new = replace(new, slots=tuple(slots))

    if zone_durations is not None:
        shown = set(shown_zones) if shown_zones is not None else set(range(1, ZONES + 1))
        durations = list(new.durations)
        for z in range(1, ZONES + 1):
            if z in zone_durations:
                durations[z - 1] = int(zone_durations[z])
            elif z in shown:
                durations[z - 1] = 0
        new = replace(new, durations=tuple(durations))
    return new


def describe(schedule: Schedule, zone_names: Sequence[str] = ()) -> str:
    """A one-line human summary, used in form descriptions and notifications."""
    if schedule.day_filter == FILTER_EVEN:
        when = "even dates"
    elif schedule.day_filter == FILTER_ODD:
        when = "odd dates"
    elif schedule.day_filter == FILTER_EVERY_N:
        when = f"every {schedule.every_n} days"
    else:
        when = ""
    if schedule.days and len(schedule.days) == 7:
        days = "every day"
    elif schedule.days:
        days = " ".join(DAY_LABELS[d] for d in DAYS if d in schedule.days)
    else:
        days = "no days"
    if when and len(schedule.days) == 7:
        days = when
    elif when:
        days = f"{days}, {when}"
    starts = ", ".join(
        s.label + ("" if s.armed else " (off)") for s in schedule.slots if s.armed or s.label != "00:00"
    ) or "no start times"
    zones = ", ".join(
        f"{zone_names[i] if i < len(zone_names) and zone_names[i] else f'Zone {i + 1}'} {m} min"
        for i, m in enumerate(schedule.durations)
        if m
    ) or "no zones"
    state = "enabled" if schedule.enabled else "disabled"
    return f"{state}; {days}; starts {starts}; {zones}"


def diff(old: Schedule, new: Schedule, zone_names: Sequence[str] = ()) -> list[str]:
    """Human-readable list of what changes between two schedules."""
    out: list[str] = []

    def zone(i: int) -> str:
        return zone_names[i] if i < len(zone_names) and zone_names[i] else f"Zone {i + 1}"

    if old.enabled != new.enabled:
        out.append("Enabled" if new.enabled else "Disabled")
    if old.days != new.days:
        out.append(
            "Days: "
            + (" ".join(DAY_LABELS[d] for d in DAYS if d in new.days) or "none")
        )
    if (old.day_filter, old.every_n) != (new.day_filter, new.every_n):
        out.append(f"Day filter: {new.day_filter}" + (f" {new.every_n}" if new.every_n else ""))
    for i, (a, b) in enumerate(zip(old.slots, new.slots)):
        if a != b:
            out.append(
                f"Start {i + 1}: {a.label}{'' if a.armed else ' (off)'}"
                f" -> {b.label}{'' if b.armed else ' (off)'}"
            )
    for i, (a, b) in enumerate(zip(old.durations, new.durations)):
        if a != b:
            out.append(f"{zone(i)}: {a} -> {b} min")
    return out


# --- Expander ---------------------------------------------------------------

_EPOCH = date(1970, 1, 1)


def _day_runs(schedule: Schedule, day: date) -> bool:
    if DAYS[day.weekday()] not in schedule.days:
        return False
    if schedule.day_filter == FILTER_EVEN:
        return day.day % 2 == 0
    if schedule.day_filter == FILTER_ODD:
        return day.day % 2 == 1
    if schedule.day_filter == FILTER_EVERY_N and schedule.every_n > 1:
        # Observed on the controller's calendar: fires when days-since-epoch
        # mod N == 1. Every 1 day is simply daily. UNVERIFIED against the real
        # scheduler.
        return (day - _EPOCH).days % schedule.every_n == 1
    return True


def occurrences(schedule: Schedule, after: datetime, days: int = 14) -> Iterator[datetime]:
    """Start times strictly after ``after`` (tz-aware, controller-local), in order.

    Empty for a disabled program or one with nothing to water. Even/odd,
    every-N and partial-day behaviour are as observed on the controller's
    calendar and are not verified against the real scheduler.
    """
    if not schedule.enabled or schedule.total_minutes == 0:
        return
    tz = after.tzinfo
    slots = sorted((s for s in schedule.slots if s.armed), key=lambda s: (s.hour, s.minute))
    start_day = after.date()
    for offset in range(days + 1):
        day = start_day + timedelta(days=offset)
        if not _day_runs(schedule, day):
            continue
        for slot in slots:
            moment = datetime.combine(day, slot.time, tzinfo=tz)
            if moment > after:
                yield moment


# Far enough that any valid schedule has a run inside it: the rarest is every 30
# days restricted to a single weekday, which can be 210 days apart.
HORIZON_DAYS = 400


def next_run(schedule: Schedule, after: datetime, days: int = HORIZON_DAYS) -> datetime | None:
    return next(occurrences(schedule, after, days), None)


def runs_between(
    schedule: Schedule, start: datetime, end: datetime
) -> Iterator[tuple[datetime, datetime]]:
    """(begin, finish) of each run overlapping [start, end), in order of begin.

    ``start`` and ``end`` are tz-aware and expressed in the controller's local
    time. A run lasts the program's total zone time.
    """
    if not schedule.total_minutes or end <= start:
        return
    length = timedelta(minutes=schedule.total_minutes)
    earliest = start - length  # a run that began before ``start`` may still be going
    span = min((end - earliest).days + 1, HORIZON_DAYS)
    for begin in occurrences(schedule, earliest, span):
        if begin >= end:
            return
        yield begin, begin + length


# --- Messages ---------------------------------------------------------------

ERROR_TEXT = {
    ERR_NO_DAYS: "Pick at least one day (or choose a day filter)",
    ERR_NO_ZONES: "An enabled program needs at least one zone with a run time above 0",
    ERR_TOO_LONG: "A zone run time exceeds the controller's maximum",
    ERR_BAD_EVERY_N: f"Every-N days must be 1-{MAX_EVERY_N}",
    ERR_BAD_TIME: "A start time is not a valid time",
    ERR_BAD_REQUEST: "The schedule sent is not in the expected format",
}


def describe_error(err: Exception) -> str:
    """User-facing text for a ScheduleError (service calls and logs)."""
    if isinstance(err, ScheduleInvalid):
        return "; ".join(ERROR_TEXT.get(code, code) for code in err.errors)
    return str(err)


# --- JSON form (websocket API and the card) ------------------------------------


def to_json(schedule: Schedule) -> dict[str, Any]:
    """The JSON shape the card reads and writes."""
    return {
        "enabled": schedule.enabled,
        "days": [d for d in DAYS if d in schedule.days],
        "day_filter": schedule.day_filter,
        "every_n": schedule.every_n,
        "slots": [{"time": s.label, "armed": s.armed} for s in schedule.slots],
        "durations": list(schedule.durations),
    }


def from_json(data: Mapping[str, Any]) -> Schedule:
    """Parse the card's JSON; ScheduleInvalid(["bad_request"]) if it is malformed."""
    try:
        days = data["days"]
        if not isinstance(days, (list, tuple)) or not all(d in DAYS for d in days):
            raise ValueError("days")
        day_filter = data["day_filter"]
        if day_filter not in FILTERS:
            raise ValueError("day_filter")
        every_n = int(data.get("every_n") or 0)
        raw_slots = data["slots"]
        if len(raw_slots) != SLOTS:
            raise ValueError("slots")
        slots = []
        for i, raw in enumerate(raw_slots):
            hh, mm = str(raw["time"]).split(":")[:2]
            slots.append(Slot(int(hh), int(mm), True if i == 0 else bool(raw["armed"])))
        durations = [int(m) for m in data["durations"]]
        if len(durations) != ZONES:
            raise ValueError("durations")
        return Schedule(
            enabled=bool(data["enabled"]),
            days=frozenset(days),
            day_filter=day_filter,
            every_n=every_n if day_filter == FILTER_EVERY_N else 0,
            slots=tuple(slots),
            durations=tuple(durations),
        )
    except (KeyError, TypeError, ValueError, AttributeError) as err:
        raise ScheduleInvalid([ERR_BAD_REQUEST]) from err


def error_payload(err: Exception) -> dict[str, Any]:
    """A websocket result body for a failed save: {"ok": False, "error": code, ...}."""
    body: dict[str, Any] = {"ok": False, "message": describe_error(err)}
    if isinstance(err, ScheduleConflict):
        body.update(error="conflict", live=to_json(err.live))
    elif isinstance(err, ScheduleBusy):
        body["error"] = "busy"
    elif isinstance(err, ScheduleInvalid):
        body.update(
            error="invalid",
            errors=[{"code": c, "message": ERROR_TEXT.get(c, c)} for c in err.errors],
        )
    elif isinstance(err, ScheduleUnverified):
        body.update(error="not_stored", actual=to_json(err.actual))
    else:
        body["error"] = "unreachable"
    return body
