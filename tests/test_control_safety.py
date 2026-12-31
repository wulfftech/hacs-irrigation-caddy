"""Stop and off controls: what reaches the controller, and what HA says about it.

The fake adds the run and stop endpoints to the schedule one, can lag status.json
behind a run, and counts how many requests are in flight at once.
"""
import asyncio
import contextlib
import importlib
import time
from datetime import datetime, timedelta, timezone

import pytest
from aiohttp import web

from test_coordinator import FakeController


class Controls(FakeController):
    def __init__(self):
        super().__init__()
        self.commands: list[str] = []
        self.run_forms: list[dict] = []  # Run Now and Run Program submissions
        self.lag = False             # status.json does not show a new run yet
        self.ignore_commands = False  # answers 200 without acting
        self.fail_run = False        # starts the run, but the reply is lost
        self.fail_stop = False
        self.read_delay = 0.0
        self.in_flight = 0
        self.max_in_flight = 0
        self.fail: set[str] = set()  # paths that answer 500
        self.queue: list[int] = []     # zones of the run still to water
        self.paused: list[int] = []    # a run that stop=off has hidden
        self.paused_prog = 0           # 4 for a manual run, 1-3 for a scheduled one
        self.gap_reads = 0             # reads that show idle after each skip
        self._gap = 0
        self.run_delay = 0.0           # how long a run takes to be answered
        self.hidden_until = 0.0        # status.json shows nothing watering before this
        self.fail_stops = 0            # this many stops answer 500, then they work

    async def h_status(self, request):
        if self._gap or time.monotonic() < self.hidden_until:
            self._gap = max(0, self._gap - 1)
            self.requests.append("status")
            return web.json_response({**self.status, "running": False, "zoneNumber": 0})
        return await super().h_status(request)

    def water(self, zone, prog=4, then=()):
        self.status.update(running=True, zoneNumber=zone, progNumber=prog)
        self.queue = list(then)

    def idle(self):
        self.status.update(running=False, zoneNumber=0, progNumber=0)
        self.queue = []

    async def h_save(self, request):
        form = dict(await request.post())
        if form.get("pgmNum") != "4":
            self.posts.append(form)
            self._snapshot = {n: {**p, "times": list(p["times"])} for n, p in self.programs.items()}
            self.apply(form)
            self._posted = True
            return web.Response(text="done")
        zones = [z for z in range(1, 10) if form[f"z{z}durMin"] != "0" or form[f"z{z}durHr"] != "0"]
        if not zones:  # ends a manual run, hidden or not; a scheduled run ignores it
            self.commands.append("empty run")
            if not self.ignore_commands:
                if self.status["progNumber"] == 4:
                    self.idle()
                if self.paused_prog == 4:
                    self.paused = []
            return web.Response(status=500 if self.fail_run else 200, text="done")
        self.run_forms.append(form)
        self.commands.append(f"zone {zones[0]}")
        await asyncio.sleep(self.run_delay)
        if not self.lag and not self.ignore_commands:
            self.water(zones[0], then=zones[1:])
        return web.Response(status=500 if self.fail_run else 200, text="done")

    async def h_stop(self, request):
        form = dict(await request.post())
        self.commands.append(f"stop={form['stop']}")
        if self.fail_stop or self.fail_stops:
            self.fail_stops = max(0, self.fail_stops - 1)
            return web.Response(status=500)
        if not self.ignore_commands:
            if form["stop"] == "off":
                if self.status["running"]:
                    self.paused = [self.status["zoneNumber"], *self.queue]
                    self.paused_prog = self.status["progNumber"]
                self.idle()
                self.status["allowRun"] = False
            elif self.queue:  # only skips to the next zone
                self.water(self.queue[0], prog=self.status["progNumber"], then=self.queue[1:])
                self._gap = self.gap_reads
            else:
                self.idle()
        return web.Response(text="done")

    async def h_on(self, request):
        self.commands.append("on")
        if not self.ignore_commands:
            self.status["allowRun"] = True
            if self.paused:
                self.water(self.paused[0], prog=self.paused_prog, then=self.paused[1:])
                self.paused = []
        return web.Response(text="done")

    async def h_program(self, request):
        self.run_forms.append(dict(await request.post()))
        self.commands.append("program")
        await asyncio.sleep(self.run_delay)
        return web.Response(text="done")


