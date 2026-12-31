"""Every run and stop path, against a controller whose status.json lags behind."""
import asyncio

import pytest

from test_control_safety import Controls, Entry, HomeAssistantError, button, make, switch  # noqa: F401

ZONES = range(1, 10)


def lagging():
    ctl = Controls()
    ctl.lag = True
    return ctl


def minutes(form):
    return {z: (form[f"z{z}durHr"], form[f"z{z}durMin"]) for z in ZONES}


def run(coro):
    return asyncio.run(coro)


def test_run_zone_waters_only_that_zone_and_keeps_to_the_cap(make):
    async def go():
        ctl = lagging()
        async with make(ctl) as c:
            await c.async_run_zone(3, 99)  # the controller's maximum is 40
            (form,) = ctl.run_forms
            assert (form["pgmNum"], form["runNow"], form["doProgram"]) == ("4", "1", "1")
            assert minutes(form) == {z: ("0", "40" if z == 3 else "0") for z in ZONES}
    run(go())


def test_run_program_asks_for_that_program(make, button):
    async def go():
        ctl = lagging()
        async with make(ctl) as c:
            await button.IrrigationCaddyProgramRunButton(c, Entry(), 2).async_press()
            (form,) = ctl.run_forms
            assert (form["pgmNum"], form["runNow"], form["doProgram"]) == ("2", "true", "1")
            assert form["time"].isdigit()
    run(go())


def test_repeat_replays_what_the_controller_stored(make, button, HomeAssistantError):
    async def go():
        ctl = lagging()
        async with make(ctl) as c:
            repeat = button.IrrigationCaddyRunNowRepeatButton(c, Entry())
            c.data.run_now_durations = [{"hr": 0, "min": 5}, {"hr": 1, "min": 2}]
            await repeat.async_press()
            form = ctl.run_forms[-1]
            assert minutes(form) == {
                z: {1: ("0", "5"), 2: ("1", "2")}.get(z, ("0", "0")) for z in ZONES
            }
            c.data.run_now_durations = []
            with pytest.raises(HomeAssistantError, match="No Run Now configuration"):
                await repeat.async_press()
            assert len(ctl.run_forms) == 1
    run(go())


def test_a_zone_switch_stays_on_until_the_controller_catches_up(make, switch):
    async def go():
        ctl = lagging()
        async with make(ctl) as c:
            zone = switch.IrrigationCaddyZoneSwitch(c, Entry(), 3)
            await zone.async_turn_on()
            zone._handle_coordinator_update()  # status.json still says idle
            assert zone.is_on is True
            ctl.water(3)
            await c.async_refresh()
            zone._handle_coordinator_update()
            ctl.idle()  # the run ends
            await c.async_refresh()
            zone._handle_coordinator_update()
            assert zone.is_on is False
    run(go())


def test_a_zone_switch_gives_up_on_a_run_the_controller_never_shows(make, switch, monkeypatch):
    async def go():
        monkeypatch.setattr(switch, "OPTIMISTIC_TIMEOUT_SECONDS", 0)
        ctl = lagging()
        async with make(ctl) as c:
            zone = switch.IrrigationCaddyZoneSwitch(c, Entry(), 3)
            await zone.async_turn_on()
            zone._handle_coordinator_update()
            assert zone.is_on is False
    run(go())


def test_stop_and_system_off_reach_the_controller_before_status_shows_the_run(make, switch, button):
    async def go():
        ctl = lagging()
        async with make(ctl) as c:
            await c.async_run_zone(3, 5)
            await button.IrrigationCaddyStopButton(c, Entry()).async_press()
            await c.async_run_zone(4, 5)
            system = switch.IrrigationCaddySystemSwitch(c, Entry())
            await system.async_turn_off()
            await c.async_refresh()
            assert system.is_on is False
            await system.async_turn_on()
            await c.async_refresh()
            assert system.is_on is True
            assert ctl.commands == ["zone 3", "empty run", "zone 4", "stop=off", "empty run", "on"]
    run(go())


def test_an_ignored_stop_is_not_confirmed_by_a_status_that_has_not_caught_up(
    make, coordinator_module, monkeypatch, UpdateFailed
):
    async def go():
        ctl = lagging()
        async with make(ctl) as c:
            monkeypatch.setattr(coordinator_module, "COMMAND_SETTLE_SECONDS", 0.3)
            await c.async_run_zone(3, 5)
            ctl.ignore_commands = True
            asyncio.get_running_loop().call_later(0.1, ctl.water, 3)  # the run shows up late
            with pytest.raises(UpdateFailed):
                await c.async_stop_zone()
    run(go())
