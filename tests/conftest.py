"""Shared test setup.

homeassistant is stubbed so the suite runs with only the packages in requirements_test.txt,
and the package is registered without executing its __init__ (which imports HA).
Fixtures reflect behaviour observed on firmware ICEthS1-2.0.197.
"""
import importlib
import sys
import types

import pytest


def _stub_homeassistant():
    def mod(name, **attrs):
        m = types.ModuleType(name)
        m.__dict__.update(attrs)
        sys.modules[name] = m
        return m

    class DataUpdateCoordinator:
        def __class_getitem__(cls, item):
            return cls

        def __init__(self, hass, logger, name=None, update_interval=None):
            self.hass = hass
            self.data = None

        async def async_refresh(self):
            self.data = await self._async_update_data()

        async def async_config_entry_first_refresh(self):
            await self.async_refresh()

        def async_update_listeners(self):
            pass

    class UpdateFailed(Exception):
        pass

    class Entity:
        """Just enough of a CoordinatorEntity for the switches and buttons."""

        _attr_name = None
        _context = None
        hass = None
        writes = 0

        def __class_getitem__(cls, item):
            return cls

        def __init__(self, coordinator):
            self.coordinator = coordinator

        @property
        def available(self):
            return getattr(self.coordinator, "last_update_success", True)

        def async_write_ha_state(self):
            self.writes += 1

        def _handle_coordinator_update(self):
            self.async_write_ha_state()

    class HomeAssistantError(Exception):
        pass

    mod("homeassistant")
    mod("homeassistant.core", HomeAssistant=object, Context=object)
    mod("homeassistant.config_entries", ConfigEntry=object)
    mod("homeassistant.exceptions", HomeAssistantError=HomeAssistantError)
    mod("homeassistant.components")
    mod(
        "homeassistant.components.switch",
        SwitchEntity=type("SwitchEntity", (), {}),
        SwitchDeviceClass=types.SimpleNamespace(SWITCH="switch"),
    )
    mod("homeassistant.components.button", ButtonEntity=type("ButtonEntity", (), {}))
    mod("homeassistant.helpers.entity", DeviceInfo=dict)
    mod("homeassistant.helpers.entity_platform", AddEntitiesCallback=object)
    mod("homeassistant.util")
    mod("homeassistant.util.dt", utcnow=lambda: None)
    sys.modules["homeassistant.util"].dt = sys.modules["homeassistant.util.dt"]
    mod("homeassistant.helpers")
    mod(
        "homeassistant.helpers.event",
        async_call_later=lambda *a, **k: None,
        async_track_point_in_utc_time=lambda *a, **k: (lambda: None),
    )
    mod(
        "homeassistant.helpers.update_coordinator",
        CoordinatorEntity=Entity,
        DataUpdateCoordinator=DataUpdateCoordinator,
        UpdateFailed=UpdateFailed,
    )