@contextlib.asynccontextmanager
async def serve(ctl):
    @web.middleware
    async def watch(request, handler):
        ctl.in_flight += 1
        ctl.max_in_flight = max(ctl.max_in_flight, ctl.in_flight)
        try:
            if request.method == "GET":
                await asyncio.sleep(ctl.read_delay)
            if request.path in ctl.fail:
                return web.Response(status=500)
            return await handler(request)
        finally:
            ctl.in_flight -= 1

    app = web.Application(middlewares=[watch])
    r = app.router
    r.add_get("/status.json", ctl.h_status)
    r.add_get("/zoneNames.json", ctl.h_names)
    r.add_get("/programData.json", ctl.h_programs)
    r.add_get("/settingsVars.json", ctl.h_settings)
    r.add_get("/js/indexVarsDyn.js", ctl.h_vars)
    r.add_post("/program.htm", ctl.h_save)
    r.add_post("/stopSprinklers.htm", ctl.h_stop)
    r.add_post("/runSprinklers.htm", ctl.h_on)
    r.add_post("/runProgram.htm", ctl.h_program)
    runner = web.AppRunner(app)
    await runner.setup()
    await web.TCPSite(runner, "127.0.0.1", 0).start()
    try:
        yield runner.addresses[0][1]
    finally:
        await runner.cleanup()


class Entry:
    entry_id = "e1"
    options: dict = {}


@pytest.fixture
def make(coordinator_module, monkeypatch):
    for name in ("WRITE_SETTLE_SECONDS", "READBACK_RETRY_SECONDS", "SYSTEM_RETRY_SECONDS",
                 "COMMAND_SETTLE_SECONDS"):
        monkeypatch.setattr(coordinator_module, name, 0)

    @contextlib.asynccontextmanager
    async def _make(ctl):
        async with serve(ctl) as port:
            c = coordinator_module.IrrigationCaddyCoordinator(None, "127.0.0.1", port)
            try:
                await c.async_refresh()
                # As in Home Assistant, a refresh after a command never raises.
                strict = c.async_refresh

                async def quiet():
                    with contextlib.suppress(Exception):
                        await strict()

                c.async_refresh = quiet
                yield c
            finally:
                await c.async_close()

    return _make


@pytest.fixture(scope="module")
def switch():
    return importlib.import_module("irrigation_caddy.switch")


@pytest.fixture(scope="module")
def button():
    return importlib.import_module("irrigation_caddy.button")


@pytest.fixture(scope="module")
def HomeAssistantError():
    return importlib.import_module("homeassistant.exceptions").HomeAssistantError


@pytest.fixture(scope="module")
def rd():
    return importlib.import_module("irrigation_caddy.raindelay")


def run(coro):
    return asyncio.run(coro)


# --- R1: turning a zone off ----------------------------------------------------


def test_off_before_status_catches_up_sends_the_stop(make, switch):
    async def go():
        ctl = Controls()
        ctl.lag = True
        async with make(ctl) as c:
            zone = switch.IrrigationCaddyZoneSwitch(c, Entry(), 3)
            await zone.async_turn_on()
            await zone.async_turn_off()
            assert ctl.commands == ["zone 3", "stop=active"]
            assert zone.is_on is False
    run(go())


def test_off_stops_a_run_started_elsewhere_since_the_last_poll(make, switch):
    async def go():
        ctl = Controls()
        async with make(ctl) as c:
            ctl.water(3)  # from the controller's own page; HA's data still says idle
            await switch.IrrigationCaddyZoneSwitch(c, Entry(), 3).async_turn_off()
            assert ctl.commands == ["stop=active"]
    run(go())


def test_off_after_a_run_whose_reply_was_lost_sends_the_stop(make, switch, HomeAssistantError):
    async def go():
        ctl = Controls()
        ctl.lag, ctl.fail_run = True, True
        async with make(ctl) as c:
            zone = switch.IrrigationCaddyZoneSwitch(c, Entry(), 3)
            with pytest.raises(HomeAssistantError):
                await zone.async_turn_on()
            await zone.async_turn_off()
            assert ctl.commands == ["zone 3", "stop=active"]
    run(go())


def test_off_sends_the_stop_when_status_cannot_be_read(make, switch, HomeAssistantError):
    async def go():
        ctl = Controls()
        async with make(ctl) as c:
            ctl.fail.add("/status.json")
            with pytest.raises(HomeAssistantError):  # sent, but cannot be confirmed
                await switch.IrrigationCaddyZoneSwitch(c, Entry(), 3).async_turn_off()
            assert ctl.commands == ["stop=active"]
    run(go())


def test_off_leaves_another_zone_watering(make, switch):
    async def go():
        ctl = Controls()
        async with make(ctl) as c:
            await switch.IrrigationCaddyZoneSwitch(c, Entry(), 5).async_turn_on()
            await switch.IrrigationCaddyZoneSwitch(c, Entry(), 3).async_turn_off()
            assert ctl.commands == ["zone 5"] and ctl.status["zoneNumber"] == 5
    run(go())


def test_a_zone_off_after_its_confirmed_stop_leaves_others_alone(make, switch):
    async def go():
        ctl = Controls()
        async with make(ctl) as c:
            zone = switch.IrrigationCaddyZoneSwitch(c, Entry(), 3)
            await zone.async_turn_on()
            await zone.async_turn_off()
            ctl.water(5, prog=1)  # a scheduled program, later
            await zone.async_turn_off()
            assert ctl.commands == ["zone 3", "stop=active"]
    run(go())


