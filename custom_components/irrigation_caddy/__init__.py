"""Irrigation Caddy integration."""
from __future__ import annotations

import logging
from datetime import timedelta
from pathlib import Path

from homeassistant.components import frontend, persistent_notification
from homeassistant.components.http import StaticPathConfig
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_HOST, CONF_PORT, Platform
from homeassistant.core import HomeAssistant, ServiceCall
from homeassistant.exceptions import ConfigEntryNotReady, HomeAssistantError
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util
import voluptuous as vol

from . import raindelay, schedule as sched
from . import ws_api
from .access import RAIN_DELAY_DENIED, NotAllowed, async_require_admin, resolve
from .const import (
    CARD_URL,
    CONF_ENABLED_ZONES,
    DEFAULT_PORT,
    DOMAIN,
    MAX_PROGRAMS,
    MAX_ZONES,
    VERSION,
)
from .coordinator import IrrigationCaddyCoordinator
from .device_info import system_device_fields
from .options import derive_enabled_zones, enabled_zones

_LOGGER = logging.getLogger(__name__)

PLATFORMS: list[Platform] = [
    Platform.SWITCH,
    Platform.BUTTON,
    Platform.SENSOR,
    Platform.BINARY_SENSOR,
    Platform.NUMBER,
    Platform.CALENDAR,
]

SERVICE_SET_PROGRAM = "set_program"
SERVICE_RAIN_DELAY = "rain_delay"
SERVICE_CANCEL_RAIN_DELAY = "cancel_rain_delay"

RAIN_DELAY_SCHEMA = vol.All(
    vol.Schema(
        {
            vol.Exclusive("hours", "end"): vol.All(vol.Coerce(float), vol.Range(min=0.1, max=168)),
            vol.Exclusive("until", "end"): cv.datetime,
            vol.Optional("reason"): cv.string,
            vol.Optional("config_entry_id"): cv.string,
        }
    ),
    cv.has_at_least_one_key("hours", "until"),
)

# Setup happens exclusively via config entries; async_setup exists only to
# register domain services.
CONFIG_SCHEMA = cv.config_entry_only_config_schema(DOMAIN)

# Which controller a service call is for; needed only with more than one.
ATTR_ENTRY_ID = "config_entry_id"
ATTR_PROGRAM = "program"
ATTR_ENABLED = "enabled"
ATTR_DAYS = "days"
ATTR_START_TIMES = "start_times"
ATTR_ZONE_DURATIONS = "zone_durations"
ATTR_DAY_FILTER = "day_filter"
ATTR_EVERY_N = "every_n"

VALID_DAYS = ["mon", "tue", "wed", "thu", "fri", "sat", "sun"]

SET_PROGRAM_SCHEMA = vol.Schema(
    {
        vol.Optional(ATTR_ENTRY_ID): cv.string,
        vol.Required(ATTR_PROGRAM): vol.All(vol.Coerce(int), vol.Range(min=1, max=MAX_PROGRAMS)),
        vol.Optional(ATTR_ENABLED): cv.boolean,
        vol.Optional(ATTR_DAYS): vol.All(
            cv.ensure_list, [vol.In(VALID_DAYS)]
        ),
        vol.Optional(ATTR_START_TIMES): vol.All(
            cv.ensure_list, [cv.time]
        ),
        vol.Optional(ATTR_DAY_FILTER): vol.In(sched.FILTERS),
        vol.Optional(ATTR_EVERY_N): vol.All(
            vol.Coerce(int), vol.Range(min=1, max=sched.MAX_EVERY_N)
        ),
        vol.Optional(ATTR_ZONE_DURATIONS): vol.Schema(
            {vol.Coerce(int): vol.All(vol.Coerce(int), vol.Range(min=0, max=720))}
        ),
    }
)


def _delay_store(hass: HomeAssistant, entry: ConfigEntry) -> Store:
    return Store(hass, 1, f"{DOMAIN}.rain_delay.{entry.entry_id}")


