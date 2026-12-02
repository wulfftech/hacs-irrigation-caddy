"""Which controller a request is for, and whether the caller may edit its schedules."""
from __future__ import annotations

from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError

from .const import CONF_ADMIN_ONLY_EDIT, DOMAIN
from .coordinator import IrrigationCaddyCoordinator


def resolve(hass: HomeAssistant, entry_id: str | None = None) -> tuple[str, IrrigationCaddyCoordinator]:
    """The (entry_id, coordinator) a request is for: the named entry, else the first one."""
    coordinators = hass.data.get(DOMAIN, {})
    if not coordinators:
        raise HomeAssistantError("No Irrigation Caddy is configured")
    if entry_id is not None:
        if entry_id not in coordinators:
            raise HomeAssistantError(f"Irrigation Caddy entry {entry_id} is not loaded")
        return entry_id, coordinators[entry_id]
    first = next(iter(coordinators))
    return first, coordinators[first]


def edit_allowed(hass: HomeAssistant, entry_id: str, is_admin: bool | None) -> bool:
    """Whether a caller may edit schedules.

    ``is_admin`` None means "no user" (an automation or the system), which is
    always allowed. With the "Only administrators can edit schedules" option on,
    a person must be an administrator.
    """
    entry = hass.config_entries.async_get_entry(entry_id)
    if entry is None or not entry.options.get(CONF_ADMIN_ONLY_EDIT):
        return True
    return is_admin is None or bool(is_admin)
