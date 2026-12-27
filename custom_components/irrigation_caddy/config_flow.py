"""Config and options flows for the Irrigation Caddy integration."""
from __future__ import annotations

import asyncio
import socket
import time
from typing import Any

import aiohttp
import voluptuous as vol

from homeassistant.components import network
from homeassistant.config_entries import ConfigEntry, ConfigFlow, OptionsFlow
from homeassistant.const import CONF_HOST, CONF_PORT
from homeassistant.core import callback
from homeassistant.data_entry_flow import FlowResult
from homeassistant.helpers import selector
import homeassistant.helpers.config_validation as cv

from . import schedule as sched
from .discovery import Found, async_discover, normalise_mac
from .const import (
    CONF_ADMIN_ONLY_EDIT,
    CONF_ENABLED_ZONES,
    CONF_MAC,
    CONF_ZONE_DURATION,
    CONF_ZONE_DURATIONS,
    DEFAULT_PORT,
    DEFAULT_ZONE_DURATION,
    DOMAIN,
    ENDPOINT_STATUS,
    MAX_PROGRAMS,
    MAX_ZONES,
    RUN_NOW_MIN_DURATION,
)
from .formlogic import (
    DAY_KEYS,
    MODE_DAYS,
    MODE_KEEP,
    START_SLOTS,
    _changed_fields,
    _form_values,
    _schedule_from_form,
)
from .options import default_duration, enabled_zones, run_now_max, zone_duration

DAY_LABELS = {
    "mon": "Monday",
    "tue": "Tuesday",
    "wed": "Wednesday",
    "thu": "Thursday",
    "fri": "Friday",
    "sat": "Saturday",
    "sun": "Sunday",
}

MANUAL = "manual"  # the "enter address" choice beside the controllers found


async def _async_addresses(host: str) -> set[str]:
    """The IPv4 addresses a configured host means, so a name and its address match."""
    try:
        found = await asyncio.wait_for(
            asyncio.get_running_loop().getaddrinfo(host, None, family=socket.AF_INET), 2
        )
    except (OSError, UnicodeError, asyncio.TimeoutError):
        return {host}
    return {host, *(info[4][0] for info in found)}


async def _async_test_connection(host: str, port: int) -> bool:
    """Whether a controller answers: its status.json, with the fields the integration reads."""
    url = f"http://{host}:{port}{ENDPOINT_STATUS}?rand={int(time.time())}"
    try:
        timeout = aiohttp.ClientTimeout(total=8)
        async with aiohttp.ClientSession(timeout=timeout) as session:
            async with session.get(url) as resp:
                if resp.status != 200:
                    return False
                status = await resp.json(content_type=None)
    except Exception:
        return False
    # Any web server can answer 200; only a controller answers with these.
    return isinstance(status, dict) and {"zoneNumber", "running", "allowRun"} <= status.keys()


def _address_schema(host: str, port: int) -> vol.Schema:
    return vol.Schema({
        vol.Required(CONF_HOST, default=host): str,
        vol.Optional(CONF_PORT, default=port): cv.port,
    })


def _minutes_selector(
    minimum: int, maximum: int, mode: selector.NumberSelectorMode
) -> selector.NumberSelector:
    return selector.NumberSelector(
        selector.NumberSelectorConfig(
            min=minimum,
            max=maximum,
            step=1,
            mode=mode,
            unit_of_measurement="min",
        )
    )


