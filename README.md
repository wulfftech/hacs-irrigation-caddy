# Irrigation Caddy — Home Assistant Integration

[![hacs_badge](https://img.shields.io/badge/HACS-Custom-orange.svg)](https://github.com/hacs/integration)

A Home Assistant custom integration for the **KGControls Irrigation Caddy S1** (ICEthS1) ethernet-connected sprinkler controller.

## Features

- **Zone switches**: one per zone on a **Run Now** device, mirroring the controller's own
  Run Now page. Turn one on to water that zone; it stays on for the whole run and turning
  it off stops that zone, without disabling the controller. A program carries on with its next zone
- **Zone selection**: the controller always reports nine outputs; pick the ones that are
  actually wired up and the rest get no entities at all
- **Per-zone run durations**: a 1–30 minute slider per zone, plus a default for zones you
  haven't set
- **Schedule editor**: edit each program's days, start times and per-zone run times from the
  integration's **Configure** dialog
- **Program buttons**: momentary "run program now" pushbuttons for each of the 3 programs
- **Stop Watering button**: ends the run in progress, all its zones, without disabling the system.
  Use it to end a run: a zone switch stops only its own zone
- **Program enable switches**: arm/disarm any program's schedule (real persisted device state)
- **Program state sensors**: per-program `running` / `enabled` / `disabled`, with the full
  schedule (days, start times, per-zone durations) exposed as attributes
- **Sensors**: active zone name, active program number, remaining watering time
- **Binary sensors**: currently watering, controller enabled/disabled, rain sensor
- **Config flow**: set up via the HA UI, no YAML required; finds controllers on the local network
- Local polling every 30 seconds, with no cloud dependency

## Supported Hardware

| Model | Zones | Tested |
|---|---|---|
| ICEthS1 | Up to 9 | Yes |

## Installation

### Via HACS (recommended)

1. Open HACS → Integrations → ⋮ → Custom repositories
2. Add `https://github.com/wulfftech/irrigation-caddy` as an **Integration**
3. Search for "Irrigation Caddy" and install
4. Restart Home Assistant

### Manual

Copy `custom_components/irrigation_caddy/` into your HA `custom_components/` directory and restart.

## Setup

1. Go to **Settings → Devices & Services → Add Integration**
2. Search for **Irrigation Caddy**
3. Pick your controller from those found on the network, or choose **Enter address** and type its
   hostname or IP address (e.g. `icaddy.local` or `192.0.2.10`). The address form also opens when
   none is found
4. Click **Submit**

The search is a UDP broadcast (port 30303), so it only finds controllers on the same network
segment as Home Assistant; across VLANs or subnets, enter the address. Home Assistant may also
show a controller as **Discovered** when it sees its DHCP details. Controllers already set up
are not offered again.

## Configure

Click **Configure** on the integration card. You get a menu:

- **Zones**: which of the controller's nine outputs appear in Home Assistant
- **Run Now**: the run time for each selected zone, plus the fallback used by any zone
  that hasn't been given one. Sliders, 1–30 minutes (or the controller's `maxZRunTime`
  if that is lower)
- **Edit Program 1 / 2 / 3**: the full schedule editor (see below)
- **Who can edit schedules**: optionally limit schedule editing and rain delays to administrators

Zones you don't select get no switch, no duration slider, and no field in the program
editors, so to add a zone to a program, select it under **Zones** first. Deselecting a
zone never rewrites a saved schedule: the controller keeps whatever duration it already
had for that zone.

## Entities Created

For a controller named "Irrigation Caddy (icaddy.local)":

| Entity | Type | Description |
|---|---|---|
| `switch.run_now_<zone name>` | Switch | One per selected zone. Run that zone now; on while it waters, off to stop it |
| `number.run_now_<zone name>_duration` | Number | One per selected zone. How long it runs when switched on (1–30 min slider) |
| `number.run_now_default_run_duration` | Number | Fallback duration for zones with no duration of their own |
| `button.run_program_N_now` × 3 | Button | Trigger that program's schedule immediately |
| `button.stop_watering` | Button | End the run in progress (system stays enabled) |
| `button.repeat_run_now` | Button | Replay the last manual watering's zone durations |
| `switch.system` | Switch | Master ON/OFF (disables all watering when off). OFF also ends a manual run |
| `switch.program_N_enabled` × 3 | Switch | Arm/disarm each program's schedule |
| `sensor.program_N_state` × 3 | Sensor | `running` / `enabled` / `disabled` + schedule attributes |
| `sensor.run_now_state` | Sensor | `running` while a manual run is active + stored Run Now durations |
| `sensor.active_zone` | Sensor | Name of currently active zone |
| `sensor.active_program` | Sensor | Active program number (0 = none, 4 = manual run) |
| `sensor.zone_time_remaining` / `_program_time_remaining` | Sensor | Seconds left in current run |
| `calendar.programs_schedule` | Calendar | Upcoming runs of all three programs (read-only) |
| `sensor.programs_next_watering` | Timestamp sensor | When the next scheduled run starts; attributes say which program and whether it will run |
| `sensor.programs_rain_delay_until` | Timestamp sensor | When the active rain delay ends |
| `button.programs_rain_delay_24_hours` / `..._cancel_rain_delay` | Buttons | Start a 24 h rain delay, or end it |
| `binary_sensor.watering` | Binary Sensor | True when any zone is running |
| `binary_sensor.system_enabled` | Binary Sensor | True when controller is enabled |
| `binary_sensor.rain_sensor_*` | Binary Sensor | Rain sensor wet/enabled state |

> **Upgrading to v1.5.0.** On first load the integration picks which zones to show:
> any zone watered by a program, plus any zone you've renamed on the controller. Zones
> still carrying the firmware's placeholder name (`Zone 6`, `Zone 7`…) and used by no
> program are hidden, and their switches and duration entities are removed from the
> registry. Change the selection under **Configure → Zones** at any time; saving reloads
> the integration. Run Now durations are now 1–30 minute sliders; a longer value set
> previously is clamped to 30.
>
> **Upgrading to v1.4.0.** The "Zones" device is now called **Run Now**, matching the
> controller's own web UI. The `button.run_zone_N_now` buttons are gone; use the zone
> switches instead, and update any automation that pressed one. The old
> `number.zone_run_duration` keeps its entity id and history: it is now labelled
> *Default Run Duration*, and the new per-zone durations override it.
> HA will show the removed buttons as restored/unavailable; delete them from
> Settings → Devices & Services → Entities.
>
> Upgrading from ≤ v1.1.x as well: the original zone and program-run switches were replaced
> by buttons in v1.2.0, so those stale entities may also need deleting.

## Editing Schedules

Three routes, all writing straight to the controller through one write path: every
read and write is serialised (the controller is a small single-threaded device), a save
is refused while that program is running, and the controller is read back afterwards to
confirm it stored what was sent.

### From a dashboard (schedule card)

The integration ships a card, `custom:irrigation-schedule-card`, and loads it on every dashboard
page itself, so there is nothing to install. Add one per program:

```yaml
type: custom:irrigation-schedule-card
program: 1        # 1, 2 or 3
# title: Front garden            (optional)
# entity: sensor.programs_program_1_state   (optional, this is the default)
```

It shows the program read-only (days, start times with their active state, zones, the next run and
why it won't run if the system is off or the rain sensor is wet). **Edit schedule** loads a fresh copy
from the controller with every field prefilled, highlights what you change with its old value ("was 5
min"), lists the changes in words above **Save**, and asks for a second tap on risky ones (switching a
program off, a midnight start, a zone changing by 20 minutes or more). It saves as one write and tells
you if the controller changed in the meantime (your edits are kept on top of the new values), if the
program is running, or if the controller was too busy to confirm the save yet. Times use your device's
12/24-hour setting. It uses plain browser inputs and no Home Assistant frontend internals, so it does
not break when HA renames its components. If a dashboard shows "Custom element doesn't exist" after an
update, hard-refresh the page or the companion app once.

Editing follows the same rule as the service: any logged-in user, or administrators only if you turn
on **Configure → Who can edit schedules**.

### From the UI

**Settings → Devices & Services → Irrigation Caddy → Configure → Edit Program N.**
The form is pre-filled from a fresh read of the controller, shows the current schedule in
its description, and refuses to save if someone changed the program on the controller's own
web UI while you were editing (it reloads your changes against the new values instead).

- **Program enabled**: arm or disarm the whole program
- **Days mode**: *Chosen days*, *every even date*, *every odd date* or *every N days*. The
  three filter modes water on all seven days. A program that has days **and** a date filter
  set on the controller shows a "keep as set on the controller" option and is left alone
  unless you pick another mode
- **Start time 1 (always on)**: the controller cannot turn its first start slot off, so this
  field always needs a time (keep the program disabled if it shouldn't water). A slot at
  00:00 really is a midnight start
- **Start time 2–5**: each has a time and an **active** box. Untick it to keep a time
  without using it; clear the time to empty the slot
- **Zone run time**: one box per selected zone; minutes, 0 to skip that zone. Capped at
  the controller's own zone limit (`maxZRunTime`, 40 minutes by default); schedules are
  not held to the 30-minute Run Now slider limit. Zones hidden under **Zones** keep their
  time

### From an automation (`set_program` service)

The same edits are available as `irrigation_caddy.set_program`. Any field
you omit keeps its current value, so you can change just days, just times, or just durations:

```yaml
# Example: Program 2 waters Mon/Wed/Fri at 06:00 and 18:30, zone 1 for 10 min
service: irrigation_caddy.set_program
data:
  program: 2
  enabled: true
  days: ["mon", "wed", "fri"]
  start_times: ["06:00", "18:30"]   # up to 5, 24-hour HH:MM; the first is the always-on slot
  zone_durations: {"1": 10}         # shown zones not listed are set to 0 (skipped)
```

Fields:

| Field | Type | Notes |
|---|---|---|
| `program` | int 1–3 | required |
| `enabled` | bool | arm/disarm the program |
| `days` | list | subset of mon/tue/wed/thu/fri/sat/sun |
| `start_times` | list of HH:MM | 1–5; every listed time is activated, the first goes in the always-on slot; unlisted slots keep their time but are turned off |
| `day_filter` | `none`, `even`, `odd`, `every_n` | a filter waters on all seven days unless `days` is also given |
| `every_n` | int 1–30 | interval for `every_n` |
| `zone_durations` | map zone→minutes | shown zones not listed are skipped; zones hidden under **Zones** keep their time |

The service is available to every Home Assistant user (and to scripts they run). Turn on
**Configure → Who can edit schedules** to limit it, and [rain delays](#rain-delay), to administrators. Automations are not affected, and neither are the program enable switches or the Run Now controls.

The current schedule is visible on `sensor.program_N_state`: the classic attributes, plus a
structured `schedule` attribute (days, day filter, all five start slots with their active state,
zone minutes, `next_run`, `will_run` and the reason it won't). Next-run times for even/odd,
every-N and partial-day programs follow the controller's own calendar and have not been
verified against its real scheduler.

> **Upgrading to v1.6.0.** Saving a program no longer wipes a start time that was kept but
> turned off, or its even/odd and every-N setting (v1.5.1 fixed the latter). The first start
> slot is treated as always on, as the controller does, so a program with a 00:00 first slot shows
> a midnight start. `set_program` leaves zones hidden under **Zones** alone.
>
> `set_program` is stricter than before: it refuses to save an enabled program with no days or
> no zone time, and refuses a program that is running; choosing only `every_n` or a filter ticks all
> seven days. The program enable switches still work while a program runs.

## Calendar and next watering

`calendar.programs_schedule` lists the scheduled runs of all three programs, from today on. It is
worked out from the schedules stored on the controller (no extra traffic to the device) and is
read-only. Earlier days are not listed. `sensor.programs_next_watering`
is the next start time; its `will_run` attribute is false, with a `reason`, when the controller is
switched off or its rain sensor is wet. Times for even/odd, every-N and partial-day programs follow
the controller's own calendar and have not been verified against its real scheduler.

## Rain delay

`irrigation_caddy.rain_delay` skips scheduled watering until a time (`hours: 24`, or
`until: "2026-12-04 23:59:00"`, at most 7 days). The controller has no rain delay of its own, so
this switches the whole controller off, like its System OFF button, and back on afterwards. That also
stops anything watering at that moment. `irrigation_caddy.cancel_rain_delay` ends it early.

With **Configure → Who can edit schedules** limited to administrators, only they can set or cancel
a delay (the two actions, the two buttons, and switching **System** on during a delay, which ends it).
Automations and the forecast blueprint still work. A script run by a person counts as that person.
Switching **System** off stays open to everyone.

> **Upgrading to v2.1.0.** If you limit schedule editing to administrators, other users can no longer
> set or cancel a rain delay.

- System OFF from HA and a rain delay stop watering at once and end a manual run (a zone switch, Run Now
  or a program button).
- A run started by the controller's own schedule cannot be ended while the system is off. Switched on
  before that run's scheduled end, it carries on from where the clock says it should be. To end it, press
  **Stop Watering** with the system on.
- System OFF **at the controller** ends nothing: a run can come back when the system is switched on.
- Stop Watering, System OFF and a rain delay clear the controller's memory of the last manual run, so
  **Repeat Run Now** then has nothing to repeat.
- Only what the delay switched off is switched back on: a controller that was already off stays off.
- Switching the controller on during a delay (from HA or at the controller) ends the delay.
  Switching it off with the System switch in HA keeps it off afterwards.
- The delay survives a Home Assistant restart. The controller cannot time it itself: if Home
  Assistant is down when a delay ends, watering stays off until Home Assistant is back.
- A delay that is already active is only extended; cancel it to shorten it.
- Switching the controller off *at the controller itself* during a delay cannot be told apart from the
  delay, so it is switched back on when the delay ends. Use the System switch in HA to keep it off.
- If it can't be switched back on, a notification appears in HA five minutes after the delay ends and
  HA keeps trying. Whether the controller keeps its off state through a power cut is untested; if it
  does not, a reboot ends the delay early.
- The calendar marks skipped runs, and the next-watering sensor and schedule cards show the delay.

### Skip rain days from the forecast (blueprint)

`blueprints/automation/irrigation_caddy/rain_delay.yaml` checks today's forecast at two times and,
when the forecast rain and chance of rain both reach your thresholds (default 5 mm and 60 %), sets a
rain delay until 23:59. A forecast with no chance of rain is judged on the amount alone. Copy it to your HA `blueprints/automation/irrigation_caddy/` folder (or import
it by URL), then create an automation from it and choose your weather entity. The Bureau of
Meteorology integration's forecast rain is the top of its range, which is why both thresholds apply.

## Automations Example

```yaml
# Extra evening watering for the veggie garden in summer
automation:
  trigger:
    platform: time
    at: "18:30:00"
  action:
    # Runs for whatever number.side_garden_beds_duration is set to
    - service: switch.turn_on
      target:
        entity_id: switch.side_garden_beds
```

```yaml
# Cut a run short if rain is forecast
automation:
  trigger:
    platform: state
    entity_id: binary_sensor.watering
    to: "on"
  condition: "{{ state_attr('weather.home', 'forecast')[0].precipitation > 5 }}"
  action:
    - service: button.press
      target:
        entity_id: button.stop_watering
```

## API Notes

The Irrigation Caddy uses an undocumented HTTP/JSON API. All write payloads in
this integration were captured from the device's own web UI (firmware
ICEthS1-2.0.197) and verified by round-trip testing against a live device:

| Endpoint | Purpose |
|---|---|
| `GET /status.json` | Zone and program status |
| `GET /zoneNames.json` | Zone names |
| `GET /programData.json` | Schedule data |
| `GET /settingsVars.json` | Firmware version, max zone run time |
| `GET /js/indexVarsDyn.js?program=N` | Per-program view variables. The `?program=` parameter is mandatory: without it the device returns whichever program it last had selected. `program=4` is the Run Now pseudo-program |
| `POST /runProgram.htm` | Run a program now (`pgmNum`, `doProgram=1`, `runNow=true`) |
| `POST /program.htm` | Save program schedule / run-now zone durations. A Run Now with every zone at 0 ends a manual run, not a scheduled one |
| `POST /stopSprinklers.htm` | Skip to the next zone (`stop=active`) or disable the system (`stop=off`, which hides a run until the system is on again) |
| `POST /runSprinklers.htm` | Re-enable the system (`run=run`) |

Setup finds controllers with UDP discovery on port 30303: a broadcast of
`"Discovery: Who is out there?"` is answered with two CRLF-terminated lines, the name and the MAC
address. Other devices on Microchip's network stack answer too, so only those with a matching
`status.json` are offered.

## Contributing

PRs welcome! The API has quirks across firmware versions; if your device behaves differently, please open an issue with your firmware version and the raw JSON from `/status.json`.

## License

MIT
