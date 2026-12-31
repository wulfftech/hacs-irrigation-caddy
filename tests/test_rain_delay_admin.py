"""With "Only administrators can edit" on, a rain delay is theirs too."""
import asyncio
import contextlib
import importlib
import types

import pytest

from test_targeting import Entry, Hass, Recorder, init, utc  # noqa: F401 — fixtures

USERS = {"admin": True, "user": False}
# Who asks, whether the option is on, and whether it goes through.
CASES = [
    ("admin", True, True), ("user", True, False), (None, True, True),
    ("admin", False, True), ("user", False, True), (None, False, True),
]


def error():
    return importlib.import_module("homeassistant.exceptions").HomeAssistantError


def make_hass(admin_only):
    hass = Hass(Entry("a", admin_only_edit=admin_only))

    async def get_user(user_id):
        return types.SimpleNamespace(is_admin=USERS[user_id])

    hass.auth = types.SimpleNamespace(async_get_user=get_user)
    return hass


def outcome(allowed, match):
    return contextlib.nullcontext() if allowed else pytest.raises(error(), match=match)


@pytest.mark.parametrize("user,admin_only,allowed", CASES)
@pytest.mark.parametrize("service,data,called", [
    ("rain_delay", {"hours": 2}, "rain_delay"),
    ("cancel_rain_delay", {}, "cancel"),
])
def test_the_services(init, service, data, called, user, admin_only, allowed):  # noqa: F811
    async def go():
        hass = make_hass(admin_only)
        controller = Recorder()
        hass.data["irrigation_caddy"] = {"a": controller}
        await init.async_setup(hass, {})
        handler, schema = hass.handlers[service]
        call = types.SimpleNamespace(data=schema(data), context=types.SimpleNamespace(user_id=user))
        with outcome(allowed, "Only administrators"):
            await handler(call)
        assert controller.calls == ([called] if allowed else [])
        assert hass.notifications == {}  # a refusal is not a delay that failed
    asyncio.run(go())


class Controller:
    data = None
    system_device_id = "controller-device"

    def __init__(self, delayed=True):
        self.calls = []
        self.rain_delay_active = delayed

    async def async_set_rain_delay(self, until, reason):
        self.calls.append("set")

    async def async_cancel_rain_delay(self):
        self.calls.append("cancel")

    async def async_enable_system(self):
        self.calls.append("on")


def entity(cls, controller, user, admin_only):
    made = cls(controller, types.SimpleNamespace(entry_id="a", data={}, options={}))
    made.hass = make_hass(admin_only)
    made._context = None if user is None else types.SimpleNamespace(user_id=user)
    return made


@pytest.mark.parametrize("user,admin_only,allowed", CASES)
@pytest.mark.parametrize("button,called", [
    ("IrrigationCaddyRainDelayButton", "set"),
    ("IrrigationCaddyCancelRainDelayButton", "cancel"),
])
def test_the_buttons(button, called, user, admin_only, allowed):
    module = importlib.import_module("irrigation_caddy.button")

    async def go():
        controller = Controller()
        press = entity(getattr(module, button), controller, user, admin_only)
        with outcome(allowed, "rain delay"):
            await press.async_press()
        assert controller.calls == ([called] if allowed else [])
    asyncio.run(go())


@pytest.mark.parametrize("user,admin_only,allowed", CASES)
def test_system_on_during_a_delay_ends_it_so_it_is_checked(user, admin_only, allowed):
    module = importlib.import_module("irrigation_caddy.switch")

    async def go():
        controller = Controller(delayed=True)
        switch = entity(module.IrrigationCaddySystemSwitch, controller, user, admin_only)
        with outcome(allowed, "rain delay"):
            await switch.async_turn_on()
        assert controller.calls == (["on"] if allowed else [])
    asyncio.run(go())


def test_system_on_without_a_delay_is_for_anyone():
    module = importlib.import_module("irrigation_caddy.switch")

    async def go():
        controller = Controller(delayed=False)
        await entity(module.IrrigationCaddySystemSwitch, controller, "user", True).async_turn_on()
        assert controller.calls == ["on"]
    asyncio.run(go())


def test_a_delay_is_active_until_it_ends(coordinator_module):
    from datetime import datetime, timedelta, timezone

    c = coordinator_module.IrrigationCaddyCoordinator(None, "192.0.2.1", 80)
    assert not c.rain_delay_active
    now = datetime.now(timezone.utc)
    for hours, active in ((1, True), (-1, False)):
        c.rain_delay = types.SimpleNamespace(until=now + timedelta(hours=hours))
        assert c.rain_delay_active is active
