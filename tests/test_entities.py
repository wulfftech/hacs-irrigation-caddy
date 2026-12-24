"""Every entity platform loads and reads from a real poll of the fake controller."""
import asyncio
import importlib
import types
from datetime import datetime, timedelta, timezone

from test_control_safety import Controls, make  # noqa: F401  (make is a fixture)

PLATFORMS = ("switch", "button", "sensor", "binary_sensor", "number", "calendar")


class Entry:
    entry_id = "e1"
    options: dict = {}


async def load(coordinator):
    hass = types.SimpleNamespace(data={"irrigation_caddy": {"e1": coordinator}})
    entities = {}
    for platform in PLATFORMS:
        added = []
        module = importlib.import_module(f"irrigation_caddy.{platform}")
        await module.async_setup_entry(hass, Entry(), added.extend)
        for entity in added:
            assert entity._attr_unique_id not in entities
            entities[entity._attr_unique_id] = entity
    return entities


def test_all_platforms_load_and_read_the_controller(make):
    async def go():
        ctl = Controls()
        ctl.water(3)
        ctl.status.update(zoneSecLeft=90, progSecLeft=90)
        async with make(ctl) as c:
            c.enabled_zones = [1, 3]
            e = await load(c)
            assert {k for k in e if "_zone_" in k and k.endswith("_switch")} == {
                "e1_zone_1_switch", "e1_zone_3_switch"}
            assert e["e1_zone_3_switch"].is_on and not e["e1_zone_1_switch"].is_on
            assert e["e1_zone_3_switch"].extra_state_attributes["remaining_seconds"] == 90
            assert e["e1_zone_3_switch"].name == "Side"
            assert e["e1_active_zone"].native_value == "Side"
            assert e["e1_watering"].is_on and e["e1_enabled"].is_on and e["e1_system"].is_on
            assert e["e1_run_now_state"].native_value == "running"
            assert e["e1_program_1_state"].native_value == "disabled"
            assert e["e1_program_2_enable"].is_on is True
            # program 2 starts at 07:00 and 15:00; which one is next depends on the time of day
            assert e["e1_next_watering"].native_value.hour in (7, 15)
            assert e["e1_next_watering"].extra_state_attributes["program"] == 2
            assert e["e1_rain_delay_until"].native_value is None
            assert e["e1_zone_3_duration"].native_value == 10
            assert e["e1_zone_duration"].native_max_value == 30
            calendar = e["e1_schedule_calendar"]
            now = datetime.now(timezone.utc)
            events = await calendar.async_get_events(None, now, now + timedelta(days=2))
            assert events and events[0].summary == "Irrigation: Program 2"
            assert calendar.event is not None
            for entity in e.values():  # every state property evaluates
                for attr in ("name", "is_on", "native_value", "extra_state_attributes",
                             "device_info", "available"):
                    getattr(entity, attr, None)
    asyncio.run(go())
