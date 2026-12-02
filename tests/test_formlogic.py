"""The program editor form: defaults, submit -> Schedule, and conflict handling."""
import importlib

import pytest

from test_schedule import ALL_DAYS, entry


@pytest.fixture(scope="module")
def fl():
    return importlib.import_module("irrigation_caddy.formlogic")


ZONES = [1, 2, 3, 4, 5]


def values(fl, sched, **kw):
    return fl._form_values(sched.from_device(entry(**kw)), ZONES)


def submit(fl, sched, current, **overrides):
    """What the form posts when the user only changes ``overrides``."""
    form = {k: v for k, v in fl._form_values(current, ZONES).items() if v is not None}
    form.update(overrides)
    return form


def test_defaults_show_parked_times_and_arm_state(fl, sched):
    v = values(fl, sched)
    assert v["start_time_1"] == "07:00:00"
    assert (v["start_time_2"], v["armed_2"]) == ("11:00:00", False)  # parked
    assert (v["start_time_3"], v["armed_3"]) == ("15:00:00", True)
    assert (v["start_time_4"], v["armed_4"]) == (None, True)  # empty slot: typing a time arms it
    assert v["zone_1"] == 5 and v["day_mode"] == "days" and len(v["days"]) == 7


def test_unchanged_form_round_trips_exactly(fl, sched):
    cur = sched.from_device(entry(), 0, 1)
    assert fl._schedule_from_form(cur, submit(fl, sched, cur), ZONES) == cur


def test_unchanged_advanced_schedule_is_kept(fl, sched):
    cur = sched.from_device(entry(days={"mon": True}), 0, 1)  # days + even filter set on the controller
    v = fl._form_values(cur, ZONES)
    assert v["day_mode"] == "keep"
    assert fl._schedule_from_form(cur, submit(fl, sched, cur), ZONES) == cur


def test_start_slot_1_is_always_armed_even_at_midnight(fl, sched):
    cur = sched.from_device(entry())
    new = fl._schedule_from_form(cur, submit(fl, sched, cur, start_time_1="00:00:00"), ZONES)
    assert new.slots[0].armed and new.slots[0].label == "00:00"


def test_slots_2_to_5(fl, sched):
    cur = sched.from_device(entry())
    form = submit(fl, sched, cur, armed_2=True, start_time_4="20:15:00", armed_4=False)
    del form["start_time_3"]  # cleared
    new = fl._schedule_from_form(cur, form, ZONES)
    assert [(s.label, s.armed) for s in new.slots] == [
        ("07:00", True), ("11:00", True), ("00:00", False), ("20:15", False), ("00:00", False)]


def test_filter_modes_tick_every_day(fl, sched):
    cur = sched.from_device(entry(days={"mon": True}))
    new = fl._schedule_from_form(cur, submit(fl, sched, cur, day_mode="every_n", every_n=3.0), ZONES)
    assert (new.day_filter, new.every_n, len(new.days)) == ("every_n", 3, 7)
    new = fl._schedule_from_form(cur, submit(fl, sched, cur, day_mode="even"), ZONES)
    assert (new.day_filter, new.every_n, len(new.days)) == ("even", 0, 7)
    new = fl._schedule_from_form(cur, submit(fl, sched, cur, day_mode="days", days=["tue"]), ZONES)
    assert (new.day_filter, new.days) == ("none", frozenset({"tue"}))


def test_hidden_zones_are_untouched(fl, sched):
    cur = sched.from_device(entry(durs=[5, 0, 5, 0, 0, 0, 0, 0, 12]))  # zone 9 is hidden but used
    new = fl._schedule_from_form(cur, submit(fl, sched, cur, zone_1=9), ZONES)
    assert new.durations[0] == 9 and new.durations[8] == 12


def test_changed_fields_ignore_float_and_order_noise(fl):
    before = {"zone_1": 5, "days": ["mon", "tue"], "start_time_4": None}
    submitted = {"zone_1": 5.0, "days": ["tue", "mon"], "start_time_4": None, "zone_2": 7}
    assert fl._changed_fields(before, submitted) == {"zone_2": 7}


def test_conflict_keeps_only_this_users_edits(fl, sched):
    """Alice edits zone 1; someone else changed zone 2 on the controller meanwhile."""
    old = sched.from_device(entry())
    live = sched.from_device(entry(durs=[5, 20, 5] + [0] * 6))
    alice = submit(fl, sched, old, zone_1=11)
    changed = fl._changed_fields(fl._form_values(old, ZONES), alice)
    assert changed == {"zone_1": 11}
    # re-showing the form: live values overlaid by Alice's one change
    shown = {**fl._form_values(live, ZONES), **changed}
    assert shown["zone_1"] == 11 and shown["zone_2"] == 20  # the other edit is not reverted
    resubmitted = fl._schedule_from_form(live, shown, ZONES)
    assert resubmitted.durations[:3] == (11, 20, 5)


def test_cleared_slot_stays_cleared_in_overlay(fl, sched):
    old = sched.from_device(entry())
    alice = {**{k: v for k, v in fl._form_values(old, ZONES).items() if v is not None}, "start_time_3": None}
    changed = fl._changed_fields(fl._form_values(old, ZONES), alice)
    assert changed == {"start_time_3": None}
