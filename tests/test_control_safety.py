"""Stop and off controls: what reaches the controller, and what HA says about it.

The fake adds the run and stop endpoints to the schedule one, can lag status.json
behind a run, and counts how many requests are in flight at once.
"""
import asyncio
import contextlib
import importlib
from datetime import timedelta

import pytest
from aiohttp import web

from test_coordinator import FakeController


class Controls(FakeController):
    def __init__(self):
        super().__init__()
        self.commands: list[str] = []
        self.lag = False             # status.json does not show a new run yet
        self.ignore_commands = False  # answers 200 without acting
        self.fail_run = False        # starts the run, but the reply is lost
        self.fail_stop = False
        self.read_delay = 0.0
        self.in_flight = 0
        self.max_in_flight = 0
        self.fail: set[str] = set()  # paths that answer 500

    def water(self, zone, prog=4):
        self.status.update(running=True, zoneNumber=zone, progNumber=prog)

    def idle(self):
        self.status.update(running=False, zoneNumber=0, progNumber=0)

    async def h_save(self, request):
        form = dict(await request.post())
        if form.get("pgmNum") != "4":
            self.posts.append(form)
            self._snapshot = {n: {**p, "times": list(p["times"])} for n, p in self.programs.items()}
            self.apply(form)
            self._posted = True
            return web.Response(text="done")
        zones = [z for z in range(1, 10) if form[f"z{z}durMin"] != "0" or form[f"z{z}durHr"] != "0"]
        self.commands.append(f"zone {zones[0]}")
        if not self.lag and not self.ignore_commands:
            self.water(zones[0])
        return web.Response(status=500 if self.fail_run else 200, text="done")

    async def h_stop(self, request):
        form = dict(await request.post())
        self.commands.append(f"stop={form['stop']}")
        if self.fail_stop:
            return web.Response(status=500)
        if not self.ignore_commands:
            self.idle()
            if form["stop"] == "off":
                self.status["allowRun"] = False
        return web.Response(text="done")

    async def h_on(self, request):
        self.commands.append("on")
        if not self.ignore_commands:
            self.status["allowRun"] = True
        return web.Response(text="done")

    async def h_program(self, request):
        self.commands.append("program")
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
