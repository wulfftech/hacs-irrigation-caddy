"""Rain delay: the rules, the coordinator against a fake controller, and what the views show."""
import asyncio
import contextlib
import importlib
from dataclasses import replace
from datetime import datetime, timedelta, timezone

import pytest
from aiohttp import web

from test_card_backend import make_data
from test_coordinator import FakeController, running
from test_schedule import PERTH, entry

UTC = timezone.utc


@pytest.fixture(scope="module")
def rd():
    return importlib.import_module("irrigation_caddy.raindelay")


@pytest.fixture(scope="module")
def view():
    return importlib.import_module("irrigation_caddy.view")


def delay(rd, hours=24, switched_off=True, set_ago=timedelta(hours=1), now=None):
    now = now or datetime.now(UTC)
    return rd.RainDelay(now + timedelta(hours=hours), switched_off, now - set_ago, "test")


# --- rules --------------------------------------------------------------------


def test_decide(rd):
    now = datetime.now(UTC)
    d = delay(rd, now=now)
    assert rd.decide(d, now, allow_run=False) == rd.KEEP
    assert rd.decide(d, now, allow_run=True) == rd.OVERRIDDEN
    fresh = delay(rd, set_ago=timedelta(seconds=5), now=now)
    assert rd.decide(fresh, now, allow_run=True) == rd.KEEP  # status lag, not an override
    over = delay(rd, hours=-1, now=now)
    assert rd.decide(over, now, allow_run=False) == rd.RESTORE
    assert rd.decide(over, now, allow_run=True) == rd.CLEAR
    assert rd.decide(replace(over, switched_off=False), now, allow_run=False) == rd.CLEAR  # leave it off


def test_json_round_trip_and_garbage(rd):
    d = delay(rd)
    assert rd.RainDelay.from_json(d.to_json()) == d
    for bad in (None, {}, {"until": "soon"}, {"until": "2026-01-01T00:00:00", "set_at": "2026-01-01T00:00:00", "switched_off": True}):
        assert rd.RainDelay.from_json(bad) is None


def test_check_until(rd):
    now = datetime.now(UTC)
    rd.check_until(now + timedelta(hours=1), now)
    for bad in (now, now - timedelta(1), now + timedelta(days=8), datetime.now() + timedelta(hours=1)):
        with pytest.raises(ValueError):
            rd.check_until(bad, now)


# --- coordinator ---------------------------------------------------------------


class Store:
    def __init__(self):
        self.data = None

    async def async_load(self):
        return self.data

    async def async_save(self, data):
        self.data = data


class SystemController(FakeController):
    """Adds the System ON/OFF endpoints."""

    def __init__(self):
        super().__init__()
        self.commands: list[str] = []
        self.ignore_commands = False
        self.fail_empty_run = False

    async def h_save(self, request):
        form = dict(await request.post()) if request.method == "POST" else {}
        if form.get("pgmNum") == "4":  # the empty Run Now that ends a manual run
            self.commands.append("empty run")
            return web.Response(status=500 if self.fail_empty_run else 200, text="done")
        return await super().h_save(request)

    async def h_stop(self, request):
        form = dict(await request.post())
        self.commands.append(f"stop={form['stop']}")
        if form["stop"] == "off" and not self.ignore_commands:
            self.status["allowRun"] = False
        return web.Response(text="done")

    async def h_run(self, request):
        self.commands.append("run")
        if not self.ignore_commands:
            self.status["allowRun"] = True
        return web.Response(text="done")