def test_repeating_run_now_counts_as_commanding_its_zones(make, switch):
    async def go():
        ctl = Controls()
        ctl.lag = True
        async with make(ctl) as c:
            c.data.run_now_durations = [{"hr": 0, "min": 0}] * 2 + [{"hr": 0, "min": 5}]
            await c.async_run_now_repeat()
            await switch.IrrigationCaddyZoneSwitch(c, Entry(), 3).async_turn_off()
            assert ctl.commands == ["zone 3", "stop=active"]
    run(go())


# --- A zone off right after Run Program ------------------------------------------


@pytest.mark.parametrize("watering", [0, 5])
def test_off_after_run_program_before_status_catches_up_sends_the_stop(
    make, switch, button, coordinator_module, monkeypatch, watering
):
    async def go():
        ctl = Controls()
        async with make(ctl) as c:
            if watering:
                ctl.water(watering)  # status.json still shows the run being replaced
            monkeypatch.setattr(coordinator_module, "COMMAND_SETTLE_SECONDS", 0.2)
            await button.IrrigationCaddyProgramRunButton(c, Entry(), 2).async_press()
            asyncio.get_running_loop().call_later(0.05, ctl.water, 1)  # the run shows up late
            await switch.IrrigationCaddyZoneSwitch(c, Entry(), 1).async_turn_off()
            assert ctl.commands == ["program", "stop=active"]
    run(go())


def test_off_for_a_zone_the_run_program_does_not_water_leaves_it_alone(make, switch):
    async def go():
        ctl = Controls()
        async with make(ctl) as c:
            await c.async_run_program(2)  # zones 1 and 3
            ctl.water(1)
            await switch.IrrigationCaddyZoneSwitch(c, Entry(), 5).async_turn_off()
            assert ctl.commands == ["program"]
    run(go())


def test_off_for_a_waiting_zone_does_not_skip_the_one_watering(make, switch):
    async def go():
        ctl = Controls()
        async with make(ctl) as c:
            ctl.fail.add("/programData.json")  # so every zone counts as part of the run
            await c.async_run_program(2)
            ctl.water(1, then=[3])
            await switch.IrrigationCaddyZoneSwitch(c, Entry(), 3).async_turn_off()
            assert ctl.commands == ["program"] and ctl.status["zoneNumber"] == 1
    run(go())


def test_off_for_the_zone_watering_moves_the_run_to_the_next(make, switch):
    async def go():
        ctl = Controls()
        async with make(ctl) as c:
            ctl.water(1, then=[3])
            await switch.IrrigationCaddyZoneSwitch(c, Entry(), 1).async_turn_off()
            assert ctl.commands == ["stop=active"] and ctl.status["zoneNumber"] == 3
    run(go())


def test_off_sends_the_stop_when_status_shows_nothing_watering(make, switch):
    async def go():
        ctl = Controls()  # a run started elsewhere may not show in status.json yet
        async with make(ctl) as c:
            await switch.IrrigationCaddyZoneSwitch(c, Entry(), 3).async_turn_off()
            assert ctl.commands == ["stop=active"]
    run(go())


# --- Ending a run --------------------------------------------------------------


def test_stop_watering_ends_a_manual_run(make):
    async def go():
        ctl = Controls()
        async with make(ctl) as c:
            ctl.water(2, then=[4, 5])
            await c.async_stop_zone()
            assert ctl.commands == ["empty run"] and ctl.status["running"] is False
    run(go())


@pytest.mark.parametrize("gap_reads", [0, 1])
def test_stop_watering_steps_through_a_scheduled_runs_zones(make, gap_reads):
    async def go():
        ctl = Controls()
        ctl.gap_reads = gap_reads  # status.json reads idle for a moment between zones
        async with make(ctl) as c:
            ctl.water(2, prog=1, then=[4, 5])
            await c.async_stop_zone()
            assert ctl.commands == ["empty run", "stop=active", "stop=active", "stop=active"]
            assert ctl.status["running"] is False and ctl.queue == []
    run(go())


def test_stop_watering_skips_zones_when_status_cannot_be_read(make, UpdateFailed):
    async def go():
        ctl = Controls()
        async with make(ctl) as c:
            ctl.water(2, prog=1, then=[4])
            ctl.fail.add("/status.json")
            with pytest.raises(UpdateFailed, match="not confirmed"):
                await c.async_stop_zone()
            assert ctl.commands[:3] == ["empty run", "stop=active", "stop=active"]
            assert ctl.status["running"] is False
    run(go())


def test_system_off_switches_off_first_then_ends_a_manual_run(make):
    async def go():
        ctl = Controls()
        async with make(ctl) as c:
            ctl.water(2, then=[4, 5])
            await c.async_stop_all()
            assert ctl.commands == ["stop=off", "empty run"]
            await c.async_enable_system()
            assert ctl.status["running"] is False
    run(go())


