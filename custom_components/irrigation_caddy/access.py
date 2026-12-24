"""Which controller a request is for, and whether the caller may edit its schedules."""
from __future__ import annotations

from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError

from .const import CONF_ADMIN_ONLY_EDIT, DOMAIN
from .coordinator import IrrigationCaddyCoordinator


def resolve(hass: HomeAssistant, entry_id: str | None = None) -> tuple[str, IrrigationCaddyCoordinator]:
    """The (entry_id, coordinator) a request is for: the named entry, else the only one.

    With more than one controller set up, an unnamed one is refused rather than
    guessed, even while some of them are not loaded.
    """
    coordinators = hass.data.get(DOMAIN, {})
    if not coordinators:
        raise HomeAssistantError("No Irrigation Caddy is configured")
    if entry_id is not None:
        if entry_id not in coordinators:
            raise HomeAssistantError(f"Irrigation Caddy entry {entry_id} is not loaded")
        return entry_id, coordinators[entry_id]
    configured = [e for e in hass.config_entries.async_entries(DOMAIN) if not e.disabled_by]
    if len(configured) > 1 or len(coordinators) > 1:
        raise HomeAssistantError(
            "More than one Irrigation Caddy is set up: choose one with config_entry_id"
        )
    only = next(iter(coordinators))
    return only, coordinators[only]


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