def _target(call: ServiceCall) -> str | None:
    # An empty string is how a blueprint says "not chosen".
    return call.data.get(ATTR_ENTRY_ID) or None


def _notify(hass: HomeAssistant, key: str, message: str) -> None:
    persistent_notification.async_create(
        hass, message, title="Irrigation Caddy", notification_id=f"{DOMAIN}_{key}"
    )


async def _switch_back_on(
    hass: HomeAssistant, entry: ConfigEntry, coordinator: IrrigationCaddyCoordinator, action: str
) -> None:
    """A rain delay switched the controller off and HA is about to stop looking after it."""
    try:
        await coordinator.async_switch_system_on()
    except Exception:  # noqa: BLE001
        _notify(
            hass,
            f"{action}_while_delayed_{entry.entry_id}",
            f"The integration was {action} during a rain delay and the controller could not be "
            "switched back on. Switch it on at the controller, or nothing will water.",
        )


async def async_remove_entry(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Removing the integration mid-delay must not leave the controller switched off."""
    store = _delay_store(hass, entry)
    delay = raindelay.RainDelay.from_json(await store.async_load())
    if delay is not None and delay.switched_off:
        coordinator = IrrigationCaddyCoordinator(
            hass, entry.data[CONF_HOST], entry.data.get(CONF_PORT, DEFAULT_PORT)
        )
        try:
            await _switch_back_on(hass, entry, coordinator, "removed")
        finally:
            await coordinator.async_close()
    await store.async_remove()


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    host = entry.data[CONF_HOST]
    port = entry.data.get(CONF_PORT, DEFAULT_PORT)

    coordinator = IrrigationCaddyCoordinator(hass, host, port)
    # Loaded before the first poll, so a delay that ended while HA was down is
    # applied straight away.
    coordinator.delay_store = _delay_store(hass, entry)

    def restore_alert(failing: bool) -> None:
        if failing:
            _notify(
                hass,
                f"restore_failed_{entry.entry_id}",
                "A rain delay has ended but the controller could not be switched back on, so "
                "scheduled watering is not running. Check the controller; Home Assistant keeps trying.",
            )
        else:
            persistent_notification.async_dismiss(hass, f"{DOMAIN}_restore_failed_{entry.entry_id}")

    coordinator.restore_alert = restore_alert
    await coordinator.async_load_rain_delay()

    try:
        await coordinator.async_config_entry_first_refresh()
    except Exception as err:
        raise ConfigEntryNotReady(f"Unable to reach Irrigation Caddy at {host}:{port}") from err

    hass.data.setdefault(DOMAIN, {})[entry.entry_id] = coordinator

    max_zones = coordinator.data.max_zones if coordinator.data else MAX_ZONES

    # First run (including the first load after upgrading): pick the zones that
    # look wired up so the Run Now device isn't padded out with the controller's
    # unused outputs. Seeded into options rather than derived on every load, so
    # the selection stays put once the user has seen it. Not from a failed read:
    # every zone is shown until the programs and names have been read.
    if CONF_ENABLED_ZONES not in entry.options and coordinator.data.zones_known:
        hass.config_entries.async_update_entry(
            entry,
            options={
                **entry.options,
                CONF_ENABLED_ZONES: derive_enabled_zones(coordinator.data),
            },
        )

    coordinator.enabled_zones = enabled_zones(entry, max_zones)
    _purge_hidden_zone_entities(hass, entry, coordinator.enabled_zones)

    # Registered before the platforms: the Run Now and Programs devices name it
    # as their parent by its registry id.
    coordinator.system_device_id = dr.async_get(hass).async_get_or_create(
        config_entry_id=entry.entry_id,
        **system_device_fields(host, port, entry, coordinator.data.firmware_version),
    ).id

    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    entry.async_on_unload(entry.add_update_listener(_async_update_listener))

    return True


def _purge_hidden_zone_entities(
    hass: HomeAssistant, entry: ConfigEntry, zones: list[int]
) -> None:
    """Forget registry entries for zones that are no longer shown.

    Entities are only created for selected zones, so without this a zone that
    gets switched off would linger as an unavailable "restored" entity rather
    than disappearing. Turning the zone back on recreates it — the unique ids
    are stable.
    """
    stale = {
        unique_id
        for zone in range(1, MAX_ZONES + 1)
        if zone not in zones
        for unique_id in (
            f"{entry.entry_id}_zone_{zone}_switch",
            f"{entry.entry_id}_zone_{zone}_duration",
        )
    }
    registry = er.async_get(hass)
    for registered in er.async_entries_for_config_entry(registry, entry.entry_id):
        if registered.unique_id in stale:
            registry.async_remove(registered.entity_id)


def _parse_start_time(value) -> tuple[int, int]:
    """Convert a service-call time value (datetime.time or string) to 24h hour/min."""
    if isinstance(value, str):
        parts = value.strip().split(":")
        hour = int(parts[0])
        minute = int(parts[1]) if len(parts) > 1 else 0
        return hour, minute
    return value.hour, value.minute


async def async_setup(hass: HomeAssistant, config) -> bool:
    """Register the domain-level service, the schedule card's websocket API and the card itself."""

    ws_api.async_register(hass)
    # Serve the card from the integration and load it on every dashboard page, once
    # (async_setup runs once per HA start). The ?v= cache-buster follows the version,
    # so a companion app or browser cannot keep an old copy after an update.
    # A failure here must not take the controller entities and the service down with it.
    try:
        card_file = Path(__file__).parent / "www" / "irrigation-schedule-card.js"
        await hass.http.async_register_static_paths(
            [StaticPathConfig(CARD_URL, str(card_file), False)]
        )
        frontend.add_extra_js_url(hass, f"{CARD_URL}?v={VERSION}")
    except Exception:  # noqa: BLE001
        _LOGGER.exception("Could not register the Irrigation Caddy schedule card")

    async def handle_set_program(call: ServiceCall) -> None:
        entry_id, coordinator = resolve(hass, _target(call))
        await async_require_admin(
            hass, entry_id, call.context, "Only administrators can edit irrigation schedules"
        )
        if coordinator.data is None:
            raise HomeAssistantError(
                "Irrigation Caddy has no data yet — the controller is unreachable"
            )
        program = call.data[ATTR_PROGRAM]
        max_zones = coordinator.data.max_zones

        kwargs: dict = {}
        if ATTR_ENABLED in call.data:
            kwargs["enabled"] = call.data[ATTR_ENABLED]
        if ATTR_DAYS in call.data:
            kwargs["days"] = list(call.data[ATTR_DAYS])
        if ATTR_START_TIMES in call.data:
            # The listed times are armed in order (the first is slot 0, which is
            # always on); unlisted slots keep their time but are disarmed.
            kwargs["start_times"] = [_parse_start_time(v) for v in call.data[ATTR_START_TIMES]]
            if not kwargs["start_times"]:
                raise HomeAssistantError(
                    "start_times needs at least one time: the first start slot cannot be turned off"
                )
        if ATTR_DAY_FILTER in call.data:
            kwargs["day_filter"] = call.data[ATTR_DAY_FILTER]
        if ATTR_EVERY_N in call.data:
            kwargs["every_n"] = call.data[ATTR_EVERY_N]
            kwargs.setdefault("day_filter", sched.FILTER_EVERY_N)
        if kwargs.get("day_filter") == sched.FILTER_EVERY_N and "every_n" not in kwargs:
            raise HomeAssistantError("day_filter every_n needs every_n (1-30 days)")
        if ATTR_ZONE_DURATIONS in call.data:
            durations: dict[int, int] = {}
            for zone_str, minutes in call.data[ATTR_ZONE_DURATIONS].items():
                zone = int(zone_str)
                if not 1 <= zone <= max_zones:
                    raise HomeAssistantError(f"Zone {zone} is out of range (1-{max_zones})")
                durations[zone] = int(minutes)
            kwargs["zone_durations"] = durations
            # Zones hidden from HA keep their minutes; shown zones not listed go to 0.
            kwargs["shown_zones"] = coordinator.enabled_zones

        try:
            result = await coordinator.async_apply_schedule(
                program, lambda current: sched.apply_changes(current, **kwargs)
            )
        except sched.ScheduleError as err:
            raise HomeAssistantError(sched.describe_error(err)) from err
        except Exception as err:
            raise HomeAssistantError(f"Failed to save program {program}: {err}") from err
        if result.state == "saved_unconfirmed":
            _LOGGER.warning(
                "Program %s was sent but could not be read back from the controller yet", program
            )

    hass.services.async_register(
        DOMAIN, SERVICE_SET_PROGRAM, handle_set_program, schema=SET_PROGRAM_SCHEMA
    )

    async def handle_rain_delay(call: ServiceCall) -> None:
        target = entry_id = _target(call)
        if "hours" in call.data:
            until = dt_util.utcnow() + timedelta(hours=call.data["hours"])
        else:
            until = dt_util.as_utc(call.data["until"])  # a time without a zone is HA's local time
        try:
            entry_id, coordinator = resolve(hass, target)
            await async_require_admin(hass, entry_id, call.context, RAIN_DELAY_DENIED)
            await coordinator.async_set_rain_delay(until, call.data.get("reason", ""))
        except NotAllowed:
            raise  # a refusal, not a delay that should have happened: no notification
        except Exception as err:
            # An automation that fails here is easy to miss, and watering goes ahead.
            _notify(
                hass,
                f"delay_failed_{entry_id}" if entry_id else "delay_failed",
                f"A rain delay could not be set, so watering may run: {err}",
            )
            raise HomeAssistantError(f"Could not set the rain delay: {err}") from err
        persistent_notification.async_dismiss(hass, f"{DOMAIN}_delay_failed_{entry_id}")
        if target is None:  # there is only one controller, so this is settled too
            persistent_notification.async_dismiss(hass, f"{DOMAIN}_delay_failed")

    async def handle_cancel_rain_delay(call: ServiceCall) -> None:
        entry_id, coordinator = resolve(hass, _target(call))
        await async_require_admin(hass, entry_id, call.context, RAIN_DELAY_DENIED)
        try:
            await coordinator.async_cancel_rain_delay()
        except Exception as err:
            raise HomeAssistantError(f"Could not end the rain delay: {err}") from err

    hass.services.async_register(
        DOMAIN, SERVICE_RAIN_DELAY, handle_rain_delay, schema=RAIN_DELAY_SCHEMA
    )
    hass.services.async_register(
        DOMAIN, SERVICE_CANCEL_RAIN_DELAY, handle_cancel_rain_delay,
        schema=vol.Schema({vol.Optional(ATTR_ENTRY_ID): cv.string}),
    )

    return True


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    unload_ok = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    if unload_ok:
        coordinator: IrrigationCaddyCoordinator = hass.data[DOMAIN].pop(entry.entry_id)
        delay = coordinator.rain_delay
        if entry.disabled_by and delay is not None and delay.switched_off:
            # Nothing would end the delay, or say so, while the entry is disabled.
            await _switch_back_on(hass, entry, coordinator, "disabled")
        await coordinator.async_close()
        # The service is registered once in async_setup, which does not run again
        # on a reload, so it must stay registered: removing it here left
        # set_program missing after any reload until HA restarted. The handler
        # already raises a clear error when no controller is configured.
    return unload_ok


async def _async_update_listener(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """React to an options change, reloading only when it changes the entities.

    Durations are read straight from entry.options by the entities that use
    them, so a state push is enough — reloading would flash every entity
    unavailable each time a slider is nudged. Which zones exist is decided when
    the platforms are set up, so that one does need a reload.
    """
    coordinator: IrrigationCaddyCoordinator = hass.data[DOMAIN][entry.entry_id]
    max_zones = coordinator.data.max_zones if coordinator.data else MAX_ZONES

    if set(enabled_zones(entry, max_zones)) != set(coordinator.enabled_zones):
        await hass.config_entries.async_reload(entry.entry_id)
        return

    coordinator.async_update_listeners()