def test_system_off_leaves_a_scheduled_run_to_the_clock(make):
    async def go():
        ctl = Controls()
        async with make(ctl) as c:
            ctl.water(2, prog=1, then=[4])
            await c.async_stop_all()
            assert ctl.commands == ["stop=off", "empty run"] and ctl.status["running"] is False
            await c.async_enable_system()
            assert (ctl.status["running"], ctl.status["zoneNumber"]) == (True, 2)
    run(go())


def test_system_off_reports_a_manual_run_it_could_not_end(make, switch, HomeAssistantError):
    async def go():
        ctl = Controls()
        async with make(ctl) as c:
            ctl.water(2, then=[4])
            ctl.fail.add("/program.htm")
            with pytest.raises(HomeAssistantError, match="^The system is off.*Press Stop Watering"):
                await switch.IrrigationCaddySystemSwitch(c, Entry()).async_turn_off()
            assert ctl.commands == ["stop=off"] and ctl.status["allowRun"] is False
    run(go())


def test_a_manual_run_is_ended_even_if_system_off_fails(make, UpdateFailed):
    async def go():
        ctl = Controls()
        async with make(ctl) as c:
            ctl.water(2)
            ctl.fail_stop = True
            with pytest.raises(Exception):
                await c.async_stop_all()
            assert ctl.commands == ["stop=off", "empty run"] and ctl.status["running"] is False
    run(go())


def test_stop_watering_while_off_reports_a_manual_run_it_could_not_end(make, UpdateFailed):
    async def go():
        ctl = Controls()
        async with make(ctl) as c:
            ctl.status["allowRun"] = False
            ctl.fail.add("/program.htm")
            with pytest.raises(UpdateFailed, match="not ended"):
                await c.async_stop_zone()
    run(go())


def test_stop_watering_succeeds_when_skipping_did_what_the_empty_run_could_not(make):
    async def go():
        ctl = Controls()
        async with make(ctl) as c:
            ctl.water(2)
            ctl.fail.add("/program.htm")
            await c.async_stop_zone()
            assert ctl.commands == ["stop=active"] and ctl.status["running"] is False
    run(go())


def test_a_rain_delay_ends_a_manual_run_so_it_does_not_resume(make, rd):
    async def go():
        ctl = Controls()
        async with make(ctl) as c:
            ctl.water(2, then=[4])
            await c.async_set_rain_delay(datetime.now(timezone.utc) + timedelta(hours=1))
            assert ctl.commands == ["stop=off", "empty run"]
            await c.async_cancel_rain_delay()
            assert ctl.commands[-1] == "on" and ctl.status["running"] is False
    run(go())


def test_ending_a_rain_delay_clears_a_manual_run_it_missed(make, rd):
    async def go():
        ctl = Controls()
        async with make(ctl) as c:
            ctl.water(2, then=[4])
            ctl.fail.add("/program.htm")
            await c.async_set_rain_delay(datetime.now(timezone.utc) + timedelta(hours=1))
            ctl.fail.clear()
            await c.async_cancel_rain_delay()
            assert ctl.commands == ["stop=off", "empty run", "on"]
            assert ctl.status["running"] is False
    run(go())


def test_ending_a_delay_leaves_a_controller_already_on_watering(make, rd):
    async def go():
        ctl = Controls()
        async with make(ctl) as c:
            await c.async_set_rain_delay(datetime.now(timezone.utc) + timedelta(hours=1))
            ctl.status["allowRun"] = True  # switched on at the controller
            ctl.water(3)
            await c.async_cancel_rain_delay()
            assert ctl.commands == ["stop=off", "empty run", "on"]
            assert ctl.status["zoneNumber"] == 3
    run(go())


def test_cancelling_no_delay_does_not_stop_system_off_being_confirmed(make, UpdateFailed):
    async def go():
        ctl = Controls()
        async with make(ctl) as c:
            ctl.ignore_commands = True
            off = asyncio.create_task(c.async_stop_all())
            await asyncio.sleep(0)
            assert await c.async_cancel_rain_delay() is False
            with pytest.raises(UpdateFailed):
                await off
    run(go())


def test_a_run_asked_for_during_system_off_is_not_sent(make, UpdateFailed):
    async def go():
        ctl = Controls()
        async with make(ctl) as c:
            off = asyncio.create_task(c.async_stop_all())
            await asyncio.sleep(0)
            with pytest.raises(UpdateFailed):
                await c.async_run_zone(3, 5)
            await off
            assert not any(cmd.startswith("zone") for cmd in ctl.commands)
    run(go())


