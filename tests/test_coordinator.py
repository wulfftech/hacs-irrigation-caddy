"""The locked write path against a fake controller speaking the real JSON / form formats.

The fake mirrors what was observed on firmware ICEthS1-2.0.197: the start-time text is
ignored in favour of stHr/stMin/merid, an omitted evenodd or everyNDays clears the
filter, slot 0 reports isOn=false, and every save rewrites a junk row 10.
"""
import asyncio
import contextlib

import pytest
from aiohttp import web


READBACK = 3  # read-back attempts per save


class FakeController:
    def __init__(self):
        self.programs = {
            1: self._blank(1),
            2: self._blank(2),
            3: self._blank(3),
        }
        self.programs[2].update(
            allow=True,
            days=dict.fromkeys(("mon", "tue", "wed", "thu", "fri", "sat", "sun"), True),
            times=[(7, 0, False), (11, 0, False), (15, 0, True), (0, 0, False), (0, 0, False)],
            durs=[5, 0, 5] + [0] * 6,
        )
        self.status = {"zoneNumber": 0, "progNumber": 0, "allowRun": True, "running": False,
                       "useSensor1": False, "isRaining": False, "zoneSecLeft": 0,
                       "progSecLeft": 0, "maxZones": 9}
        self.posts: list[dict] = []
        self.requests: list[str] = []
        self.ignore_posts = False        # firmware silently stores nothing
        self.stale_reads = 0             # flash lag: this many reads return the pre-save copy
        self.vars_fail_after_post = False
        self._snapshot = None
        self._posted = False
        self.junk = 207

    @staticmethod
    def _blank(n):
        return {"allow": False, "days": dict.fromkeys(
            ("mon", "tue", "wed", "thu", "fri", "sat", "sun"), False),
            "times": [(0, 0, False)] * 5, "durs": [5] + [0] * 8, "even_odd": 2, "every_n": 0}

    def _entry(self, n, view):
        p = view[n]
        return {
            "id": n,
            "allowRun": p["allow"],
            "startTimes": [{"hr": h, "min": m, "isOn": False if i == 0 else on}
                           for i, (h, m, on) in enumerate(p["times"])],
            "daysToRun": p["days"],
            "evenOdd": {"isEven": True, "isUse": p["even_odd"] != 2},
            "everyNDays": p["every_n"],
            "zoneDuration": [{"hr": d // 60, "min": d % 60} for d in p["durs"]]
            + [{"hr": self.junk, "min": 147}],
        }

    def _view(self):
        if self._posted and self.stale_reads > 0:
            self.stale_reads -= 1
            return self._snapshot
        return self.programs

    def apply(self, form):
        n = int(form["pgmNum"])
        p = self.programs[n]
        p["allow"] = form["allowRun"] == "yes"
        p["days"] = {d: form.get(f"day_{d.capitalize()}") == "1"
                     for d in ("mon", "tue", "wed", "thu", "fri", "sat", "sun")}
        times = []
        for i in range(5):
            hr = int(form[f"stHr{i}"]) % 12 + (12 if form[f"merid{i}"] == "pm" else 0)
            times.append((hr, int(form[f"stMin{i}"]), form.get(f"stStat{i}") == "1"))
        p["times"] = times
        p["even_odd"] = int(form["evenodd"]) if "evenodd" in form else 2
        p["every_n"] = 0 if "evenodd" in form else int(form.get("everyNDays", 0))
        p["durs"] = [int(form[f"z{z}durHr"]) * 60 + int(form[f"z{z}durMin"]) for z in range(1, 10)]
        self.junk -= 4

    # --- handlers
    async def h_status(self, request):
        self.requests.append("status")
        if getattr(self, "status_fail", False):
            return web.Response(status=500)
        return web.json_response(self.status)

    async def h_names(self, request):
        return web.json_response(["Roses", "Front Lawn", "Side", "Back Rear", "Back Front", "", "", "", ""])

    async def h_programs(self, request):
        self.requests.append("programData")
        view = self._view()
        return web.json_response([self._entry(n, view) for n in (1, 2, 3)])

    async def h_settings(self, request):
        return web.json_response({"icVersion": "ICEthS1-2.0.197", "maxZRunTime": 40, "timezone": 8.0, "isDST": 0})

    async def h_vars(self, request):
        prog = int(request.query["program"])
        self.requests.append(f"vars{prog}")
        if self.vars_fail_after_post and self._posted:
            return web.Response(status=500)
        if prog == 4:
            return web.Response(text="var iv = {\n\tprogNumber : 'Run Now',\n\tzDur : [{hr:0, min:5}],\n};")
        p = self._view()[prog]
        return web.Response(
            text=f"var iv = {{\n\tprogNumber : '{prog}',\n\teveryNDays : {p['every_n']},\n\tevenOdd : {p['even_odd']},\n}};")

    async def h_save(self, request):
        if request.method == "GET":  # the trap: a bare GET answers "done" without saving
            return web.Response(text="done")
        form = dict(await request.post())
        self.posts.append(form)
        self._snapshot = {n: dict(p) for n, p in self.programs.items()}
        self._snapshot = {n: {**p, "times": list(p["times"])} for n, p in self.programs.items()}
        if not self.ignore_posts:
            self.apply(form)
        self._posted = True
        return web.Response(text="done")


@contextlib.asynccontextmanager
async def running(ctl):
    app = web.Application()
    app.router.add_get("/status.json", ctl.h_status)
    app.router.add_get("/zoneNames.json", ctl.h_names)
    app.router.add_get("/programData.json", ctl.h_programs)
    app.router.add_get("/settingsVars.json", ctl.h_settings)
    app.router.add_get("/js/indexVarsDyn.js", ctl.h_vars)
    app.router.add_route("*", "/program.htm", ctl.h_save)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    port = runner.addresses[0][1]
    try:
        yield port
    finally:
        await runner.cleanup()


@pytest.fixture
def make(coordinator_module, monkeypatch):
    monkeypatch.setattr(coordinator_module, "WRITE_SETTLE_SECONDS", 0)
    monkeypatch.setattr(coordinator_module, "READBACK_RETRY_SECONDS", 0)

    @contextlib.asynccontextmanager
    async def _make(ctl):
        async with running(ctl) as port:
            coord = coordinator_module.IrrigationCaddyCoordinator(None, "127.0.0.1", port)
            try:
                await coord.async_refresh()
                yield coord
            finally:
                await coord.async_close()

    return _make


def run(coro):
    return asyncio.run(coro)


def test_toggle_keeps_even_odd_and_parked_times(make, sched):
    async def go():
        ctl = FakeController()
        ctl.programs[2]["even_odd"] = 1  # set from the controller's own UI
        async with make(ctl) as c:
            await c.async_set_program_enabled(2, False)
            assert ctl.posts[-1]["evenodd"] == "1" and ctl.posts[-1]["allowRun"] == "no"
            assert ctl.programs[2]["even_odd"] == 1
            assert ctl.programs[2]["times"][1] == (11, 0, False)  # parked time survived
            assert ctl.programs[2]["times"][2] == (15, 0, True)
    run(go())


def test_apply_confirms_and_updates_data(make, sched):
    async def go():
        ctl = FakeController()
        async with make(ctl) as c:
            result = await c.async_apply_schedule(
                2, lambda cur: sched.apply_changes(cur, zone_durations={1: 9}, shown_zones=[1, 2, 3]))
            assert result.state == "confirmed"
            assert "Roses: 5 -> 9 min" in result.changes
            assert ctl.programs[2]["durs"][:3] == [9, 0, 0]
            assert c.data.schedule(2).durations[0] == 9
    run(go())


def test_unchanged_does_not_post(make, sched):
    async def go():
        ctl = FakeController()
        async with make(ctl) as c:
            result = await c.async_apply_schedule(2, lambda cur: cur)
            assert result.state == "unchanged" and ctl.posts == []
    run(go())


def test_dry_run_does_not_post(make, sched):
    async def go():
        ctl = FakeController()
        async with make(ctl) as c:
            result = await c.async_apply_schedule(
                2, lambda cur: sched.apply_changes(cur, enabled=False), dry_run=True)
            assert result.state == "dry_run" and ctl.posts == [] and "Disabled" in result.changes
    run(go())


def test_conflict_when_expected_is_stale(make, sched):
    async def go():
        ctl = FakeController()
        async with make(ctl) as c:
            seen = await c.async_read_schedule(2)
            ctl.programs[2]["durs"][0] = 20  # someone edits on the controller's own UI
            with pytest.raises(sched.ScheduleConflict) as err:
                await c.async_apply_schedule(2, lambda cur: sched.apply_changes(cur, enabled=False), expected=seen)
            assert err.value.live.durations[0] == 20 and ctl.posts == []
    run(go())


def test_busy_program_is_refused_for_edits_but_not_the_enable_switch(make, sched):
    async def go():
        ctl = FakeController()
        ctl.status.update(running=True, progNumber=2)
        async with make(ctl) as c:
            with pytest.raises(sched.ScheduleBusy):
                await c.async_apply_schedule(2, lambda cur: sched.apply_changes(cur, zone_durations={1: 9}))
            assert ctl.posts == []
            # "rain detected: disable program 2" must still work mid-run
            await c.async_set_program_enabled(2, False)
            assert ctl.posts[-1]["allowRun"] == "no"
            await c.async_set_program_enabled(3, True)  # another program, needs strict=False
            assert len(ctl.posts) == 2
    run(go())


def test_validation_blocks_save(make, sched):
    async def go():
        ctl = FakeController()
        async with make(ctl) as c:
            with pytest.raises(sched.ScheduleInvalid) as err:
                await c.async_apply_schedule(
                    2, lambda cur: sched.apply_changes(cur, days=[]))
            assert err.value.errors == ["no_days"] and ctl.posts == []
    run(go())


def test_flash_lag_is_retried(make, sched):
    async def go():
        ctl = FakeController()
        ctl.stale_reads = 2  # first two read-back reads still show the old schedule
        async with make(ctl) as c:
            result = await c.async_set_program_enabled(2, False) or None
            assert ctl.programs[2]["allow"] is False
    run(go())


def test_readback_failure_is_unconfirmed_not_an_error(make, sched):
    async def go():
        ctl = FakeController()
        ctl.vars_fail_after_post = True
        async with make(ctl) as c:
            result = await c.async_apply_schedule(2, lambda cur: sched.apply_changes(cur, enabled=False), strict=False)
            assert result.state == "saved_unconfirmed" and ctl.programs[2]["allow"] is False
    run(go())


def test_controller_that_ignores_the_post_raises(make, sched):
    async def go():
        ctl = FakeController()
        ctl.ignore_posts = True
        async with make(ctl) as c:
            before = ctl.requests.count("programData")
            with pytest.raises(sched.ScheduleUnverified):
                await c.async_set_program_enabled(2, False)
            # a POST was attempted, so HA refreshed rather than keep showing the old schedule
            assert ctl.requests.count("programData") > before + READBACK
    run(go())


@pytest.mark.parametrize("program", [0, 4])
def test_other_programs_are_rejected_without_traffic(make, sched, program):
    async def go():
        ctl = FakeController()
        async with make(ctl) as c:
            n = len(ctl.requests)
            with pytest.raises(sched.ScheduleInvalid):
                await c.async_apply_schedule(program, lambda cur: cur)
            assert ctl.requests == ctl.requests[:n] and ctl.posts == []
    run(go())


def test_poll_is_sequential_and_filters_are_cached(make, sched):
    async def go():
        ctl = FakeController()
        ctl.programs[1]["even_odd"] = 0
        async with make(ctl) as c:
            assert c.data.schedule(1).day_filter == "odd"
            first = sum(r.startswith("vars") and r != "vars4" for r in ctl.requests)
            assert first == 3
            await c.async_refresh()
            assert sum(r.startswith("vars") and r != "vars4" for r in ctl.requests) == 3  # not re-read
            assert c.data.controller_tz().utcoffset(None).total_seconds() == 8 * 3600
    run(go())


def test_slot0_is_armed_in_polled_data(make, sched):
    async def go():
        ctl = FakeController()
        async with make(ctl) as c:
            assert c.data.programs[0]["startTimes"][0]["isOn"] is True  # midnight slot 0 counts
    run(go())


def test_failed_status_fails_the_poll_without_more_requests(make, coordinator_module, UpdateFailed):
    async def go():
        ctl = FakeController()
        async with make(ctl) as c:
            ctl.status_fail = True
            n = len(ctl.requests)
            with pytest.raises(UpdateFailed):
                await c.async_refresh()
            assert ctl.requests[n:] == ["status"]  # nothing else was asked of a sick controller
    run(go())
