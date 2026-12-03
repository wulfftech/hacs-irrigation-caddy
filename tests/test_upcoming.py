"""The expander over a window, and what the calendar and next-watering sensor are built from."""
import importlib
from datetime import datetime, timedelta, timezone

import pytest

from test_card_backend import make_data
from test_schedule import PERTH, entry


@pytest.fixture(scope="module")
def view():
    return importlib.import_module("irrigation_caddy.view")


def wed(hour=0, minute=0, day=2):  # Wednesday 2026-12-02, controller-local
    return datetime(2026, 12, day, hour, minute, tzinfo=PERTH)


def data_with(coordinator_module, p1=None, p2=None, p3=None, **kw):
    d = make_data(coordinator_module, **kw)
    off = entry(allow=False)
    d.programs = [p1 or off, p2 or off, p3 or off]
    return d


ONE_AT_5 = [(5, 0, False)] + [(0, 0, False)] * 4


def test_runs_between_includes_a_run_already_in_progress(sched):
    s = sched.from_device(entry())  # 07:00 and 15:00 daily, 10 minutes
    runs = list(sched.runs_between(s, wed(7, 5), wed(16, 0)))
    assert [(b.strftime("%H:%M"), f.strftime("%H:%M")) for b, f in runs] == [("07:00", "07:10"), ("15:00", "15:10")]


def test_runs_between_is_half_open(sched):
    s = sched.from_device(entry())
    assert list(sched.runs_between(s, wed(7, 10), wed(15, 0))) == []  # 07:00 run ended, 15:00 not begun
    assert list(sched.runs_between(s, wed(8), wed(8))) == []


def test_sparse_schedules_are_still_found(sched):
    """Every 30 days used to fall outside the old 14-day search and read as nothing scheduled."""
    s = sched.from_device(entry(times=ONE_AT_5), 30, 2)
    nxt = sched.next_run(s, wed(6))
    assert nxt is not None and timedelta(days=1) <= nxt - wed(6) <= timedelta(days=31)
    s = sched.from_device(entry(times=ONE_AT_5, days={"mon": True}), 30, 2)
    assert sched.next_run(s, wed(6)) is not None  # up to 210 days away


def test_calendar_runs_merge_programs_in_order(view, coordinator_module):
    p1 = entry(times=[(6, 0, False)] + [(0, 0, False)] * 4, durs=[0, 15] + [0] * 7)
    d = data_with(coordinator_module, p1=p1, p2=entry())
    runs = view.calendar_runs(d, wed(), wed(day=3), now=wed(1))
    assert [(r["program"], r["start"].strftime("%H:%M"), r["total_minutes"]) for r in runs] == [
        (1, "06:00", 15), (2, "07:00", 10), (2, "15:00", 10)]
    assert runs[0]["summary"] == "Irrigation: Program 1" and "Front: 15 min" in runs[0]["description"]


def test_calendar_does_not_invent_the_past(view, coordinator_module):
    d = data_with(coordinator_module, p2=entry())
    runs = view.calendar_runs(d, wed(day=1) - timedelta(days=30), wed(day=3), now=wed(12))
    assert runs and min(r["start"] for r in runs) >= wed()  # today onwards only
    assert runs[0]["start"] == wed(7)  # earlier today is shown


def test_calendar_window_in_another_timezone(view, coordinator_module):
    d = data_with(coordinator_module, p2=entry())
    utc = timezone.utc
    # 2026-12-02 22:00 UTC to 2026-12-03 00:00 UTC is 06:00-08:00 on the 3rd in Perth
    runs = view.calendar_runs(d, datetime(2026, 12, 2, 22, tzinfo=utc), datetime(2026, 12, 3, 0, tzinfo=utc), now=wed(12))
    assert [r["start"] for r in runs] == [wed(7, day=3)]


def test_calendar_skips_disabled_unknown_and_empty_programs(view, coordinator_module):
    d = data_with(coordinator_module, p1=entry(durs=[0] * 9), p2=entry())
    d.day_filters.pop(2)  # filter not read yet: do not guess
    assert view.calendar_runs(d, wed(), wed(day=4), now=wed()) == []


def test_current_or_next_run(view, coordinator_module):
    d = data_with(coordinator_module, p2=entry())
    assert view.current_or_next_run(d, now=wed(7, 3))["start"] == wed(7)    # in progress
    assert view.current_or_next_run(d, now=wed(7, 10))["start"] == wed(15)  # finished
    assert view.current_or_next_run(data_with(coordinator_module), now=wed()) is None


def test_next_watering(view, coordinator_module):
    d = data_with(coordinator_module, p2=entry())
    n = view.next_watering(d, now=wed(7, 3))  # the 07:00 run has started: next is 15:00
    assert n["start"] == wed(15) and n["program"] == 2 and n["will_run"] and n["zones"] == {"Roses": 5, "Side": 5}


def test_next_watering_says_why_it_will_not_run(view, coordinator_module):
    d = data_with(coordinator_module, p2=entry(), allow_run=False)
    n = view.next_watering(d, now=wed())
    assert n["start"] == wed(7) and not n["will_run"] and n["reason"] == "system_off"
    assert "switched off" in view.calendar_runs(d, wed(), wed(day=3), now=wed())[0]["description"]
    d = data_with(coordinator_module, p2=entry(), use_sensor1=True, is_raining=True)
    assert view.next_watering(d, now=wed())["reason"] == "rain_sensor"


def test_next_watering_with_nothing(view, coordinator_module):
    n = view.next_watering(data_with(coordinator_module), now=wed())
    assert n["start"] is None and n["reason"] == "nothing_scheduled"
    d = data_with(coordinator_module, p2=entry())
    d.day_filters = {}
    assert view.next_watering(d, now=wed())["reason"] == "unknown"
