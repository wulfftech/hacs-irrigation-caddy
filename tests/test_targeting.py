"""Which controller a service call, a notification or a config entry change is about."""
import asyncio
import importlib
import importlib.util
import sys
import types
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent


@pytest.fixture(scope="module")
def init():
    name = "irrigation_caddy.setup_under_test"  # __init__.py, inside the blank test package
    # Not as a package: its relative imports must give the same modules the other tests use.
    spec = importlib.util.spec_from_file_location(
        name, ROOT / "custom_components" / "irrigation_caddy" / "__init__.py",
        submodule_search_locations=None)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


class Entry:
    def __init__(self, entry_id, disabled_by=None, **options):
        self.entry_id = entry_id
        self.disabled_by = disabled_by
        self.options = options
        self.data = {"host": "127.0.0.1", "port": 80}
        self.title = "Irrigation Caddy"

    def add_update_listener(self, listener):
        return lambda: None

    def async_on_unload(self, unsub):
        pass


class Hass:
    def __init__(self, *entries):
        self.data: dict = {}
        self.notifications: dict = {}
        self.stored: dict = {}
        self.handlers: dict = {}
        self.registered: list = []  # devices added to the registry
        self.forwarded: list = []   # (entry id, devices registered by then)
        entries_by_id = {e.entry_id: e for e in entries}

        async def forward(entry, platforms):
            self.forwarded.append((entry.entry_id, len(self.registered)))
            return True

        def get_or_create(**device):
            self.registered.append(device)
            return types.SimpleNamespace(id=f"device-{device['config_entry_id']}")

        self.devices = types.SimpleNamespace(async_get_or_create=get_or_create)

        def register(domain, name, handler, schema):
            self.handlers[name] = (handler, schema)

        async def static_paths(paths):
            pass

        self.services = types.SimpleNamespace(async_register=register)
        self.http = types.SimpleNamespace(async_register_static_paths=static_paths)
        self.config_entries = types.SimpleNamespace(
            async_entries=lambda domain: list(entries_by_id.values()),
            async_get_entry=entries_by_id.get,
            async_update_entry=lambda entry, **kw: entry.__dict__.update(kw),
            async_forward_entry_setups=forward,
            async_unload_platforms=forward,
        )

    async def call(self, service, **data):
        handler, schema = self.handlers[service]
        await handler(types.SimpleNamespace(
            data=schema(data), context=types.SimpleNamespace(user_id=None)))


class Recorder:
    """A loaded controller that records what a service asked of it."""

    def __init__(self):
        self.calls = []
        self.enabled_zones = [1, 2, 3]
        self.data = types.SimpleNamespace(max_zones=9)

    async def async_apply_schedule(self, program, change):
        self.calls.append("set_program")
        return types.SimpleNamespace(state="confirmed")

    async def async_set_rain_delay(self, until, reason):
        self.calls.append("rain_delay")

    async def async_cancel_rain_delay(self):
        self.calls.append("cancel")


CALLS = [
    ("set_program", {"program": 1, "enabled": True}),
    ("rain_delay", {"hours": 2}),
    ("cancel_rain_delay", {}),
]


def run(coro):
    return asyncio.run(coro)


@pytest.fixture(autouse=True)
def utc(monkeypatch):
    from datetime import datetime, timezone

    monkeypatch.setattr(sys.modules["homeassistant.util.dt"], "utcnow",
                        lambda: datetime.now(timezone.utc))


async def setup(init, *entries, loaded=None):
    hass = Hass(*entries)
    loaded = [e.entry_id for e in entries] if loaded is None else loaded
    coordinators = {entry_id: Recorder() for entry_id in loaded}
    hass.data["irrigation_caddy"] = coordinators
    await init.async_setup(hass, {})
    return hass, coordinators


@pytest.mark.parametrize("service,data", CALLS)
def test_a_call_reaches_the_named_controller(init, service, data):
    async def go():
        hass, c = await setup(init, Entry("a"), Entry("b"))
        await hass.call(service, config_entry_id="b", **data)
        assert c["a"].calls == [] and len(c["b"].calls) == 1
    run(go())