class IrrigationCaddyConfigFlow(ConfigFlow, domain=DOMAIN):
    """Handle the initial setup config flow."""

    VERSION = 1

    def __init__(self) -> None:
        self._found: dict[str, Found] = {}
        self._dhcp: Found | None = None

    async def async_step_user(self, user_input: dict[str, Any] | None = None) -> FlowResult:
        """Offer the controllers that answer on the network, else ask for an address."""
        targets = await network.async_get_ipv4_broadcast_addresses(self.hass)
        replies = await async_discover(sorted(str(t) for t in targets))
        new = await self._async_unconfigured(replies)
        # Anything on Microchip's network stack answers: keep only controllers.
        answers = await asyncio.gather(
            *(_async_test_connection(found.host, DEFAULT_PORT) for found in new)
        )
        self._found = {found.host: found for found, ok in zip(new, answers) if ok}
        if self._found:
            return await self.async_step_pick()
        return await self.async_step_manual()

    async def async_step_pick(self, user_input: dict[str, Any] | None = None) -> FlowResult:
        errors: dict[str, str] = {}

        if user_input is not None:
            choice = user_input[CONF_HOST]
            if choice == MANUAL:
                return await self.async_step_manual()
            await self.async_set_unique_id(f"{choice}:{DEFAULT_PORT}", raise_on_progress=False)
            self._abort_if_unique_id_configured()
            if await _async_test_connection(choice, DEFAULT_PORT):
                return self._create(choice, DEFAULT_PORT, self._found[choice].mac)
            errors["base"] = "cannot_connect"

        options = [
            selector.SelectOptionDict(value=found.host, label=f"{found.name} ({found.host})")
            for found in self._found.values()
        ]
        options.append(selector.SelectOptionDict(value=MANUAL, label="Enter address"))
        schema = vol.Schema({
            vol.Required(CONF_HOST, default=options[0]["value"]): selector.SelectSelector(
                selector.SelectSelectorConfig(
                    options=options,
                    mode=selector.SelectSelectorMode.LIST,
                    translation_key="controller",
                )
            ),
        })
        return self.async_show_form(step_id="pick", data_schema=schema, errors=errors)

    async def async_step_manual(self, user_input: dict[str, Any] | None = None) -> FlowResult:
        errors: dict[str, str] = {}

        if user_input is not None:
            host = user_input[CONF_HOST].strip()
            port = user_input.get(CONF_PORT, DEFAULT_PORT)

            await self.async_set_unique_id(f"{host}:{port}", raise_on_progress=False)
            self._abort_if_unique_id_configured()

            if await _async_test_connection(host, port):
                return self._create(host, port)
            errors["base"] = "cannot_connect"

        return self.async_show_form(
            step_id="manual", data_schema=_address_schema("", DEFAULT_PORT), errors=errors
        )

    async def async_step_dhcp(self, discovery_info: Any) -> FlowResult:
        """Home Assistant saw a controller's address (the matchers are in the manifest)."""
        found = Found(
            discovery_info.ip, discovery_info.hostname, normalise_mac(discovery_info.macaddress)
        )
        await self.async_set_unique_id(f"{found.host}:{DEFAULT_PORT}")
        self._abort_if_unique_id_configured()
        if not await self._async_unconfigured([found]):
            return self.async_abort(reason="already_configured")
        if not await _async_test_connection(found.host, DEFAULT_PORT):
            return self.async_abort(reason="cannot_connect")
        self._dhcp = found
        self.context["title_placeholders"] = {"host": found.host}
        return await self.async_step_confirm()

    async def async_step_confirm(self, user_input: dict[str, Any] | None = None) -> FlowResult:
        if user_input is not None:
            return self._create(self._dhcp.host, DEFAULT_PORT, self._dhcp.mac)
        return self.async_show_form(
            step_id="confirm",
            data_schema=vol.Schema({}),
            description_placeholders={"host": self._dhcp.host},
        )

    async def _async_unconfigured(self, found: list[Found]) -> list[Found]:
        """Those not already set up, by MAC address or by what a configured host resolves to."""
        macs: set[str] = set()
        addresses: set[str] = set()
        for entry in self._async_current_entries():
            if mac := entry.data.get(CONF_MAC):
                macs.add(mac)
            if host := entry.data.get(CONF_HOST):
                addresses |= await _async_addresses(host)
        return [f for f in found if f.mac not in macs and f.host not in addresses]

    def _create(self, host: str, port: int, mac: str | None = None) -> FlowResult:
        data = {CONF_HOST: host, CONF_PORT: port}
        if mac:
            data[CONF_MAC] = mac
        return self.async_create_entry(
            title=f"Irrigation Caddy ({host})",
            data=data,
            # enabled_zones is deliberately left out: setup seeds it from the
            # controller's own programs and zone names, which are not known
            # until the first poll.
            options={CONF_ZONE_DURATION: DEFAULT_ZONE_DURATION},
        )

    async def async_step_reconfigure(self, user_input: dict[str, Any] | None = None) -> FlowResult:
        """Point an existing entry at a new address, keeping its entities and options."""
        entry = self.hass.config_entries.async_get_entry(self.context["entry_id"])
        errors: dict[str, str] = {}
        host = entry.data[CONF_HOST]
        port = entry.data.get(CONF_PORT, DEFAULT_PORT)

        if user_input is not None:
            host = user_input[CONF_HOST].strip()
            port = user_input.get(CONF_PORT, DEFAULT_PORT)
            unique_id = f"{host}:{port}"
            if any(
                other.entry_id != entry.entry_id and other.unique_id == unique_id
                for other in self._async_current_entries()
            ):
                return self.async_abort(reason="already_configured")
            if await _async_test_connection(host, port):
                title = entry.title
                if title == f"Irrigation Caddy ({entry.data[CONF_HOST]})":  # never renamed
                    title = f"Irrigation Caddy ({host})"
                self.hass.config_entries.async_update_entry(
                    entry,
                    unique_id=unique_id,
                    title=title,
                    # A new address may be another controller: forget the old MAC.
                    data={
                        **{k: v for k, v in entry.data.items() if k != CONF_MAC},
                        CONF_HOST: host,
                        CONF_PORT: port,
                    },
                )
                # Not async_update_reload_and_abort: newer HA deprecates it for an
                # entry with an update listener, which this integration has.
                self.hass.config_entries.async_schedule_reload(entry.entry_id)
                return self.async_abort(reason="reconfigure_successful")
            errors["base"] = "cannot_connect"

        return self.async_show_form(
            step_id="reconfigure", data_schema=_address_schema(host, port), errors=errors
        )

    @staticmethod
    @callback
    def async_get_options_flow(config_entry: ConfigEntry) -> IrrigationCaddyOptionsFlow:
        return IrrigationCaddyOptionsFlow(config_entry)