@pytest.fixture
def setup(coordinator_module, monkeypatch):
    import test_coordinator

    monkeypatch.setattr(coordinator_module, "WRITE_SETTLE_SECONDS", 0)
    monkeypatch.setattr(coordinator_module, "READBACK_RETRY_SECONDS", 0)
    monkeypatch.setattr(coordinator_module, "SYSTEM_RETRY_SECONDS", 0)
    monkeypatch.setattr(coordinator_module, "SYSTEM_COMMAND_TRUST_SECONDS", 0)
    original = web.Application

    @contextlib.asynccontextmanager
    async def _setup(ctl, store=None):
        def app_with_system_routes(*a, **k):
            app = original(*a, **k)
            app.router.add_post("/stopSprinklers.htm", ctl.h_stop)
            app.router.add_post("/runSprinklers.htm", ctl.h_run)
            return app

        monkeypatch.setattr(test_coordinator.web, "Application", app_with_system_routes)
        async with running(ctl) as port:
            monkeypatch.setattr(test_coordinator.web, "Application", original)
            c = coordinator_module.IrrigationCaddyCoordinator(None, "127.0.0.1", port)
            c.delay_store = store or Store()
            try:
                await c.async_load_rain_delay()
                await c.async_refresh()
                yield c
            finally:
                await c.async_close()

    return _setup


def later(**kw):
    return datetime.now(UTC) + timedelta(**kw)


def expire(c, rd):
    """Move the active delay's end into the past, as time passing would."""
    c.rain_delay = replace(c.rain_delay, until=later(seconds=-1), set_at=later(hours=-1))


def test_set_switches_off_and_saves_then_expiry_switches_on(setup, rd):
    async def go():
        ctl, store = SystemController(), Store()
        async with setup(ctl, store) as c:
            await c.async_set_rain_delay(later(hours=24), "8 mm forecast")
            assert ctl.commands == ["stop=off", "empty run"] and ctl.status["allowRun"] is False
            assert store.data["switched_off"] is True and c.data.rain_delay.reason == "8 mm forecast"
            await c.async_refresh()
            assert ctl.commands == ["stop=off", "empty run"]  # nothing more while it runs
            expire(c, rd)
            await c.async_refresh()
            assert ctl.commands == ["stop=off", "empty run", "empty run", "run"] and ctl.status["allowRun"] is True
            assert c.rain_delay is None and store.data == {} and c.data.allow_run is True

    asyncio.run(go())


def test_a_controller_already_off_stays_off(setup, rd):
    async def go():
        ctl = SystemController()
        ctl.status["allowRun"] = False
        async with setup(ctl) as c:
            await c.async_set_rain_delay(later(hours=2))
            expire(c, rd)
            await c.async_refresh()
            assert ctl.commands == [] and ctl.status["allowRun"] is False and c.rain_delay is None

    asyncio.run(go())


def test_extending_keeps_ownership_and_never_shortens(setup, rd):
    async def go():
        ctl = SystemController()
        async with setup(ctl) as c:
            first = await c.async_set_rain_delay(later(hours=48), "first")
            second = await c.async_set_rain_delay(later(hours=2))
            assert second.until == first.until and second.switched_off and second.reason == "first"
            assert ctl.commands == ["stop=off", "empty run"]
            third = await c.async_set_rain_delay(later(hours=72), "third")
            assert third.until > first.until and third.reason == "third"

    asyncio.run(go())


def test_switched_on_at_the_controller_overrides_the_delay(setup, rd):
    async def go():
        ctl = SystemController()
        async with setup(ctl) as c:
            await c.async_set_rain_delay(later(hours=24))
            ctl.status["allowRun"] = True  # someone pressed System ON on the controller
            await c.async_refresh()
            assert c.rain_delay is not None  # still inside the grace period
            c.rain_delay = replace(c.rain_delay, set_at=later(minutes=-5))
            await c.async_refresh()
            assert c.rain_delay is None and ctl.commands == ["stop=off", "empty run"]

    asyncio.run(go())


def test_manual_system_controls(setup, rd):
    async def go():
        ctl = SystemController()
        async with setup(ctl) as c:
            await c.async_set_rain_delay(later(hours=24))
            await c.async_stop_all()  # System switch off from HA: it is theirs now
            assert c.rain_delay.switched_off is False
            expire(c, rd)
            await c.async_refresh()
            assert ctl.status["allowRun"] is False and "run" not in ctl.commands
            await c.async_set_rain_delay(later(hours=1))
            await c.async_enable_system()  # switching it on ends the delay
            assert c.rain_delay is None

    asyncio.run(go())


