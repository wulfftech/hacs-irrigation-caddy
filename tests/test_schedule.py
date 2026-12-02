"""Pure schedule model: parsing, payload, validation, merging, diff and the expander."""
from datetime import datetime, timedelta, timezone

import pytest

PERTH = timezone(timedelta(hours=8))
ALL_DAYS = dict.fromkeys(("mon", "tue", "wed", "thu", "fri", "sat", "sun"), True)


def entry(allow=True, days=None, times=None, durs=None):
    times = times or [(7, 0, False), (11, 0, False), (15, 0, True), (0, 0, False), (0, 0, False)]
    durs = durs or [5, 0, 5] + [0] * 6
    return {
        "id": 2,
        "allowRun": allow,
        "startTimes": [{"hr": h, "min": m, "isOn": on} for h, m, on in times],
        "daysToRun": days if days is not None else dict(ALL_DAYS),
        "zoneDuration": [{"hr": d // 60, "min": d % 60} for d in durs] + [{"hr": 207, "min": 147}],
    }


# --- parsing ---------------------------------------------------------------


def test_slot0_is_always_armed_and_parked_slots_are_kept(sched):
    s = sched.from_device(entry())
    assert [(x.label, x.armed) for x in s.slots] == [
        ("07:00", True), ("11:00", False), ("15:00", True), ("00:00", False), ("00:00", False)]
    assert s.durations[:3] == (5, 0, 5) and len(s.durations) == 9  # junk row 10 dropped


def test_slot0_at_midnight_is_still_armed(sched):
    s = sched.from_device(entry(times=[(0, 0, False)] + [(0, 0, False)] * 4))
    assert s.slots[0].armed


@pytest.mark.parametrize(
    "every_n,even_odd,expected",
    [(0, 2, ("none", 0)), (0, 1, ("even", 0)), (0, 0, ("odd", 0)), (3, 2, ("every_n", 3))],
)
def test_filters(sched, every_n, even_odd, expected):
    s = sched.from_device(entry(), every_n, even_odd)
    assert (s.day_filter, s.every_n) == expected


def test_partial_days_plus_filter_is_advanced(sched):
    s = sched.from_device(entry(days={"mon": True}), 0, 1)
    assert s.is_advanced
    assert not sched.from_device(entry(), 0, 1).is_advanced


# --- payload ---------------------------------------------------------------


def test_payload_mirrors_web_ui(sched):
    s = sched.from_device(entry(), 0, 1)
    p = sched.to_payload(2, s)
    assert p["doProgram"] == "1" and p["pgmNum"] == "2" and p["allowRun"] == "yes"
    assert p["evenodd"] == "1" and p["everyNDays"] == "0"
    assert (p["stHr1"], p["stMin1"], p["merid1"]) == ("11", "0", "am")  # parked time sent
    assert "stStat1" not in p and p["stStat2"] == "1" and "stStat0" not in p
    assert p["stHr0"] == "7" and p["merid2"] == "pm"
    assert p["z1durMin"] == "5" and p["z9durMin"] == "0"


def test_payload_midnight_and_noon(sched):
    s = sched.from_device(entry(times=[(0, 0, False), (12, 0, True)] + [(0, 0, False)] * 3))
    p = sched.to_payload(1, s)
    assert (p["stHr0"], p["merid0"]) == ("12", "am")
    assert (p["stHr1"], p["merid1"]) == ("12", "pm")


def test_payload_omits_evenodd_when_off_and_sends_every_n(sched):
    s = sched.from_device(entry(), 3, 2)
    p = sched.to_payload(1, s)
    assert "evenodd" not in p and p["everyNDays"] == "3"


@pytest.mark.parametrize("program", [0, 4, 5])
def test_payload_rejects_other_programs(sched, program):
    with pytest.raises(ValueError):
        sched.to_payload(program, sched.from_device(entry()))


# --- validation ------------------------------------------------------------


def test_validate(sched):
    ok = sched.from_device(entry())
    assert sched.validate(ok, 40, strict=True) == []
    no_days = sched.from_device(entry(days={}))
    assert sched.validate(no_days, 40, strict=True) == ["no_days"]
    assert sched.validate(no_days, 40, strict=False) == []  # the enable switch is not strict
    assert sched.validate(sched.from_device(entry(durs=[0] * 9)), 40, strict=True) == ["no_zones"]
    assert "zone_too_long" in sched.validate(sched.from_device(entry(durs=[41] + [0] * 8)), 40)
    assert sched.validate(sched.from_device(entry(allow=False, days={})), 40, strict=True) == []


# --- merging (the service semantics) ----------------------------------------


def test_apply_changes_start_times_park_the_rest(sched):
    cur = sched.from_device(entry())
    new = sched.apply_changes(cur, start_times=[(6, 30), (18, 0)])
    assert [(x.label, x.armed) for x in new.slots] == [
        ("06:30", True), ("18:00", True), ("15:00", False), ("00:00", False), ("00:00", False)]


def test_apply_changes_requires_a_start_time(sched):
    with pytest.raises(ValueError):
        sched.apply_changes(sched.from_device(entry()), start_times=[])


def test_apply_changes_zones_hidden_zones_are_kept(sched):
    cur = sched.from_device(entry(durs=[5, 6, 7, 8, 9, 10, 0, 0, 0]))
    new = sched.apply_changes(cur, zone_durations={1: 12}, shown_zones=[1, 2, 3])
    assert new.durations == (12, 0, 0, 8, 9, 10, 0, 0, 0)  # 2,3 zeroed; 4-6 hidden, kept


def test_apply_changes_filter_ticks_all_days(sched):
    cur = sched.from_device(entry(days={"mon": True}))
    new = sched.apply_changes(cur, day_filter="even")
    assert len(new.days) == 7 and new.day_filter == "even"
    new = sched.apply_changes(cur, day_filter="even", days=["tue"])
    assert new.days == frozenset({"tue"})
    n = sched.apply_changes(cur, day_filter="every_n", every_n=4)
    assert (n.day_filter, n.every_n) == ("every_n", 4)


def test_diff_and_describe(sched):
    cur = sched.from_device(entry())
    new = sched.apply_changes(cur, enabled=False, start_times=[(6, 0), (15, 0)], zone_durations={1: 9, 3: 5})
    d = sched.diff(cur, new, ["Roses", "Front", "Side"])
    assert "Disabled" in d and "Start 1: 07:00 -> 06:00" in d and "Roses: 5 -> 9 min" in d
    assert "Start 2: 11:00 (off) -> 15:00" in d
    assert "Roses 5 min" in sched.describe(cur, ["Roses"])


# --- expander --------------------------------------------------------------


def wed(hour=0, minute=0):  # Wednesday 2026-12-02, controller-local
    return datetime(2026, 12, 2, hour, minute, tzinfo=PERTH)


def test_daily_expander_matches_the_controllers_own_calendar(sched):
    s = sched.from_device(entry())  # Program 2: 07:00 and 15:00 daily (parked 11:00 excluded)
    got = list(sched.occurrences(s, wed(20, 40), days=2))
    assert [g.strftime("%d %H:%M") for g in got] == ["03 07:00", "03 15:00", "04 07:00", "04 15:00"]


def test_partial_days(sched):
    times = [(5, 0, False)] + [(0, 0, False)] * 4
    s = sched.from_device(entry(days={"mon": True, "wed": True}, times=times))
    got = [g.strftime("%a %d") for g in sched.occurrences(s, wed(), days=8)]
    assert got == ["Wed 02", "Mon 07", "Wed 09"]


def test_even_odd_and_every_n(sched):
    times = [(5, 0, False)] + [(0, 0, False)] * 4
    even = sched.from_device(entry(times=times), 0, 1)
    assert [g.day for g in sched.occurrences(even, wed(), days=7)] == [2, 4, 6, 8]
    odd = sched.from_device(entry(times=times), 0, 0)
    assert [g.day for g in sched.occurrences(odd, wed(), days=7)] == [3, 5, 7, 9]
    n3 = sched.from_device(entry(times=times), 3, 2)
    assert [g.day for g in sched.occurrences(n3, wed(), days=14)] == [4, 7, 10, 13, 16]  # as the calendar showed
    n2 = sched.from_device(entry(times=times), 2, 2)
    assert [g.day for g in sched.occurrences(n2, wed(), days=6)] == [2, 4, 6, 8]


def test_nothing_when_disabled_or_no_zones(sched):
    assert sched.next_run(sched.from_device(entry(allow=False)), wed()) is None
    assert sched.next_run(sched.from_device(entry(durs=[0] * 9)), wed()) is None
    nxt = sched.next_run(sched.from_device(entry()), wed(8, 0))
    assert nxt == wed(15, 0)
