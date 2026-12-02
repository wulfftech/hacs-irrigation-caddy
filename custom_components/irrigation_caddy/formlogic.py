"""Pure logic behind the program editor form (no Home Assistant imports, so it is unit-tested)."""
from __future__ import annotations

from typing import Any

from . import schedule as sched

DAY_KEYS = sched.DAYS
START_SLOTS = sched.SLOTS
MODE_DAYS = "days"
MODE_KEEP = "keep"


def _parse_time(value: str) -> tuple[int, int]:
    """Parse a time selector value (HH:MM or HH:MM:SS) into 24h hour/minute."""
    parts = value.split(":")
    return int(parts[0]), int(parts[1]) if len(parts) > 1 else 0


def _format_time(slot: sched.Slot) -> str:
    """Render one start slot as the HH:MM:SS a time selector expects."""
    return f"{slot.hour:02d}:{slot.minute:02d}:00"


def _form_values(current: sched.Schedule, zones: list[int]) -> dict[str, Any]:
    """The value every field of the program form has for ``current`` (before any edit)."""
    if current.is_advanced:
        mode = MODE_KEEP
    elif current.day_filter != sched.FILTER_NONE:
        mode = current.day_filter
    else:
        mode = MODE_DAYS
    values: dict[str, Any] = {
        "enabled": current.enabled,
        "day_mode": mode,
        "days": [d for d in DAY_KEYS if d in current.days],
        "every_n": current.every_n or 2,
        "start_time_1": _format_time(current.slots[0]),
    }
    for i in range(2, START_SLOTS + 1):
        slot = current.slots[i - 1]
        has_time = slot.armed or slot.label != "00:00"
        values[f"start_time_{i}"] = _format_time(slot) if has_time else None
        values[f"armed_{i}"] = slot.armed if has_time else True
    for zone in zones:
        values[f"zone_{zone}"] = current.durations[zone - 1] if zone <= len(current.durations) else 0
    return values


def _norm(value: Any) -> Any:
    if isinstance(value, (list, tuple, set, frozenset)):
        return tuple(sorted(value))
    if isinstance(value, float) and value.is_integer():
        return int(value)
    return value


def _changed_fields(before: dict[str, Any], submitted: dict[str, Any]) -> dict[str, Any]:
    """The submitted fields that differ from the form's original values."""
    return {k: v for k, v in submitted.items() if _norm(before.get(k)) != _norm(v)}


def _schedule_from_form(
    current: sched.Schedule, user_input: dict[str, Any], zones: list[int]
) -> sched.Schedule:
    """The new Schedule a submitted form describes, merged onto the live ``current``."""
    mode = user_input.get("day_mode", MODE_DAYS)
    days, day_filter, every_n = current.days, current.day_filter, current.every_n
    if mode == MODE_DAYS:
        days = frozenset(user_input.get("days", []))
        day_filter, every_n = sched.FILTER_NONE, 0
    elif mode in (sched.FILTER_EVEN, sched.FILTER_ODD):
        days, day_filter, every_n = frozenset(DAY_KEYS), mode, 0
    elif mode == sched.FILTER_EVERY_N:
        days, day_filter = frozenset(DAY_KEYS), sched.FILTER_EVERY_N
        every_n = int(user_input.get("every_n") or 2)
    # MODE_KEEP: leave days and filter exactly as the controller has them.

    hour, minute = _parse_time(user_input["start_time_1"])
    slots = [sched.Slot(hour, minute, True)]
    for i in range(2, START_SLOTS + 1):
        value = user_input.get(f"start_time_{i}")
        if value:
            hour, minute = _parse_time(value)
            slots.append(sched.Slot(hour, minute, bool(user_input.get(f"armed_{i}", True))))
        else:
            slots.append(sched.Slot(0, 0, False))

    # Zones hidden from Home Assistant are not on the form: keep their minutes, so
    # deselecting a zone can never silently rewrite a schedule that still uses it.
    durations = [
        int(user_input.get(f"zone_{z}", 0)) if z in zones else current.durations[z - 1]
        for z in range(1, sched.ZONES + 1)
    ]
    return sched.Schedule(
        enabled=bool(user_input["enabled"]),
        days=days,
        day_filter=day_filter,
        every_n=every_n,
        slots=tuple(slots),
        durations=tuple(durations),
    )