def test_a_dropped_run_does_not_make_stop_watering_give_up(make, UpdateFailed):
    async def go():
        ctl = Controls()
        async with make(ctl) as c:
            ctl.water(2)
            ctl.ignore_commands = True
            ctl.read_delay = 0.3
            poll = asyncio.create_task(c.async_refresh())
            await asyncio.sleep(0.01)
            stop = asyncio.create_task(c.async_stop_zone())
            await asyncio.sleep(0)
            start = asyncio.create_task(c.async_run_zone(6, 5))
            await asyncio.sleep(0)
            off = asyncio.create_task(c.async_stop_zone_switch(6))  # drops that run
            results = await asyncio.gather(stop, start, off, poll, return_exceptions=True)
            assert isinstance(results[0], UpdateFailed) and isinstance(results[1], UpdateFailed)
    run(go())


def test_a_zone_off_while_its_run_is_unanswered_stops_it(
    make, coordinator_module, monkeypatch
):
    async def go():
        ctl = Controls()
        async with make(ctl) as c:
            ctl.water(5)  # the run being replaced
            ctl.run_delay = 0.1
            monkeypatch.setattr(coordinator_module, "COMMAND_SETTLE_SECONDS", 0.2)
            start = asyncio.create_task(c.async_run_zone(3, 5))
            await asyncio.sleep(0.03)
            await c.async_stop_zone_switch(3)
            await start
            assert ctl.commands == ["zone 3", "stop=active"] and ctl.status["running"] is False
    run(go())


def test_a_zone_just_turned_on_is_stopped_whatever_status_still_shows(
    make, switch, coordinator_module, monkeypatch
):
    async def go():
        ctl = Controls()
        ctl.lag = True
        async with make(ctl) as c:
            monkeypatch.setattr(coordinator_module, "COMMAND_SETTLE_SECONDS", 1.0)
            ctl.water(5)  # the run about to be replaced
            zone = switch.IrrigationCaddyZoneSwitch(c, Entry(), 3)
            await zone.async_turn_on()
            await zone.async_turn_off()
            assert ctl.commands == ["zone 3", "stop=active"]
    run(go())


def test_a_run_asked_for_while_stopping_is_left_running(make, coordinator_module, monkeypatch):
    async def go():
        ctl = Controls()
        async with make(ctl) as c:
            monkeypatch.setattr(coordinator_module, "WRITE_SETTLE_SECONDS", 0.2)
            ctl.water(2, prog=1, then=[4])
            stop = asyncio.create_task(c.async_stop_zone())
            await asyncio.sleep(0.1)
            await c.async_run_zone(6, 5)
            await stop
            assert ctl.commands == ["empty run", "zone 6"] and ctl.status["zoneNumber"] == 6
    run(go())


# --- R3: one request at a time, stops first -----------------------------------


def test_a_stop_does_not_wait_for_a_slow_poll_and_never_overlaps_it(make):
    async def go():
        ctl = Controls()
        async with make(ctl) as c:
            ctl.read_delay = 0.05
            c._filters.clear()
            c._filters_attempt_at = None  # the poll reads all eight endpoints
            poll = asyncio.create_task(c.async_refresh())
            await asyncio.sleep(0.02)
            n = len(ctl.requests)
            off = asyncio.create_task(c.async_stop_all())
            while "stop=off" not in ctl.commands:
                await asyncio.sleep(0.005)
            # only the request in flight goes before it
            assert len(ctl.requests) <= n + 1 and not poll.done()
            await asyncio.gather(poll, off)
            assert ctl.max_in_flight == 1
    run(go())


def test_runs_wait_their_turn(make):
    async def go():
        ctl = Controls()
        async with make(ctl) as c:
            ctl.read_delay = 0.02
            await asyncio.gather(c.async_refresh(), c.async_run_zone(3, 5),
                                 c.async_run_program(1))
            assert ctl.max_in_flight == 1
    run(go())


@pytest.mark.parametrize("stop", ["async_stop_zone", "async_stop_all"])
def test_a_run_still_waiting_when_a_stop_is_asked_for_is_not_sent(make, UpdateFailed, stop):
    async def go():
        ctl = Controls()
        async with make(ctl) as c:
            ctl.read_delay = 0.05
            poll = asyncio.create_task(c.async_refresh())
            await asyncio.sleep(0.01)
            start = asyncio.create_task(c.async_run_zone(3, 5))
            await asyncio.sleep(0)
            await getattr(c, stop)()
            with pytest.raises(UpdateFailed):
                await start
            await poll
            assert not any(cmd.startswith("zone") for cmd in ctl.commands)
    run(go())


def test_a_zone_off_does_not_cancel_another_zones_waiting_run(make):
    async def go():
        ctl = Controls()
        async with make(ctl) as c:
            ctl.water(3)
            ctl.read_delay = 0.02
            off = asyncio.create_task(c.async_stop_zone_switch(3))
            await asyncio.sleep(0)
            await asyncio.gather(off, c.async_run_zone(5, 5))
            assert "zone 5" in ctl.commands
    run(go())


