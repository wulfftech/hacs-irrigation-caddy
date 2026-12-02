"""JSON form, error payloads, the shared view and the card/manifest wiring."""
import importlib
import json
from pathlib import Path

import pytest

from test_coordinator import FakeController, make  # noqa: F401  (make is a fixture)
from test_schedule import entry

ROOT = Path(__file__).resolve().parent.parent
PKG = ROOT / "custom_components" / "irrigation_caddy"


def test_json_round_trip(sched):
    s = sched.from_device(entry(), 0, 1)
    assert sched.from_json(sched.to_json(s)) == s
    s = sched.from_device(entry(), 3, 2)
    assert sched.from_json(sched.to_json(s)) == s


def test_from_json_forces_slot0_armed_and_zeroes_stray_every_n(sched):
    data = sched.to_json(sched.from_device(entry()))
    data["slots"][0]["armed"] = False
    data["every_n"] = 7  # ignored unless the filter is every_n
    s = sched.from_json(data)
    assert s.slots[0].armed and s.every_n == 0


@pytest.mark.parametrize(
    "mutate",
    [
        lambda d: d.pop("days"),
        lambda d: d.update(days=["funday"]),
        lambda d: d.update(day_filter="sometimes"),
        lambda d: d["slots"].pop(),
        lambda d: d["slots"][0].update(time="seven"),
        lambda d: d.update(durations=[1, 2]),
        lambda d: d.update(durations=["a"] * 9),
    ],
)
def test_from_json_rejects_malformed(sched, mutate):
    data = sched.to_json(sched.from_device(entry()))
    mutate(data)
    with pytest.raises(sched.ScheduleInvalid) as err:
        sched.from_json(data)
    assert err.value.errors == ["bad_request"]


def test_error_payloads(sched):
    live = sched.from_device(entry())
    p = sched.error_payload(sched.ScheduleConflict(live))
    assert p["ok"] is False and p["error"] == "conflict" and p["live"] == sched.to_json(live)
    assert sched.error_payload(sched.ScheduleBusy("x"))["error"] == "busy"
    p = sched.error_payload(sched.ScheduleInvalid(["no_days"]))
    assert p["error"] == "invalid" and p["errors"][0]["code"] == "no_days" and "day" in p["errors"][0]["message"]
    assert sched.error_payload(sched.ScheduleUnverified(live))["error"] == "not_stored"
    assert sched.error_payload(RuntimeError("down"))["error"] == "unreachable"


def make_data(coordinator_module, *, filters=True, **kw):
    d = coordinator_module.IrrigationCaddyData()
    d.programs = [entry(), entry(), entry()]
    d.zone_names = ["Roses", "Front", "Side", "Back R", "Back F", "", "", "", ""]
    d.day_filters = {1: (0, 2), 2: (0, 2), 3: (0, 2)} if filters else {}
    for k, v in kw.items():
        setattr(d, k, v)
    return d


def test_view_shape_and_next_run(coordinator_module):
    view = importlib.import_module("irrigation_caddy.view")
    v = view.schedule_view(make_data(coordinator_module), 2)
    assert v["will_run"] and v["reason"] is None and v["next_run"].endswith("+08:00")
    assert v["slots"][0]["always_on"] and v["slots"][1] == {"time": "11:00", "armed": False, "always_on": False}
    assert v["zones"][0] == {"zone": 1, "name": "Roses", "minutes": 5} and v["total_minutes"] == 10
    json.dumps(v)  # must be JSON-serialisable for the state machine and websocket


def test_view_reasons(coordinator_module):
    view = importlib.import_module("irrigation_caddy.view")
    assert view.schedule_view(make_data(coordinator_module, allow_run=False), 2)["reason"] == "system_off"
    assert view.schedule_view(make_data(coordinator_module, use_sensor1=True, is_raining=True), 2)["reason"] == "rain_sensor"
    d = make_data(coordinator_module)
    d.programs[1]["allowRun"] = False
    assert view.schedule_view(d, 2)["reason"] == "disabled"


def test_view_unknown_filter_is_not_guessed(coordinator_module):
    view = importlib.import_module("irrigation_caddy.view")
    v = view.schedule_view(make_data(coordinator_module, filters=False), 2)
    assert v["day_filter"] is None and v["next_run"] is None and v["reason"] == "unknown" and not v["will_run"]


def test_view_with_fresh_schedule_is_known(coordinator_module, sched):
    view = importlib.import_module("irrigation_caddy.view")
    fresh = sched.from_device(entry(), 0, 1)
    v = view.schedule_view(make_data(coordinator_module, filters=False), 2, fresh)
    assert v["day_filter"] == "even" and v["next_run"]


def test_apply_is_idempotent_with_a_stale_expected(make, sched):
    """A double tap, or a retry after a lost response, is success rather than a conflict."""
    import asyncio

    async def go():
        ctl = FakeController()
        async with make(ctl) as c:
            before = await c.async_read_schedule(2)
            new = sched.apply_changes(before, zone_durations={1: 9}, shown_zones=[1, 2, 3])
            first = await c.async_apply_schedule(2, new, expected=before)
            assert first.state == "confirmed" and len(ctl.posts) == 1
            again = await c.async_apply_schedule(2, new, expected=before)  # stale expected
            assert again.state == "unchanged" and len(ctl.posts) == 1
            with pytest.raises(sched.ScheduleConflict):  # a different change on stale data still conflicts
                await c.async_apply_schedule(
                    2, sched.apply_changes(new, enabled=False), expected=before)

    asyncio.run(go())


def test_versions_and_card_file_agree():
    manifest = json.loads((PKG / "manifest.json").read_text(encoding="utf-8"))
    const = (PKG / "const.py").read_text(encoding="utf-8")
    assert f'VERSION = "{manifest["version"]}"' in const
    assert set(manifest["dependencies"]) >= {"frontend", "http", "websocket_api"}
    card = PKG / "www" / "irrigation-schedule-card.js"
    assert card.exists() and 'customElements.define("irrigation-schedule-card"' in card.read_text(encoding="utf-8")
    assert "/irrigation_caddy/irrigation-schedule-card.js" in const
