"""What the UI shows about a schedule: the sensor attribute and the card's read view.

No Home Assistant imports, so it is unit-tested.
"""
from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any

from . import raindelay
from . import schedule as sched


def blocker(data: Any, at: datetime | None = None, now: datetime | None = None) -> str | None:
    """Why a scheduled run would not happen: now, or for a run starting ``at``."""
    delay = data.rain_delay
    now = now or datetime.now(data.controller_tz())
    ours = bool(delay and delay.switched_off)  # the delay switched it off and will switch it back on
    if delay and raindelay.restore_overdue(delay, now, data.allow_run):
        return "restore_failed"
    if delay and at is not None and at < raindelay.resumes_at(delay) and (ours or not data.allow_run):
        return "rain_delay"
    if not data.allow_run and not ours:
        return "system_off"
    if data.use_sensor1 and data.is_raining:
        return "rain_sensor"
    return None


def resume_after(data: Any, now: datetime) -> datetime:
    """Search for the next run that will happen from here: past the end of a rain delay."""
    delay = data.rain_delay
    if delay and delay.switched_off:
        resumes = raindelay.resumes_at(delay).astimezone(now.tzinfo) - timedelta(microseconds=1)
        return max(now, resumes)
    return now


def delay_until(data: Any, now: datetime) -> str | None:
    """When the active rain delay ends, in the controller's local time."""
    delay = data.rain_delay
    if delay is None or delay.until <= now:
        return None
    return delay.until.astimezone(data.controller_tz()).isoformat()


def schedule_view(data: Any, program: int, schedule: sched.Schedule | None = None) -> dict[str, Any] | None:
    """A structured view of one program for the sensor attribute and the card.

    ``data`` is an IrrigationCaddyData. ``schedule`` overrides the cached copy
    (the websocket API passes a freshly read one). Everything an editor needs to
    show a prefilled form, plus the next run and whether it will actually fire.
    Even/odd, every-N and partial-day next-run times follow the controller's
    calendar behaviour and are not verified against its real scheduler.
    """
    # Until the program's day filter has been read (first poll, or a page that
    # won't parse) the filter and next run are unknown: say so rather than guess.
    filter_known = schedule is not None or program in data.day_filters
    if schedule is None:
        schedule = data.schedule(program)
    if schedule is None:
        return None
    now = datetime.now(data.controller_tz())
    upcoming = sched.next_run(schedule, resume_after(data, now)) if filter_known else None
    if not filter_known:
        reason = "unknown"
    elif not schedule.enabled:
        reason = "disabled"
    elif blocker(data, upcoming, now):
        reason = blocker(data, upcoming, now)
    elif upcoming is None:
        reason = "nothing_scheduled"
    else:
        reason = None
    names = data.zone_names
    return {
        "enabled": schedule.enabled,
        "days": [d for d in sched.DAYS if d in schedule.days],
        "day_filter": schedule.day_filter if filter_known else None,
        "every_n": schedule.every_n if filter_known else None,
        "advanced": schedule.is_advanced if filter_known else None,
        "slots": [
            {"time": s.label, "armed": s.armed, "always_on": i == 0}
            for i, s in enumerate(schedule.slots)
        ],
        "zones": [
            {
                "zone": i + 1,
                "name": names[i] if i < len(names) else f"Zone {i + 1}",
                "minutes": minutes,
            }
            for i, minutes in enumerate(schedule.durations)
        ],
        "total_minutes": schedule.total_minutes,
        "next_run": upcoming.isoformat() if upcoming else None,
        "will_run": reason is None,
        "reason": reason,
        "rain_delay_until": delay_until(data, now),
        "summary": sched.describe(schedule, names),
    }


# --- Upcoming runs across all programs (calendar entity, next-watering sensor) ---

_BLOCKER_NOTE = {
    "rain_delay": "Skipped: a rain delay is active.",
    "restore_failed": "A rain delay ended but the controller could not be switched back on.",
    "system_off": "The controller is switched off, so this run will not happen.",
    "rain_sensor": "The rain sensor is wet right now.",
}


def _known_schedules(data: Any):
    """(program, schedule) for every program whose day filter has been read."""
    for program in range(1, len(data.programs) + 1):
        if program in data.day_filters and (schedule := data.schedule(program)) is not None:
            yield program, schedule