def test_a_system_on_still_waiting_when_system_off_is_asked_for_is_not_sent(make, UpdateFailed):
    async def go():
        ctl = Controls()
        async with make(ctl) as c:
            ctl.read_delay = 0.05
            poll = asyncio.create_task(c.async_refresh())
            await asyncio.sleep(0.01)
            on = asyncio.create_task(c.async_enable_system())
            await asyncio.sleep(0)
            await c.async_stop_all()
            with pytest.raises(UpdateFailed):
                await on
            await poll
            assert "on" not in ctl.commands and ctl.status["allowRun"] is False
    run(go())


def test_a_delay_ending_during_system_off_does_not_switch_back_on(make, rd):
    async def go():
        ctl = Controls()
        async with make(ctl) as c:
            await c.async_set_rain_delay(c._now() + timedelta(hours=1))
            c.rain_delay = rd.RainDelay(c._now() - timedelta(seconds=1), True,
                                        c._now() - timedelta(hours=1))
            ctl.read_delay = 0.05
            poll = asyncio.create_task(c.async_refresh())  # about to restore
            await asyncio.sleep(0.01)
            await c.async_stop_all()
            await poll
            await c.async_refresh()
            assert "on" not in ctl.commands and ctl.status["allowRun"] is False
    run(go())


# --- R4: stop, off and on are read back ----------------------------------------


def test_an_ignored_stop_is_reported(make, UpdateFailed):
    async def go():
        ctl = Controls()
        async with make(ctl) as c:
            ctl.water(3)
            ctl.ignore_commands = True
            with pytest.raises(UpdateFailed):
                await c.async_stop_zone()
            with pytest.raises(UpdateFailed):
                await c.async_stop_all()
    run(go())


def test_an_ignored_system_on_keeps_the_rain_delay(make, rd, UpdateFailed):
    async def go():
        ctl = Controls()
        async with make(ctl) as c:
            await c.async_set_rain_delay(c._now() + timedelta(hours=1))
            ctl.ignore_commands = True
            with pytest.raises(UpdateFailed):
                await c.async_enable_system()
            assert c.rain_delay is not None and c.rain_delay.switched_off
    run(go())


# --- R5: stop and off stay callable --------------------------------------------


def test_stop_and_off_controls_stay_available_after_a_failed_poll(make, switch, button):
    async def go():
        ctl = Controls()
        async with make(ctl) as c:
            c.last_update_success = False
            assert switch.IrrigationCaddyZoneSwitch(c, Entry(), 3).available
            assert switch.IrrigationCaddySystemSwitch(c, Entry()).available
            assert button.IrrigationCaddyStopButton(c, Entry()).available
    run(go())


# --- R6: a failed secondary read ------------------------------------------------


def test_a_failed_read_keeps_the_last_good_values(make, switch):
    async def go():
        ctl = Controls()
        async with make(ctl) as c:
            before = c.data
            enabled = switch.IrrigationCaddyProgramEnableSwitch(c, Entry(), 1)
            assert enabled.is_on is False
            ctl.fail.update({"/programData.json", "/zoneNames.json", "/settingsVars.json"})
            before.max_zone_run_time, before.timezone_hours, before.is_dst = 60, 10.0, True
            await c.async_refresh()
            assert c.data is not before
            assert enabled.is_on is False
            assert c.data.programs == before.programs and c.data.zone_names[0] == "Roses"
            assert (c.data.max_zone_run_time, c.data.timezone_hours, c.data.is_dst) == (60, 10.0, True)
            assert c.data.firmware_version == before.firmware_version != ""
            assert c.data.zones_known
    run(go())


@pytest.mark.parametrize("path", ["/programData.json", "/zoneNames.json"])
def test_a_first_read_that_fails_is_unknown_not_a_default(make, switch, path):
    async def go():
        ctl = Controls()
        ctl.fail.add(path)
        async with make(ctl) as c:
            assert not c.data.zones_known  # so setup does not store a zone selection
            if path == "/programData.json":
                assert switch.IrrigationCaddyProgramEnableSwitch(c, Entry(), 1).is_on is None
    run(go())


# --- R8: failures are readable and leave the state right -------------------------


@pytest.mark.parametrize("cls,args", [
    ("IrrigationCaddyStopButton", ()),
    ("IrrigationCaddyProgramRunButton", (1,)),
    ("IrrigationCaddyRunNowRepeatButton", ()),
])
def test_button_failures_are_home_assistant_errors(make, button, HomeAssistantError, cls, args):
    async def go():
        ctl = Controls()
        async with make(ctl) as c:
            ctl.water(2)  # something for Stop Watering to fail to stop
            ctl.fail.update({"/stopSprinklers.htm", "/runProgram.htm", "/program.htm"})
            with pytest.raises(HomeAssistantError, match="Could not"):
                await getattr(button, cls)(c, Entry(), *args).async_press()
    run(go())


