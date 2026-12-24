"""A rain delay must not leave the controller off when the entry goes away."""
import asyncio

import pytest

from test_control_safety import Controls, serve
from test_targeting import Entry, Hass, init  # noqa: F401  (init is a fixture)

STORE = "irrigation_caddy.rain_delay.a"


@pytest.fixture(autouse=True)
def no_waiting(coordinator_module, monkeypatch):
    for name in ("WRITE_SETTLE_SECONDS", "SYSTEM_RETRY_SECONDS", "COMMAND_SETTLE_SECONDS"):
        monkeypatch.setattr(coordinator_module, name, 0)


async def delayed(init, ctl, port, entry):
    """A loaded entry whose rain delay has switched the controller off."""
    hass = Hass(entry)
    c = init.IrrigationCaddyCoordinator(None, "127.0.0.1", port)
    c.delay_store = init._delay_store(hass, entry)
    await c.async_set_rain_delay(c._now().replace(microsecond=0) + init.timedelta(hours=5))
    assert ctl.status["allowRun"] is False and hass.stored[STORE]
    hass.data["irrigation_caddy"] = {entry.entry_id: c}
    return hass, c


@pytest.mark.parametrize("disabled", ["user", None])
def test_disabling_during_a_delay_switches_the_controller_back_on(init, disabled):
    async def go():
        ctl, entry = Controls(), Entry("a")
        async with serve(ctl) as port:
            hass, _ = await delayed(init, ctl, port, entry)
            entry.disabled_by = disabled  # None is a plain reload: the delay carries on
            assert await init.async_unload_entry(hass, entry)
            assert ctl.status["allowRun"] is bool(disabled)
            assert bool(hass.stored[STORE]) is not bool(disabled)
            assert not hass.notifications
    asyncio.run(go())


def test_disabling_says_so_when_the_controller_cannot_be_switched_on(init):
    async def go():
        ctl, entry = Controls(), Entry("a")
        async with serve(ctl) as port:
            hass, _ = await delayed(init, ctl, port, entry)
            entry.disabled_by = "user"
            ctl.ignore_commands = True
            assert await init.async_unload_entry(hass, entry)
            assert "disabled" in hass.notifications["irrigation_caddy_disabled_while_delayed_a"]
            assert hass.stored[STORE]  # kept, so enabling again retries at the end of the delay
    asyncio.run(go())


@pytest.mark.parametrize("ignored", [False, True])
def test_removing_during_a_delay(init, ignored):
    async def go():
        ctl, entry = Controls(), Entry("a")
        async with serve(ctl) as port:
            hass, c = await delayed(init, ctl, port, entry)
            await c.async_close()
            entry.data = {"host": "127.0.0.1", "port": port}
            ctl.ignore_commands = ignored
            await init.async_remove_entry(hass, entry)
            assert ctl.status["allowRun"] is not ignored
            assert STORE not in hass.stored
            assert bool(hass.notifications) is ignored
    asyncio.run(go())
