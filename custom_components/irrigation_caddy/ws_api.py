"""Websocket API used by the schedule card.

``irrigation_caddy/schedule/get`` does a fresh, locked read of one program;
``irrigation_caddy/schedule/set`` saves a whole schedule safely (see
coordinator.async_apply_schedule). Any logged-in user may read; editing follows the
"Only administrators can edit schedules" option, the same as the set_program service.
Failures are normal results with ``ok: false`` so the card can show them in place.
"""
from __future__ import annotations

from typing import Any

import voluptuous as vol

from homeassistant.components import websocket_api
from homeassistant.core import HomeAssistant

from . import schedule as sched
from .access import edit_allowed, resolve
from .const import MAX_PROGRAMS
from .view import schedule_view

_PROGRAM = vol.All(vol.Coerce(int), vol.Range(min=1, max=MAX_PROGRAMS))


def async_register(hass: HomeAssistant) -> None:
    websocket_api.async_register_command(hass, ws_get)
    websocket_api.async_register_command(hass, ws_set)


def _zones(coordinator) -> list[dict[str, Any]]:
    names = coordinator.data.zone_names if coordinator.data else []
    return [
        {
            "zone": z,
            "name": names[z - 1] if z <= len(names) and names[z - 1] else f"Zone {z}",
            "shown": z in coordinator.enabled_zones,
        }
        for z in range(1, sched.ZONES + 1)
    ]


@websocket_api.websocket_command(
    {
        vol.Required("type"): "irrigation_caddy/schedule/get",
        vol.Required("program"): _PROGRAM,
        vol.Optional("entry_id"): str,
    }
)
@websocket_api.async_response
async def ws_get(hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict) -> None:
    try:
        entry_id, coordinator = resolve(hass, msg.get("entry_id"))
        schedule = await coordinator.async_read_schedule(msg["program"])
    except Exception as err:  # noqa: BLE001 — reported to the card
        connection.send_result(msg["id"], {"ok": False, "error": "unreachable", "message": str(err)})
        return
    data = coordinator.data
    connection.send_result(
        msg["id"],
        {
            "ok": True,
            "entry_id": entry_id,
            "program": msg["program"],
            "schedule": sched.to_json(schedule),
            "view": schedule_view(data, msg["program"], schedule) if data else None,
            "zones": _zones(coordinator),
            "limits": {
                "max_zone_minutes": data.max_zone_run_time if data else 40,
                "max_every_n": sched.MAX_EVERY_N,
            },
            "running": bool(data and data.running and data.prog_number == msg["program"]),
            "can_edit": edit_allowed(hass, entry_id, connection.user.is_admin),
        },
    )


@websocket_api.websocket_command(
    {
        vol.Required("type"): "irrigation_caddy/schedule/set",
        vol.Required("program"): _PROGRAM,
        vol.Required("schedule"): dict,
        vol.Optional("expected"): dict,
        vol.Optional("dry_run", default=False): bool,
        vol.Optional("entry_id"): str,
    }
)
@websocket_api.async_response
async def ws_set(hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict) -> None:
    try:
        entry_id, coordinator = resolve(hass, msg.get("entry_id"))
    except Exception as err:  # noqa: BLE001
        connection.send_result(msg["id"], {"ok": False, "error": "unreachable", "message": str(err)})
        return
    if not edit_allowed(hass, entry_id, connection.user.is_admin):
        connection.send_result(
            msg["id"],
            {"ok": False, "error": "forbidden", "message": "Only administrators can edit irrigation schedules"},
        )
        return
    try:
        new = sched.from_json(msg["schedule"])
        expected = sched.from_json(msg["expected"]) if msg.get("expected") else None
        result = await coordinator.async_apply_schedule(
            msg["program"], new, expected=expected, dry_run=msg["dry_run"]
        )
    except sched.ScheduleError as err:
        connection.send_result(msg["id"], sched.error_payload(err))
        return
    except Exception as err:  # noqa: BLE001 — UpdateFailed and network errors
        connection.send_result(msg["id"], sched.error_payload(err))
        return
    data = coordinator.data
    connection.send_result(
        msg["id"],
        {
            "ok": True,
            "state": result.state,
            "schedule": sched.to_json(result.schedule),
            "changes": result.changes,
            "view": schedule_view(data, msg["program"], result.schedule) if data else None,
        },
    )