@pytest.mark.parametrize("service,data", CALLS)
@pytest.mark.parametrize("loaded", [None, ["a"]])
def test_an_unnamed_call_is_refused_with_two_controllers(init, service, data, loaded):
    error = sys.modules["homeassistant.exceptions"].HomeAssistantError

    async def go():
        hass, c = await setup(init, Entry("a"), Entry("b"), loaded=loaded)
        with pytest.raises(error, match="config_entry_id"):
            await hass.call(service, **data)
        assert all(not r.calls for r in c.values())
        if service == "rain_delay":  # watering goes ahead, so say so
            assert "irrigation_caddy_delay_failed" in hass.notifications
    run(go())


@pytest.mark.parametrize("service,data", CALLS)
def test_one_controller_needs_no_name(init, service, data):
    async def go():
        hass, c = await setup(init, Entry("a"), Entry("b", disabled_by="user"), loaded=["a"])
        await hass.call(service, **data)
        await hass.call(service, config_entry_id="", **data)  # the blueprint's "not chosen"
        assert len(c["a"].calls) == 2
    run(go())


async def no_poll(self):
    self.data = sys.modules["irrigation_caddy.coordinator"].IrrigationCaddyData()


def test_notifications_are_per_controller(init, monkeypatch):
    monkeypatch.setattr(init.IrrigationCaddyCoordinator, "async_config_entry_first_refresh", no_poll)

    async def go():
        a, b = Entry("a"), Entry("b")
        hass = Hass(a, b)
        for entry in (a, b):
            await init.async_setup_entry(hass, entry)
        alerts = {k: c.restore_alert for k, c in hass.data["irrigation_caddy"].items()}
        alerts["a"](True)
        alerts["b"](True)
        assert len(hass.notifications) == 2
        alerts["b"](False)
        assert list(hass.notifications) == ["irrigation_caddy_restore_failed_a"]
    run(go())


def test_the_controller_device_is_registered_before_its_sub_devices(init, monkeypatch):
    monkeypatch.setattr(init.IrrigationCaddyCoordinator, "async_config_entry_first_refresh", no_poll)

    async def go():
        entry = Entry("a")
        hass = Hass(entry)
        await init.async_setup_entry(hass, entry)
        (device,) = hass.registered
        assert device["identifiers"] == {("irrigation_caddy", "a")}
        assert device["name"] == "Irrigation Caddy"
        assert hass.forwarded == [("a", 1)]  # the platforms come after it
        assert hass.data["irrigation_caddy"]["a"].system_device_id == "device-a"
    run(go())


@pytest.mark.parametrize("by_id", [True, False])
def test_sub_devices_name_their_parent(init, monkeypatch, by_id):
    info = importlib.import_module("irrigation_caddy.device_info")
    monkeypatch.setattr(info, "_HAS_VIA_DEVICE_ID", by_id)
    for build in (info.run_now_device_info, info.programs_device_info):
        device = build(Entry("a"), "device-a")
        if by_id:
            assert device["via_device_id"] == "device-a" and "via_device" not in device
        else:
            assert device["via_device"] == ("irrigation_caddy", "a") and "via_device_id" not in device


def test_the_service_descriptions_offer_the_controller():
    import json

    pkg = ROOT / "custom_components" / "irrigation_caddy"
    yaml = (pkg / "services.yaml").read_text(encoding="utf-8")
    assert yaml.count("integration: irrigation_caddy") == 3
    for name in ("strings.json", "translations/en.json"):
        services = json.loads((pkg / name).read_text(encoding="utf-8"))["services"]
        assert all("config_entry_id" in s["fields"] for s in services.values())


@pytest.mark.parametrize("annotations,expected", [
    ({"via_device": tuple, "via_device_id": str}, True),  # 2026.8 on
    ({"via_device": tuple}, False),
])
def test_via_device_id_is_used_where_home_assistant_knows_it(monkeypatch, annotations, expected):
    info = importlib.import_module("irrigation_caddy.device_info")
    DeviceInfo = type("DeviceInfo", (dict,), {"__annotations__": annotations})
    monkeypatch.setattr(sys.modules["homeassistant.helpers.entity"], "DeviceInfo", DeviceInfo)
    try:
        assert importlib.reload(info)._HAS_VIA_DEVICE_ID is expected
    finally:
        monkeypatch.undo()
        importlib.reload(info)