def test_a_failed_zone_stop_shows_the_zone_still_on(make, switch, HomeAssistantError):
    async def go():
        ctl = Controls()
        async with make(ctl) as c:
            zone = switch.IrrigationCaddyZoneSwitch(c, Entry(), 3)
            await zone.async_turn_on()
            ctl.fail_stop = True
            writes = zone.writes
            n = ctl.requests.count("status")
            with pytest.raises(HomeAssistantError, match="Could not stop zone 3"):
                await zone.async_turn_off()
            assert zone.is_on is True and zone.writes > writes + 1
            assert ctl.requests.count("status") > n  # refreshed although the POST failed
    run(go())


def test_system_switch_failures_are_home_assistant_errors(make, switch, HomeAssistantError):
    async def go():
        ctl = Controls()
        async with make(ctl) as c:
            system = switch.IrrigationCaddySystemSwitch(c, Entry())
            ctl.fail.update({"/stopSprinklers.htm", "/runSprinklers.htm"})
            with pytest.raises(HomeAssistantError, match="Could not switch the system off"):
                await system.async_turn_off()
            with pytest.raises(HomeAssistantError, match="Could not switch the system on"):
                await system.async_turn_on()
    run(go())


# --- R14: the enable switch and the run time cap --------------------------------


def test_enable_switch_works_on_a_program_over_the_cap(make, sched):
    async def go():
        ctl = Controls()
        ctl.programs[2]["durs"][0] = 55  # the cap read is 40
        async with make(ctl) as c:
            await c.async_set_program_enabled(2, False)
            assert ctl.programs[2]["allow"] is False and ctl.programs[2]["durs"][0] == 55
            with pytest.raises(sched.ScheduleInvalid):
                await c.async_apply_schedule(2, lambda cur: sched.apply_changes(
                    cur, zone_durations={1: 56}))
    run(go())


# --- status.json behind the controller ------------------------------------------


async def received(ctl, command):
    while command not in ctl.commands:
        await asyncio.sleep(0.005)


def slowly(monkeypatch, coordinator_module, **seconds):
    for name, value in seconds.items():
        monkeypatch.setattr(coordinator_module, f"{name.upper()}_SECONDS", value)


def test_stop_watering_outlasts_the_lag_of_a_run_it_did_not_send(
    make, coordinator_module, monkeypatch
):
    async def go():
        ctl = Controls()
        async with make(ctl) as c:
            slowly(monkeypatch, coordinator_module, write_settle=0.05, system_retry=0.2,
                   command_settle=0.4)
            ctl.water(2, prog=1, then=[4])  # the schedule has just started it
            ctl.hidden_until = time.monotonic() + 0.3
            await c.async_stop_zone()
            assert ctl.commands == ["empty run", "stop=active", "stop=active"]
            assert ctl.status["running"] is False
    run(go())


def test_nine_zones_can_be_skipped_with_every_gap_read(make):
    async def go():
        ctl = Controls()
        ctl.gap_reads = 1
        async with make(ctl) as c:
            ctl.water(1, prog=1, then=list(range(2, 10)))
            await c.async_stop_zone()
            assert ctl.status["running"] is False and ctl.commands.count("stop=active") == 9
    run(go())


def test_a_skip_that_fails_is_tried_again(make):
    async def go():
        ctl = Controls()
        async with make(ctl) as c:
            ctl.water(2, prog=1, then=[4])
            ctl.fail_stops = 1
            await c.async_stop_zone()
            assert ctl.status["running"] is False
    run(go())


def test_a_later_run_that_fails_does_not_make_stop_watering_give_up(
    make, coordinator_module, monkeypatch, UpdateFailed
):
    async def go():
        ctl = Controls()
        async with make(ctl) as c:
            slowly(monkeypatch, coordinator_module, write_settle=0.3)
            ctl.water(2, prog=1, then=[4])
            stop = asyncio.create_task(c.async_stop_zone())
            await received(ctl, "empty run")
            ctl.fail_run = True  # it starts, but the reply is lost
            with pytest.raises(Exception):
                await c.async_run_zone(6, 5)
            await stop
            assert "stop=active" in ctl.commands and ctl.status["running"] is False
    run(go())


def test_stop_watering_does_not_give_up_for_a_run_sent_before_it(
    make, coordinator_module, monkeypatch, UpdateFailed
):
    async def go():
        ctl = Controls()
        async with make(ctl) as c:
            slowly(monkeypatch, coordinator_module, write_settle=0.5)
            ctl.run_delay = 0.3
            start = asyncio.create_task(c.async_run_zone(3, 5))
            await received(ctl, "zone 3")
            stop = asyncio.create_task(c.async_stop_zone())
            await received(ctl, "empty run")
            ctl.water(3)
            ctl.ignore_commands = True
            with pytest.raises(UpdateFailed):
                await stop
            await start
    run(go())