def _zone_minutes(data: Any, schedule: sched.Schedule) -> dict[str, int]:
    names = data.zone_names
    return {
        (names[i] if i < len(names) and names[i] else f"Zone {i + 1}"): minutes
        for i, minutes in enumerate(schedule.durations)
        if minutes
    }


def _run(
    data: Any, program: int, schedule: sched.Schedule, begin: datetime, finish: datetime, now: datetime
) -> dict[str, Any]:
    zones = _zone_minutes(data, schedule)
    lines = [f"{name}: {minutes} min" for name, minutes in zones.items()]
    lines.append(f"Total: {schedule.total_minutes} min")
    blocked = blocker(data, begin, now)
    if blocked == "rain_delay" and finish <= data.rain_delay.set_at:
        blocked = None  # it had already finished before the delay was set
    if note := _BLOCKER_NOTE.get(blocked or ""):
        lines.append(note)
    if schedule.day_filter != sched.FILTER_NONE:
        lines.append("Date-filter timing follows the controller's calendar and is not verified.")
    return {
        "program": program,
        "start": begin,
        "end": finish,
        "zones": zones,
        "total_minutes": schedule.total_minutes,
        "summary": f"Irrigation: Program {program}"
        + (" (skipped: rain delay)" if blocked == "rain_delay" else ""),
        "skipped": blocked == "rain_delay",
        "description": "\n".join(lines),
    }


def calendar_runs(data: Any, start: datetime, end: datetime, now: datetime | None = None) -> list[dict[str, Any]]:
    """Scheduled runs of every program overlapping [start, end), earliest first.

    Built from the schedules as they are stored now, so nothing before today is
    listed: what ran on earlier days is not known and must not be invented.
    """
    tz = data.controller_tz()
    now = (now or datetime.now(tz)).astimezone(tz)
    today = now.replace(hour=0, minute=0, second=0, microsecond=0)
    start = max(start.astimezone(tz), today)
    end = end.astimezone(tz)
    runs = [
        _run(data, program, schedule, begin, finish, now)
        for program, schedule in _known_schedules(data)
        for begin, finish in sched.runs_between(schedule, start, end)
    ]
    return sorted(runs, key=lambda r: (r["start"], r["program"]))


def current_or_next_run(data: Any, now: datetime | None = None) -> dict[str, Any] | None:
    """The run in progress by the schedule, else the next one to start."""
    tz = data.controller_tz()
    now = (now or datetime.now(tz)).astimezone(tz)
    # Runs a rain delay will skip are listed in the calendar, but the entity's own
    # state follows the next run that will actually happen.
    real_now = now
    now = resume_after(data, now)
    end = now + timedelta(days=sched.HORIZON_DAYS)
    firsts = []
    for program, schedule in _known_schedules(data):
        if first := next(sched.runs_between(schedule, now, end), None):
            firsts.append((first[0], program, schedule, first[1]))
    if not firsts:
        return None
    begin, program, schedule, finish = min(firsts, key=lambda f: (f[0], f[1]))
    return _run(data, program, schedule, begin, finish, real_now)


def next_watering(data: Any, now: datetime | None = None) -> dict[str, Any]:
    """The earliest scheduled start still ahead, for the next-watering sensor.

    ``start`` is None when nothing is scheduled (or the schedules aren't known
    yet); ``reason`` says why, or why a scheduled run would not happen.
    """
    tz = data.controller_tz()
    now = (now or datetime.now(tz)).astimezone(tz)
    best: tuple[datetime, int, sched.Schedule] | None = None
    known = 0
    for program, schedule in _known_schedules(data):
        known += 1
        begin = sched.next_run(schedule, resume_after(data, now))
        if begin is not None and (best is None or (begin, program) < best[:2]):
            best = (begin, program, schedule)
    if best is None:
        return {
            "start": None, "program": None, "zones": {}, "total_minutes": 0,
            "will_run": False, "reason": "nothing_scheduled" if known else "unknown",
            "rain_delay_until": delay_until(data, now),
        }
    begin, program, schedule = best
    reason = blocker(data, begin, now)
    return {
        "start": begin,
        "program": program,
        "zones": _zone_minutes(data, schedule),
        "total_minutes": schedule.total_minutes,
        "will_run": reason is None,
        "reason": reason,
        "rain_delay_until": delay_until(data, now),
    }
