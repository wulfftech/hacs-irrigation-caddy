"""Button entities for Irrigation Caddy — momentary run/stop commands."""
from __future__ import annotations

from datetime import timedelta

from homeassistant.components.button import ButtonEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity
from homeassistant.util import dt as dt_util

from .access import RAIN_DELAY_DENIED, async_require_admin
from .const import DOMAIN, MAX_PROGRAMS
from .coordinator import IrrigationCaddyCoordinator, describe_failure
from .device_info import programs_device_info, system_device_info


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    coordinator: IrrigationCaddyCoordinator = hass.data[DOMAIN][entry.entry_id]

    entities: list[ButtonEntity] = [IrrigationCaddyStopButton(coordinator, entry)]

    for program in range(1, MAX_PROGRAMS + 1):
        entities.append(IrrigationCaddyProgramRunButton(coordinator, entry, program))

    entities.append(IrrigationCaddyRunNowRepeatButton(coordinator, entry))
    entities.append(IrrigationCaddyRainDelayButton(coordinator, entry))
    entities.append(IrrigationCaddyCancelRainDelayButton(coordinator, entry))

    async_add_entities(entities)


class IrrigationCaddyStopButton(CoordinatorEntity[IrrigationCaddyCoordinator], ButtonEntity):
    """End the run in progress without disabling the system.

    The System switch is what turns the whole controller on/off.
    """

    _attr_has_entity_name = True
    _attr_name = "Stop Watering"
    _attr_icon = "mdi:stop-circle-outline"

    def __init__(self, coordinator: IrrigationCaddyCoordinator, entry: ConfigEntry) -> None:
        super().__init__(coordinator)
        self._entry = entry
        self._attr_unique_id = f"{entry.entry_id}_stop_watering"
        fw = coordinator.data.firmware_version if coordinator.data else ""
        self._attr_device_info = system_device_info(coordinator.host, coordinator.port, entry, fw)

    @property
    def available(self) -> bool:
        # A failed poll must not make "stop" uncallable; the request itself fails.
        return True

    async def async_press(self) -> None:
        try:
            await self.coordinator.async_stop_zone()
        except Exception as err:
            raise HomeAssistantError(
                f"Could not stop watering, check the controller: {describe_failure(err)}"
            ) from err


class IrrigationCaddyProgramRunButton(CoordinatorEntity[IrrigationCaddyCoordinator], ButtonEntity):
    """Run a saved program now (momentary — programs are not a toggleable state).

    The device reports this run as progNumber=4 (Run Now); per-program state
    sensors report "running" only for scheduled runs of that program.
    """

    _attr_has_entity_name = True
    _attr_name = None  # set in __init__
    _attr_icon = "mdi:play-circle-outline"

    def __init__(self, coordinator: IrrigationCaddyCoordinator, entry: ConfigEntry, program: int) -> None:
        super().__init__(coordinator)
        self._program = program
        self._entry = entry
        self._attr_unique_id = f"{entry.entry_id}_program_{program}_run"
        self._attr_name = f"Run Program {program} Now"
        self._attr_device_info = programs_device_info(entry, coordinator.system_device_id)

    async def async_press(self) -> None:
        try:
            await self.coordinator.async_run_program(self._program)
        except Exception as err:
            raise HomeAssistantError(
                f"Could not start program {self._program}: {describe_failure(err)}"
            ) from err


class IrrigationCaddyRunNowRepeatButton(CoordinatorEntity[IrrigationCaddyCoordinator], ButtonEntity):
    """Re-run the stored Run Now configuration ("repeat last manual watering").

    The firmware persists the per-zone durations of the last manual run; this
    replays them unchanged. Fails with a clear error if nothing is stored yet.
    """

    _attr_has_entity_name = True
    _attr_name = "Repeat Run Now"
    _attr_icon = "mdi:replay"

    def __init__(self, coordinator: IrrigationCaddyCoordinator, entry: ConfigEntry) -> None:
        super().__init__(coordinator)
        self._entry = entry
        self._attr_unique_id = f"{entry.entry_id}_run_now_repeat"
        self._attr_device_info = programs_device_info(entry, coordinator.system_device_id)

    async def async_press(self) -> None:
        try:
            await self.coordinator.async_run_now_repeat()
        except Exception as err:
            raise HomeAssistantError(
                f"Could not repeat the last Run Now: {describe_failure(err)}"
            ) from err


class IrrigationCaddyRainDelayButton(CoordinatorEntity[IrrigationCaddyCoordinator], ButtonEntity):
    """Skip scheduled watering for the next 24 hours."""

    _attr_has_entity_name = True
    _attr_name = "Rain Delay 24 Hours"
    _attr_icon = "mdi:weather-pouring"

    def __init__(self, coordinator: IrrigationCaddyCoordinator, entry: ConfigEntry) -> None:
        super().__init__(coordinator)
        self._entry = entry
        self._attr_unique_id = f"{entry.entry_id}_rain_delay_24h"
        self._attr_device_info = programs_device_info(entry, coordinator.system_device_id)

    async def async_press(self) -> None:
        # HA sets the caller's context on the entity just before the press.
        await async_require_admin(self.hass, self._entry.entry_id, self._context, RAIN_DELAY_DENIED)
        try:
            await self.coordinator.async_set_rain_delay(
                dt_util.utcnow() + timedelta(hours=24), "Set from Home Assistant"
            )
        except Exception as err:
            raise HomeAssistantError(f"Could not set the rain delay: {err}") from err


class IrrigationCaddyCancelRainDelayButton(CoordinatorEntity[IrrigationCaddyCoordinator], ButtonEntity):
    """End the active rain delay now."""

    _attr_has_entity_name = True
    _attr_name = "Cancel Rain Delay"
    _attr_icon = "mdi:weather-partly-cloudy"

    def __init__(self, coordinator: IrrigationCaddyCoordinator, entry: ConfigEntry) -> None:
        super().__init__(coordinator)
        self._entry = entry
        self._attr_unique_id = f"{entry.entry_id}_rain_delay_cancel"
        self._attr_device_info = programs_device_info(entry, coordinator.system_device_id)

    async def async_press(self) -> None:
        await async_require_admin(self.hass, self._entry.entry_id, self._context, RAIN_DELAY_DENIED)
        try:
            await self.coordinator.async_cancel_rain_delay()
        except Exception as err:
            raise HomeAssistantError(f"Could not end the rain delay: {err}") from err
