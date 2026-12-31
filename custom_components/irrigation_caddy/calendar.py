"""A read-only calendar of scheduled watering runs.

Events are worked out from the schedules stored on the controller (the same data
the program sensors show), so they cost no extra requests to the device and change
as soon as a schedule is saved. The controller's own calendar.json is not used: it
is wrong for any program that does not run every day.
Editing events is not offered; use the schedule card or the program editors.
"""
from __future__ import annotations

from datetime import datetime
from typing import Any

from homeassistant.components.calendar import CalendarEntity, CalendarEvent
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import DOMAIN
from .coordinator import IrrigationCaddyCoordinator
from .device_info import programs_device_info
from .view import calendar_runs, current_or_next_run


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    coordinator: IrrigationCaddyCoordinator = hass.data[DOMAIN][entry.entry_id]
    async_add_entities([IrrigationCaddyScheduleCalendar(coordinator, entry)])


def _event(run: dict[str, Any]) -> CalendarEvent:
    return CalendarEvent(
        start=run["start"],
        end=run["end"],
        summary=run["summary"],
        description=run["description"],
    )


class IrrigationCaddyScheduleCalendar(CoordinatorEntity[IrrigationCaddyCoordinator], CalendarEntity):
    """Upcoming watering runs of all three programs."""

    _attr_has_entity_name = True
    _attr_name = "Schedule"
    _attr_icon = "mdi:calendar-clock"

    def __init__(self, coordinator: IrrigationCaddyCoordinator, entry: ConfigEntry) -> None:
        super().__init__(coordinator)
        self._attr_unique_id = f"{entry.entry_id}_schedule_calendar"
        self._attr_device_info = programs_device_info(entry, coordinator.system_device_id)

    @property
    def event(self) -> CalendarEvent | None:
        """The run in progress by the schedule, else the next one."""
        if not self.coordinator.data:
            return None
        run = current_or_next_run(self.coordinator.data)
        return _event(run) if run else None

    async def async_get_events(
        self, hass: HomeAssistant, start_date: datetime, end_date: datetime
    ) -> list[CalendarEvent]:
        if not self.coordinator.data:
            return []
        return [_event(r) for r in calendar_runs(self.coordinator.data, start_date, end_date)]