def test_cancel(setup, rd):
    async def go():
        ctl = SystemController()
        async with setup(ctl) as c:
            assert await c.async_cancel_rain_delay() is False
            await c.async_set_rain_delay(later(hours=24))
            assert await c.async_cancel_rain_delay() is True
            assert ctl.status["allowRun"] is True and c.rain_delay is None

    asyncio.run(go())


def test_survives_a_restart_and_applies_a_delay_that_ended_meanwhile(setup, rd):
    async def go():
        ctl, store = SystemController(), Store()
        async with setup(ctl, store) as c:
            await c.async_set_rain_delay(later(hours=24))
        async with setup(ctl, store) as c:  # restart, still running
            assert c.rain_delay is not None and ctl.status["allowRun"] is False
            expire(c, rd)
            store.data = c.rain_delay.to_json()
        async with setup(ctl, store) as c:  # restart after it ended
            assert ctl.status["allowRun"] is True and c.rain_delay is None

    asyncio.run(go())


def test_failed_switch_on_is_retried(setup, rd):
    async def go():
        ctl = SystemController()
        async with setup(ctl) as c:
            await c.async_set_rain_delay(later(hours=24))
            expire(c, rd)
            ctl.ignore_commands = True
            await c.async_refresh()
            assert c.rain_delay is not None and c.data.allow_run is False  # kept, not forgotten
            ctl.ignore_commands = False
            await c.async_refresh()
            assert c.rain_delay is None and ctl.status["allowRun"] is True

    asyncio.run(go())


def test_failed_switch_off_raises(setup, rd, UpdateFailed):
    async def go():
        ctl = SystemController()
        ctl.ignore_commands = True
        async with setup(ctl) as c:
            with pytest.raises(UpdateFailed):
                await c.async_set_rain_delay(later(hours=24))
            c.rain_delay = replace(c.rain_delay, set_at=later(minutes=-5))
            await c.async_refresh()
            assert c.rain_delay is None  # the controller is still on, so nothing is being delayed

    asyncio.run(go())


def test_overdue_restore_raises_an_alert_and_clears_it(setup, rd):
    async def go():
        ctl, alerts = SystemController(), []
        async with setup(ctl) as c:
            c.restore_alert = alerts.append
            await c.async_set_rain_delay(later(hours=24))
            ctl.ignore_commands = True
            expire(c, rd)
            await c.async_refresh()
            assert alerts == []  # only just ended
            c.rain_delay = replace(c.rain_delay, until=later(minutes=-6))
            await c.async_refresh()
            await c.async_refresh()
            assert alerts == [True]  # once
            ctl.ignore_commands = False
            await c.async_refresh()
            assert alerts == [True, False] and ctl.status["allowRun"] is True

    asyncio.run(go())


def test_overdue_restore_alerts_when_the_controller_is_unreachable(setup, rd, UpdateFailed):
    async def go():
        ctl, alerts = SystemController(), []
        async with setup(ctl) as c:
            c.restore_alert = alerts.append
            await c.async_set_rain_delay(later(hours=24))
            c.rain_delay = replace(c.rain_delay, until=later(minutes=-6), set_at=later(hours=-1))
            ctl.status_fail = True
            with pytest.raises(UpdateFailed):
                await c.async_refresh()
            assert alerts == [True]

    asyncio.run(go())


def test_a_command_just_given_is_trusted_over_a_lagging_status(setup, rd, coordinator_module, monkeypatch):
    async def go():
        ctl = SystemController()
        async with setup(ctl) as c:
            monkeypatch.setattr(coordinator_module, "SYSTEM_COMMAND_TRUST_SECONDS", 60)
            await c.async_stop_all()          # a person switches it off
            ctl.status["allowRun"] = True     # status.json hasn't caught up
            d = await c.async_set_rain_delay(later(hours=2))
            assert d.switched_off is False    # so the delay doesn't claim it, or switch it on later

    asyncio.run(go())