def test_a_zone_off_leaves_a_run_that_was_queued_during_its_status_read(make):
    async def go():
        ctl = Controls()
        async with make(ctl) as c:
            ctl.water(1)
            ctl.read_delay = 0.3
            off = asyncio.create_task(c.async_stop_zone_switch(1))
            await asyncio.sleep(0.01)
            await c.async_run_zone(6, 5)
            await off
            assert ctl.commands == ["zone 6"] and ctl.status["zoneNumber"] == 6
    run(go())


def test_a_zone_off_trusts_no_status_while_its_run_is_unanswered(
    make, coordinator_module, monkeypatch
):
    async def go():
        ctl = Controls()
        ctl.lag = True
        async with make(ctl) as c:
            ctl.water(5)  # what status.json goes on showing
            ctl.run_delay = 0.05
            slowly(monkeypatch, coordinator_module, command_settle=0.1)
            start = asyncio.create_task(c.async_run_zone(3, 5))
            await asyncio.sleep(0.01)
            await c.async_stop_zone_switch(3)
            await start
            assert ctl.commands == ["zone 3", "stop=active"]
    run(go())


def test_a_zone_off_reads_again_if_a_run_was_answered_meanwhile(
    make, coordinator_module, monkeypatch
):
    async def go():
        ctl = Controls()
        async with make(ctl) as c:
            ctl.water(5)  # the run being replaced
            ctl.run_delay = 0.6  # longer than the lag allowed for
            slowly(monkeypatch, coordinator_module, command_settle=0.3)
            start = asyncio.create_task(c.async_run_program(2))  # zones 1 and 3
            await received(ctl, "program")
            asyncio.get_running_loop().call_later(0.75, ctl.water, 3)
            await c.async_stop_zone_switch(3)
            await start
            assert "stop=active" in ctl.commands
    run(go())


def test_a_rain_delay_drops_a_run_still_waiting(make, UpdateFailed):
    async def go():
        ctl = Controls()
        async with make(ctl) as c:
            ctl.read_delay = 0.3
            poll = asyncio.create_task(c.async_refresh())
            await asyncio.sleep(0.01)
            start = asyncio.create_task(c.async_run_zone(3, 5))
            await asyncio.sleep(0)
            await c._command_system(False)  # what setting a delay does
            with pytest.raises(UpdateFailed):
                await start
            await poll
            assert not any(cmd.startswith("zone") for cmd in ctl.commands)
    run(go())


def test_a_rain_delay_ends_a_manual_run_even_if_the_off_fails(make):
    async def go():
        ctl = Controls()
        async with make(ctl) as c:
            ctl.water(2)
            ctl.fail_stop = True
            with pytest.raises(Exception):
                await c.async_set_rain_delay(datetime.now(timezone.utc) + timedelta(hours=1))
            assert ctl.commands == ["stop=off", "empty run"] and ctl.status["running"] is False
    run(go())


RESTORES = ["async_cancel_rain_delay", "async_enable_system", "async_switch_system_on"]


@pytest.mark.parametrize("restore", RESTORES)
def test_every_way_of_ending_a_delay_clears_a_manual_run_first(make, restore):
    async def go():
        ctl = Controls()
        async with make(ctl) as c:
            ctl.water(2, then=[4])
            ctl.fail.add("/program.htm")
            await c.async_set_rain_delay(datetime.now(timezone.utc) + timedelta(hours=1))
            ctl.fail.clear()
            await getattr(c, restore)()
            assert ctl.commands == ["stop=off", "empty run", "on"]
            assert ctl.status["running"] is False and c.rain_delay is None
    run(go())


@pytest.mark.parametrize("restore", RESTORES)
def test_the_system_stays_off_while_a_manual_run_cannot_be_ended(make, UpdateFailed, restore):
    async def go():
        ctl = Controls()
        async with make(ctl) as c:
            ctl.water(2, then=[4])
            ctl.fail.add("/program.htm")
            await c.async_set_rain_delay(datetime.now(timezone.utc) + timedelta(hours=1))
            with pytest.raises(UpdateFailed, match="left off"):
                await getattr(c, restore)()
            assert "on" not in ctl.commands and ctl.status["allowRun"] is False
            assert c.rain_delay is not None  # so it is tried again
    run(go())


def test_system_off_during_a_restore_wins(make, UpdateFailed):
    async def go():
        ctl = Controls()
        async with make(ctl) as c:
            await c.async_set_rain_delay(datetime.now(timezone.utc) + timedelta(hours=1))
            ctl.read_delay = 0.3
            cancel = asyncio.create_task(c.async_cancel_rain_delay())
            await asyncio.sleep(0.01)  # reading status before switching on
            await c.async_stop_all()
            with pytest.raises(UpdateFailed):
                await cancel
            assert "on" not in ctl.commands and ctl.status["allowRun"] is False
    run(go())