class IrrigationCaddyOptionsFlow(OptionsFlow):
    """Zone selection and Run Now durations, plus a schedule editor per program.

    Schedules are written straight to the controller rather than kept as
    options: the device's program form is all-or-nothing, so one form submit
    maps cleanly onto one POST. The options themselves carry only what the
    device cannot hold — which zones to show, and the manual run durations —
    which is why the program branches finish by re-saving the options unchanged.
    """

    def __init__(self, config_entry: ConfigEntry) -> None:
        self._config_entry = config_entry
        # The schedule each program editor was prefilled from: a save is refused
        # (and the form refreshed) if the controller's copy has changed since.
        self._snapshots: dict[int, sched.Schedule] = {}

    # --- Entry point ---

    async def async_step_init(self, user_input: dict[str, Any] | None = None) -> FlowResult:
        return self.async_show_menu(
            step_id="init",
            menu_options=[
                "zones",
                "run_now",
                *(f"program_{n}" for n in range(1, MAX_PROGRAMS + 1)),
                "permissions",
            ],
        )

    def _finish(self) -> FlowResult:
        """Close the flow without disturbing the stored options."""
        return self.async_create_entry(title="", data=dict(self._config_entry.options))

    def _coordinator(self):
        return self.hass.data.get(DOMAIN, {}).get(self._config_entry.entry_id)

    def _device_data(self):
        coordinator = self._coordinator()
        return coordinator.data if coordinator else None

    def _zone_label(self, zone: int) -> str:
        data = self._device_data()
        if data and zone <= len(data.zone_names):
            return f"{zone}: {data.zone_names[zone - 1]}"
        return f"Zone {zone}"

    # --- Zone selection ---

    async def async_step_zones(self, user_input: dict[str, Any] | None = None) -> FlowResult:
        """Choose which of the controller's outputs exist as entities.

        The firmware always reports nine zones whether or not anything is wired
        to them, so this is what keeps unused outputs out of Home Assistant.
        Changing the selection reloads the entry — see _async_update_listener.
        """
        data = self._device_data()
        max_zones = data.max_zones if data else MAX_ZONES
        errors: dict[str, str] = {}

        if user_input is not None:
            chosen = sorted(int(z) for z in user_input.get(CONF_ENABLED_ZONES, []))
            if not chosen:
                errors["base"] = "no_zones_selected"
            else:
                return self.async_create_entry(
                    title="",
                    data={**self._config_entry.options, CONF_ENABLED_ZONES: chosen},
                )

        current = [str(z) for z in enabled_zones(self._config_entry, max_zones)]
        schema = vol.Schema({
            vol.Required(CONF_ENABLED_ZONES, default=current): selector.SelectSelector(
                selector.SelectSelectorConfig(
                    options=[
                        selector.SelectOptionDict(
                            value=str(zone), label=self._zone_label(zone)
                        )
                        for zone in range(1, max_zones + 1)
                    ],
                    multiple=True,
                    mode=selector.SelectSelectorMode.LIST,
                )
            ),
        })
        return self.async_show_form(step_id="zones", data_schema=schema, errors=errors)

    # --- Run Now durations ---

    async def async_step_run_now(self, user_input: dict[str, Any] | None = None) -> FlowResult:
        """How long each selected zone waters when its Run Now switch goes on."""
        data = self._device_data()
        max_zones = data.max_zones if data else MAX_ZONES
        max_run = run_now_max(data.max_zone_run_time if data else None)
        zones = enabled_zones(self._config_entry, max_zones)

        if user_input is not None:
            per_zone = dict(self._config_entry.options.get(CONF_ZONE_DURATIONS) or {})
            for zone in zones:
                per_zone[str(zone)] = int(user_input[f"zone_{zone}"])
            return self.async_create_entry(
                title="",
                data={
                    **self._config_entry.options,
                    CONF_ZONE_DURATION: int(user_input[CONF_ZONE_DURATION]),
                    CONF_ZONE_DURATIONS: per_zone,
                },
            )

        slider = _minutes_selector(
            RUN_NOW_MIN_DURATION, max_run, selector.NumberSelectorMode.SLIDER
        )
        fields: dict = {
            vol.Required(
                CONF_ZONE_DURATION,
                default=default_duration(self._config_entry, max_run),
            ): slider,
        }
        for zone in zones:
            fields[
                vol.Required(
                    f"zone_{zone}",
                    default=zone_duration(self._config_entry, zone, max_run),
                )
            ] = slider

        return self.async_show_form(
            step_id="run_now",
            data_schema=vol.Schema(fields),
            description_placeholders={
                "max_run": str(max_run),
                "zones": ", ".join(self._zone_label(z) for z in zones),
            },
        )

    # --- Permissions ---

    async def async_step_permissions(self, user_input: dict[str, Any] | None = None) -> FlowResult:
        """Who may edit schedules from HA (the set_program service and any editor card)."""
        if user_input is not None:
            return self.async_create_entry(
                title="",
                data={
                    **self._config_entry.options,
                    CONF_ADMIN_ONLY_EDIT: bool(user_input[CONF_ADMIN_ONLY_EDIT]),
                },
            )
        schema = vol.Schema({
            vol.Required(
                CONF_ADMIN_ONLY_EDIT,
                default=bool(self._config_entry.options.get(CONF_ADMIN_ONLY_EDIT, False)),
            ): selector.BooleanSelector(),
        })
        return self.async_show_form(step_id="permissions", data_schema=schema)

    # --- Program editors ---
    #
    # One thin step per program because the flow manager dispatches on the step
    # id; they all share _async_program_step.
    #
    # Editing rules (docs/design-editor-ux.md section 4): the first start slot is
    # always on, so it is a required field and can never be blank; later slots
    # show their parked times with an arm checkbox; a day filter set on the
    # controller is shown and kept; hidden zones keep their minutes; the form is
    # prefilled from a fresh read of the controller, and the save is refused if
    # the stored schedule changed in the meantime.

    async def async_step_program_1(self, user_input: dict[str, Any] | None = None) -> FlowResult:
        return await self._async_program_step(1, user_input)

    async def async_step_program_2(self, user_input: dict[str, Any] | None = None) -> FlowResult:
        return await self._async_program_step(2, user_input)

    async def async_step_program_3(self, user_input: dict[str, Any] | None = None) -> FlowResult:
        return await self._async_program_step(3, user_input)

    async def _async_program_step(
        self, program: int, user_input: dict[str, Any] | None
    ) -> FlowResult:
        coordinator = self._coordinator()
        if coordinator is None or not coordinator.data:
            return self.async_abort(reason="no_device_data")

        data = coordinator.data
        zones = enabled_zones(self._config_entry, data.max_zones)
        errors: dict[str, str] = {}
        shown = user_input  # what the re-rendered form is prefilled with, if anything

        if user_input is not None:
            # A cleared optional time is simply absent from user_input; remember it
            # as "blank" so a re-render does not refill it from the controller.
            user_input = {
                **{f"start_time_{i}": None for i in range(2, START_SLOTS + 1)},
                **user_input,
            }
            shown = user_input
            try:
                await coordinator.async_apply_schedule(
                    program,
                    lambda current: _schedule_from_form(current, user_input, zones),
                    expected=self._snapshots.get(program),
                )
            except sched.ScheduleConflict as err:
                # Show the controller's new values, keeping only the fields this
                # user actually changed. Re-submitting the whole stale form would
                # silently revert someone else's edit in every other field.
                shown = _changed_fields(
                    _form_values(self._snapshots[program], zones), user_input
                )
                self._snapshots[program] = err.live
                errors["base"] = "conflict"
            except sched.ScheduleBusy:
                errors["base"] = "program_running"
            except sched.ScheduleInvalid as err:
                errors["base"] = err.errors[0]
            except sched.ScheduleUnverified:
                errors["base"] = "not_stored"
            except Exception:  # noqa: BLE001 — reported in the form, logged by HA
                errors["base"] = "save_failed"
            else:
                self._snapshots.pop(program, None)
                return self._finish()

        if program not in self._snapshots:
            try:
                self._snapshots[program] = await coordinator.async_read_schedule(program)
            except Exception:  # noqa: BLE001
                return self.async_abort(reason="no_device_data")
        current = self._snapshots[program]

        return self.async_show_form(
            step_id=f"program_{program}",
            data_schema=_program_schema(current, shown, zones, data.max_zone_run_time),
            errors=errors,
            description_placeholders={
                "program": str(program),
                "max_run": str(data.max_zone_run_time),
                "zones": ", ".join(self._zone_label(z) for z in zones),
                "current": sched.describe(current, data.zone_names),
            },
        )