def test_view_flags_an_overdue_restore_and_ignores_finished_runs(view, rd, coordinator_module):
    d = delayed_data(rd, coordinator_module, wed(6))
    n = view.next_watering(d, now=wed(6, 30))
    assert not n["will_run"] and n["reason"] == "restore_failed"
    d = delayed_data(rd, coordinator_module, wed(23, 59))
    d.rain_delay = replace(d.rain_delay, set_at=wed(12))  # set after the 07:00 run
    runs = view.calendar_runs(d, wed(), wed(day=3), now=wed(13))
    assert [(r["start"].hour, r["skipped"]) for r in runs] == [(7, False), (15, True)]


# --- what HA shows ------------------------------------------------------------


def wed(hour=0, minute=0, day=2):
    return datetime(2026, 12, day, hour, minute, tzinfo=PERTH)


def delayed_data(rd, coordinator_module, until, switched_off=True, allow_run=False):
    d = make_data(coordinator_module, allow_run=allow_run)
    off = entry(allow=False)
    d.programs = [off, entry(), off]
    d.rain_delay = rd.RainDelay(until, switched_off, wed(0), "rain")
    return d


def test_next_watering_and_calendar_skip_delayed_runs(view, rd, coordinator_module):
    d = delayed_data(rd, coordinator_module, wed(23, 59))
    n = view.next_watering(d, now=wed(5))
    assert n["start"] == wed(7, day=3) and n["will_run"] and n["reason"] is None
    assert n["rain_delay_until"] == "2026-12-02T23:59:00+08:00"
    runs = view.calendar_runs(d, wed(), wed(day=4), now=wed(5))
    assert [(r["start"].day, r["skipped"]) for r in runs] == [(2, True), (2, True), (3, False), (3, False)]
    assert runs[0]["summary"].endswith("(skipped: rain delay)")
    assert "switched off" not in runs[2]["description"]  # the delay switches it back on
    assert view.current_or_next_run(d, now=wed(5))["start"] == wed(7, day=3)


def test_a_start_just_after_the_delay_ends_counts_as_missed(view, rd, coordinator_module):
    d = delayed_data(rd, coordinator_module, wed(7))
    assert view.next_watering(d, now=wed(5))["start"] == wed(15)


def test_delay_on_a_controller_that_was_already_off(view, rd, coordinator_module):
    d = delayed_data(rd, coordinator_module, wed(12), switched_off=False)
    n = view.next_watering(d, now=wed(13))
    assert not n["will_run"] and n["reason"] == "system_off"
    assert view.next_watering(d, now=wed(5))["reason"] == "rain_delay"


# --- blueprint ----------------------------------------------------------------


def test_blueprint_defaults():
    yaml = pytest.importorskip("yaml")
    from pathlib import Path

    class Loader(yaml.SafeLoader):
        pass

    Loader.add_constructor("!input", lambda loader, node: f"!input {node.value}")
    path = Path(__file__).resolve().parent.parent / "blueprints/automation/irrigation_caddy/rain_delay.yaml"
    bp = yaml.load(path.read_text(encoding="utf-8"), Loader)
    inputs = bp["blueprint"]["input"]
    assert inputs["min_rain_mm"]["default"] == 5 and inputs["min_probability"]["default"] == 60
    used = {v.split()[1] for v in _strings(bp) if v.startswith("!input ")}
    assert used == set(inputs)  # every input is declared and used
    # One rain_delay call with a chosen controller, one without: only the key differs.
    choice = next(a for a in bp["actions"] if "if" in a)
    (named,), (plain,) = choice["then"], choice["else"]
    assert named["action"] == plain["action"] == "irrigation_caddy.rain_delay"
    assert named["data"] == {"config_entry_id": "!input controller", **plain["data"]}


def _strings(node):
    if isinstance(node, dict):
        for v in node.values():
            yield from _strings(v)
    elif isinstance(node, list):
        for v in node:
            yield from _strings(v)
    elif isinstance(node, str):
        yield node
