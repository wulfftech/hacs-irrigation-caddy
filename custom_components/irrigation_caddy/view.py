"""What the UI shows about a schedule: the sensor attribute and the card's read view.

No Home Assistant imports, so it is unit-tested.
"""
from __future__ import annotations

from datetime import datetime
from typing import Any

from . import schedule as sched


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
    upcoming = sched.next_run(schedule, now) if filter_known else None
    if not filter_known:
        reason = "unknown"
    elif not schedule.enabled:
        reason = "disabled"
    elif not data.allow_run:
        reason = "system_off"
    elif data.use_sensor1 and data.is_raining:
        reason = "rain_sensor"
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
        "summary": sched.describe(schedule, names),
    }