def _program_schema(
    current: sched.Schedule,
    user_input: dict[str, Any] | None,
    zones: list[int],
    max_run: int,
) -> vol.Schema:
    """Build the edit form, prefilled from the controller (overlaid by any submitted values)."""
    values = _form_values(current, zones)
    values.update(user_input or {})

    mode_options = [
        selector.SelectOptionDict(value=MODE_DAYS, label="Chosen days"),
        selector.SelectOptionDict(value=sched.FILTER_EVEN, label="Every even date (all days)"),
        selector.SelectOptionDict(value=sched.FILTER_ODD, label="Every odd date (all days)"),
        selector.SelectOptionDict(value=sched.FILTER_EVERY_N, label="Every N days (all days)"),
    ]
    if current.is_advanced:
        mode_options.append(
            selector.SelectOptionDict(
                value=MODE_KEEP, label="Keep as set on the controller (days plus a date filter)"
            )
        )
    offered = {opt["value"] for opt in mode_options}
    if values["day_mode"] not in offered:
        # e.g. "keep" submitted before the controller's copy stopped being advanced
        values["day_mode"] = _form_values(current, zones)["day_mode"]

    fields: dict = {
        vol.Required("enabled", default=values["enabled"]): selector.BooleanSelector(),
        vol.Required("day_mode", default=values["day_mode"]): selector.SelectSelector(
            selector.SelectSelectorConfig(
                options=mode_options, mode=selector.SelectSelectorMode.DROPDOWN
            )
        ),
        vol.Required("days", default=values["days"]): selector.SelectSelector(
            selector.SelectSelectorConfig(
                options=[
                    selector.SelectOptionDict(value=d, label=DAY_LABELS[d]) for d in DAY_KEYS
                ],
                multiple=True,
                mode=selector.SelectSelectorMode.LIST,
            )
        ),
        vol.Required("every_n", default=values["every_n"]): selector.NumberSelector(
            selector.NumberSelectorConfig(
                min=1, max=sched.MAX_EVERY_N, step=1, mode=selector.NumberSelectorMode.BOX,
                unit_of_measurement="days",
            )
        ),
        # Slot 1 is always on: required, prefilled, never blank. A program that
        # should not water simply stays disabled.
        vol.Required("start_time_1", default=values["start_time_1"]): selector.TimeSelector(),
    }

    for i in range(2, START_SLOTS + 1):
        value = values[f"start_time_{i}"]
        # Optional with a suggested value rather than a default: clearing the box
        # has to leave the key out of user_input so the slot can be emptied.
        fields[
            vol.Optional(
                f"start_time_{i}", description={"suggested_value": value} if value else None
            )
        ] = selector.TimeSelector()
        fields[
            vol.Required(f"armed_{i}", default=values[f"armed_{i}"])
        ] = selector.BooleanSelector()

    # Schedule durations start at 0 (= skip this zone) and stay a box rather than
    # a slider: a program can legitimately water a zone for far longer than a
    # manual Run Now.
    box = _minutes_selector(0, max_run, selector.NumberSelectorMode.BOX)
    for zone in zones:
        fields[vol.Required(f"zone_{zone}", default=values[f"zone_{zone}"])] = box

    return vol.Schema(fields)