def _stub_homeassistant_setup():
    """What __init__.py and ws_api.py import, on top of the entity stubs."""
    import voluptuous as vol

    def mod(name, **attrs):
        m = sys.modules.get(name)
        if m is None:
            m = sys.modules[name] = types.ModuleType(name)
        m.__dict__.update(attrs)
        parent, _, child = name.rpartition(".")
        if parent in sys.modules:
            setattr(sys.modules[parent], child, m)
        return m

    def identity(value):
        return value

    mod("homeassistant.components")
    def plain(name, *members):
        return type(name, (), {m: m.lower() for m in members})

    mod(
        "homeassistant.components.sensor",
        SensorEntity=plain("SensorEntity"),
        SensorDeviceClass=plain("SensorDeviceClass", "DURATION", "TIMESTAMP"),
        SensorStateClass=plain("SensorStateClass", "MEASUREMENT"),
    )
    mod(
        "homeassistant.components.binary_sensor",
        BinarySensorEntity=plain("BinarySensorEntity"),
        BinarySensorDeviceClass=plain("BinarySensorDeviceClass", "RUNNING", "MOISTURE"),
    )
    mod("homeassistant.components.number", NumberEntity=plain("NumberEntity"),
        NumberMode=plain("NumberMode", "SLIDER"))
    mod("homeassistant.components.calendar", CalendarEntity=plain("CalendarEntity"),
        CalendarEvent=types.SimpleNamespace)
    class ConfigFlow:
        def __init_subclass__(cls, domain=None, **kwargs):
            super().__init_subclass__(**kwargs)

        def async_show_form(self, **kwargs):
            return {"type": "form", **kwargs}

        def async_abort(self, reason):
            return {"type": "abort", "reason": reason}

        def async_create_entry(self, **kwargs):
            return {"type": "create_entry", **kwargs}

        async def async_set_unique_id(self, unique_id, raise_on_progress=True):
            self.unique_id = unique_id

        def _abort_if_unique_id_configured(self):
            pass

        def _async_current_entries(self):
            return self.hass.config_entries.async_entries("irrigation_caddy")

    mod("homeassistant.config_entries", ConfigFlow=ConfigFlow, OptionsFlow=type("OptionsFlow", (), {}))
    mod("homeassistant.data_entry_flow", FlowResult=dict)
    class Selector:
        def __init__(self, config):
            self.config = config

        def __call__(self, value):
            return value

    mod(
        "homeassistant.helpers.selector",
        SelectSelector=Selector,
        SelectSelectorConfig=types.SimpleNamespace,
        SelectOptionDict=dict,
        SelectSelectorMode=plain("SelectSelectorMode", "LIST", "DROPDOWN"),
    )

    async def broadcast_addresses(hass):
        return {"255.255.255.255"}

    mod("homeassistant.components.network", async_get_ipv4_broadcast_addresses=broadcast_addresses)
    mod("homeassistant.components.frontend", add_extra_js_url=lambda hass, url: None)
    mod(
        "homeassistant.components.persistent_notification",
        async_create=lambda hass, message, title=None, notification_id=None:
            hass.notifications.__setitem__(notification_id, message),
        async_dismiss=lambda hass, notification_id: hass.notifications.pop(notification_id, None),
    )
    mod("homeassistant.components.http", StaticPathConfig=lambda *a: a)
    mod(
        "homeassistant.components.websocket_api",
        websocket_command=lambda schema: identity,
        async_response=identity,
        async_register_command=lambda hass, command: None,
        ActiveConnection=object,
    )
    mod(
        "homeassistant.const",
        CONF_HOST="host",
        CONF_PORT="port",
        UnitOfTime=types.SimpleNamespace(SECONDS="s", MINUTES="min"),
        Platform=types.SimpleNamespace(
            SWITCH="switch", BUTTON="button", SENSOR="sensor", BINARY_SENSOR="binary_sensor",
            NUMBER="number", CALENDAR="calendar",
        ),
    )
    mod("homeassistant.core", ServiceCall=object, callback=identity)
    mod("homeassistant.exceptions", ConfigEntryNotReady=type("ConfigEntryNotReady", (Exception,), {}))
    mod("homeassistant.helpers")
    mod(
        "homeassistant.helpers.config_validation",
        string=vol.Coerce(str),
        boolean=vol.Boolean(),
        datetime=identity,
        time=identity,
        port=vol.All(vol.Coerce(int), vol.Range(min=1, max=65535)),
        ensure_list=lambda v: v if isinstance(v, list) else [v],
        config_entry_only_config_schema=lambda domain: None,
        has_at_least_one_key=lambda *keys: (
            lambda v: v if any(k in v for k in keys) else (_ for _ in ()).throw(vol.Invalid("missing"))
        ),
    )
    mod(
        "homeassistant.helpers.device_registry",
        async_get=lambda hass: hass.devices,
    )
    mod(
        "homeassistant.helpers.entity_registry",
        async_get=lambda hass: None,
        async_entries_for_config_entry=lambda registry, entry_id: [],
    )

    class Store:
        def __init__(self, hass, version, key):
            self.hass, self.key = hass, key

        async def async_load(self):
            return self.hass.stored.get(self.key)

        async def async_save(self, value):
            self.hass.stored[self.key] = value

        async def async_remove(self):
            self.hass.stored.pop(self.key, None)

    mod("homeassistant.helpers.storage", Store=Store)


_stub_homeassistant()
_stub_homeassistant_setup()
sys.path.insert(0, "custom_components")
pkg = types.ModuleType("irrigation_caddy")
pkg.__path__ = ["custom_components/irrigation_caddy"]
sys.modules["irrigation_caddy"] = pkg


@pytest.fixture(scope="session")
def sched():
    return importlib.import_module("irrigation_caddy.schedule")


@pytest.fixture(scope="session")
def coordinator_module():
    return importlib.import_module("irrigation_caddy.coordinator")


@pytest.fixture(scope="session")
def UpdateFailed():
    return sys.modules["homeassistant.helpers.update_coordinator"].UpdateFailed
