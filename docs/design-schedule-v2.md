# Schedule editing v2 — assessment and design (draft 3)

Status: revised after an independent review (Opus) and then after the Program 3 firmware tests
(2026-12-02, results in §7). Mostly implemented: the write path and editors in 1.6.0, the card in 1.7.0, the calendar and next-watering sensor in 1.8.0. The text below is the design as proposed, and the code differs from it in places. Review findings that changed the design
are in §6; the draft-1 text is superseded by this one.
Not built: the time-zone Repairs issue, the diagnostics platform, the per-slot `armed` field of `set_program`, the card's program tabs, the card's preview of upcoming runs while editing.

**Headline results of the Program 3 tests:** (1) the firmware reads `stHr/stMin/merid` and ignores
the `startTime{i}` text, so v1 does *not* destroy parked start times; (2) v1 *does* clear an
even/odd filter on every save, because it never sends `evenodd`; (3) the firmware's `calendar.json`
is **wrong for any program that doesn't have every day ticked**, so it cannot be the source of the
HA calendar. The calendar is now built from an HA-side expander (§4.1, §4.5).

## 1. Can schedules be edited from HA today?

Yes. On 2026-12-02 a `set_program` call on the disabled Program 3 with its own current values left
`/programData.json` identical except `zoneDuration[9]`, a junk row the firmware rewrites on every
save (`207:147` → `203:131`; it is *not* a total: Program 2 totals 10 min).

**What that first test did and did not prove.** Program 3 was all `00:00` with even/odd off, so it
proved the write pipe works and nothing more. The follow-up tests in §7 cover the rest.

Two write paths exist (v1.5.0): the `irrigation_caddy.set_program` service, and the Configure →
Edit Program wizard. Neither is usable from a dashboard. Parked (disarmed) start times survive a
save (tested), but **an even/odd filter does not**: every save from HA clears it (§2, item 3).

## 2. Findings that shape the design

Checked against the controller's own web UI source (`startTimes.htm`, `htmlDays.htm`,
`js/program.js`) and live data.

1. **Slot 0 cannot be disarmed.** `startTimes.htm` has no `stStat0`; only slots 1–4 have an arm
   checkbox. Program 2's `07:00` (slot 0) runs even though `programData.json` says `isOn:false`; its
   `11:00` (slot 1, genuinely disarmed) does not. v1's "slot 0 is armed when its time ≠ 00:00" is a
   guess; a slot 0 at 12:00 am probably fires at midnight (untested).
2. **The firmware has a `calendar.json` endpoint, but it is unreliable.** `GET
   /calendar.json?start=<epoch>&end=<epoch>` expands every *enabled* program (disabled Program 1 is
   absent) with `end` = start + total runtime, and is correct for a program with **all seven days
   ticked**, with or without even/odd or every-N. For any other day mask it emits only a run of
   consecutive selected days starting *today* and stops at the first unselected day (§7, W-series:
   `Sat` only → nothing; `Wed+Thu+Fri+Sat` on a Wednesday → four days; "all but Wed" on a
   Wednesday → nothing). It is almost certainly a calendar-generator bug rather than the scheduler's
   behaviour, but that is unverified. **Do not use it as the source of truth.** Quirks: element 0 is
   `{}`; times are naive controller-local strings; the `start`/`end` epochs are read as
   controller-local wall-clock, so pass `timegm(local_naive)`; a 42-day window takes ~3.7 s.
3. **Save-payload semantics (tested, §7).** The firmware reads `stHr/stMin/merid` and **ignores
   the `startTime{i}` text**; the arm bit is `stStat{i}`, independent of the stored time, so parked
   times survive and v1 is *not* destructive there. Omitted `stHr/stMin/merid` store `00:00`. But
   **omitting `evenodd` clears an existing even/odd filter**, and omitting `everyNDays` clears
   every-N. v1 echoes `everyNDays` but never sends `evenodd`, so any save from HA silently turns off
   an even/odd schedule set from the controller's own UI. (No program uses even/odd today.)
4. **Day filters.** `evenodd=1` is even, `0` is odd; the web UI makes them mutually exclusive with
   every-N, and the firmware enforces it: posting `evenodd` together with `everyNDays=3` stores
   even/odd and zeroes every-N. The day checkboxes are independent and can be set together with a
   filter. The calendar (all days ticked) shows even = even day-of-month, odd = odd; every-N fires
   on days where `days-since-1970-01-01 mod N == 1`; every 1 = daily. Whether the real scheduler uses
   the same anchor is **unverified**. With even + Mon/Wed/Fri the calendar showed the intersection
   (Wed 2nd, Fri 4th), but that came from the same unreliable generator.
5. **A bare `GET /program.htm` returns `done`.** Even a GET reaches the save handler and reports
   success, so the response is meaningless: read-back via `programData.json` is mandatory, and the
   integration must never GET that URL. (Programs were re-read after the reviewer's one accidental
   GET: unchanged.)
6. **Timezone.** The controller has `timezone 8.0`, `isDST 0`, NTP on. HA is Australia/Perth.
7. **Concurrency.** The poll fires five requests in parallel at a single-threaded device, and
   `indexVarsDyn.js` has server-side "selected program" state.
8. **Stale read-modify-write**, **no read-back**, **no serialisation**, **slot-0 parse mutates data
   in place**, no schedule awareness in HA (carried over from draft 1).
9. Firmware limits: zone run ≤ `maxZRunTime` (40 min; the web UI refuses more). The form allows
   0–12 h × 0–59 min and the service ≤720 min, so HA enforces the 40. The Run Now slider's 1–30 is a
   separate, deliberate cap.

## 3. Principles

- The controller stays the scheduler (it runs with HA down). HA edits its stored schedule and
  mirrors it; it never takes over timing.
- One write path; pure schedule logic in an HA-free module, including a small expander for "when
  does it run" (the firmware's `calendar.json` is not trustworthy, §2.2).
- Anything unproven about the firmware is tested on Program 3 and written down before it is relied on.
  The editor only offers combinations whose behaviour has been observed (§4.4).

## 4. Design

### 4.1 `schedule.py` — pure model (no `homeassistant` imports)

```
Slot     = (time: datetime.time, armed: bool)    # exactly 5; slot 0 is always armed (flag ignored)
Schedule = enabled: bool
           days: frozenset[mon..sun]              # always kept; never dropped on parse
           day_filter: "none" | "even" | "odd" | ("every_n", 1..30)
           slots: tuple[Slot, ...]                # 5, parked (disarmed) slots preserved
           durations: dict[zone 1..9, minutes]    # 0 = skipped; each ≤ maxZRunTime
```

- `parse(programData_entry, indexVarsDyn_text)`: slot 0 = always armed; `evenOdd`/`everyNDays` from
  indexVarsDyn (`evenOdd` 0=odd, 1=even, 2=off); durations from `zDur`; drops `zoneDuration[9]`.
- `build_payload(program, Schedule)` mirrors the web UI exactly: `doProgram=1`, `pgmNum` always,
  `allowRun`, `day_*` for set days only, `stHr/stMin/merid` for **all five slots** (these are what the
  firmware reads; the `startTime{i}` text is sent too for parity but is ignored), `stStat1..4` for
  armed slots 1–4 only, `evenodd` (1 even / 0 odd) **only when a filter is in use, and always then**,
  `everyNDays` always (0 when unused), all nine `z{n}durHr/durMin`. **Rejects any program outside
  1–3** (`pgmNum=4` + `runNow` starts watering). Golden payloads are captured from the live web UI
  and become test fixtures.
- `validate()`: no days ticked, armed time but all durations 0, duration > `maxZRunTime`. Overlap
  checking is **dropped**: firmware behaviour is unknown and its own UI does not check.
- `occurrences(schedule, from, to)`: the expander, used for the calendar entity, `next_watering`
  and the card preview. Rule (the combination observed on the controller): a date D has events when
  D's weekday is ticked **and** the filter passes (`even`: D.day even; `odd`: D.day odd;
  `every_n`: `(days since 1970-01-01) mod N == 1`); one event per armed slot (slot 0 always), each
  ending at start + total runtime; nothing when the program is disabled or the total is 0. Evaluated
  in the controller's local date. Golden-tested against Program 2's real `calendar.json` (all days) and
  against hand-computed cases. Month-boundary even/odd and the every-N anchor are *unverified against
  the real scheduler*; the card says so in a tooltip on those two modes.

Times are localised with a fixed offset built from `settingsVars` `timezone`/`isDST` (not HA's
zone), and even/odd and every-N use the controller's local date. A **Repairs issue** is raised if
that offset differs from HA's current offset.

### 4.2 Write path

All traffic to the controller goes through one `asyncio.Lock`, **including the poll, which is made
sequential**. `async_apply_schedule(program, Schedule, expected=None, dry_run=False)`:
1. refuse if `status.progNumber == program` (that program is running): Save is disabled in the card
   and the service raises;
2. under the lock, GET fresh `programData.json` + `indexVarsDyn.js?program=N` (never
   `coordinator.data`); if `expected` is given and differs → `ScheduleConflict`;
3. `dry_run` returns validation + payload diff and stops;
4. POST; short settle; read back (retry once more, since flash writes can lag); compare **parsed
   `Schedule` objects**, not raw JSON (the junk row differs on every save);
5. update `coordinator.data`, invalidate the calendar cache, notify listeners.

### 4.3 Entities

Kept: `switch.program_N_enabled`, `sensor.program_N_state`, `button.run_program_N_now`.
Added:
- `calendar.irrigation_schedule` (read-only; see §4.5),
- `sensor.next_watering` (`device_class: timestamp`): earliest upcoming event; attributes
  `program`, `will_run` (false when the controller is system-OFF or the rain sensor is wet) and
  `reason`. No per-program next-run sensors.

Not added: per-slot, per-day or per-zone-per-program entities (~60, each rewriting the whole form).

### 4.4 Editing UI

- **Websocket API** (admin only; every command takes `entry_id`): `irrigation_caddy/schedule/get`
  (programs, limits, zone names, preview) and `irrigation_caddy/schedule/set`
  (program, schedule, `expected`, `dry_run`). No separate `validate` command.
- **Card** `custom:irrigation-schedule-card`: a dependency-free ES module in
  `custom_components/irrigation_caddy/www/`, served via `async_register_static_paths` and loaded with
  `frontend.add_extra_js_url` with a `?v=<manifest version>` cache-buster. `manifest.json` gains
  `"dependencies": ["frontend", "http", "websocket_api"]`. It shows: program tabs; enabled toggle;
  a **mode** selector: *Chosen days* (day chips) / *Even dates* / *Odd dates* / *Every N days*. The
  three filter modes tick all seven days when saved: that is the only combination the controller's
  calendar demonstrably handles, and it avoids relying on how days and a filter interact. A program
  already holding a partial day mask plus a filter (set from the controller's own UI) is shown as
  "Advanced: days + filter" and saved back unchanged unless the user picks a mode. Five start rows
  (time input + arm checkbox, slot 1 labelled "always on"); per-zone minute steppers with total;
  validation; a preview from `occurrences()`; **Save / Revert** on a local draft; a conflict banner.
  For a non-admin user it renders a read-only schedule instead of an error.
- **Options flow keeps a built-in editor** as a thin client of `schedule.py` (per program:
  enabled, days, day filter, five times, zone minutes) so the integration is usable without placing
  a card. Zones and Run Now stay as they are.
- The `set_program` service stays, rebuilt on the same write path, with new optional `day_filter`,
  `every_n` and per-slot `armed` fields. Documented: omitted fields keep current values; listed
  zones set, unlisted zones become 0 only when `zone_durations` is given.
- A `panel_custom` (admin-only sidebar page) is a later option, not in 2.0.

### 4.5 Calendar

`calendar.irrigation_schedule` is a read-only `CalendarEntity`. Events come from `occurrences()`
(§4.1) over the already-polled `programData` + per-program `indexVarsDyn` data, so it costs **no
extra controller traffic** and updates the moment a schedule is saved. The controller's
`calendar.json` is *not* used (§2.2); it is kept only as an optional diagnostics cross-check for
all-days programs. Titles `Irrigation · Program 2`; description lists the zones and total.
One-way, controller → HA: arbitrary calendar edits cannot be mapped onto 3 programs × 5 slots, so
there is no create/delete. Events inherit the unverified-scheduler caveat for even/odd and every-N.

**The mirror into another calendar integration (draft-1 §3.5b) is cut.** `calendar.create_event`
has no RRULE; writing into other integrations' entities uses unstable internal APIs; update/delete
support varies (only Local Calendar is full CRUD), so reconciliation would leave orphans. The
read-only entity is "the schedule in the HA calendar". If an external feed is wanted later, serve an
authenticated `.ics` view from the integration.

### 4.6 Tests, diagnostics, release

- pytest: `schedule.py` against golden payloads (including parked slots, even/odd, every-N) and the
  `occurrences()` expander; a fake controller (aiohttp test server speaking the real form/JSON,
  including the "GET /program.htm returns done" trap and a flash-lag read-back) for the write path,
  conflict and running-program refusal.
- A diagnostics platform dumping `programData`, `indexVarsDyn` per program, `settingsVars`,
  `status` and a `calendar.json` sample, with the host/IP redacted.
- Multi-entry correctness: `_get_coordinator` no longer takes "the first entry".
- Release: **1.5.1** first, a small hotfix with exactly two changes confirmed by §7: read the
  existing even/odd state (`indexVarsDyn` `evenOdd`) and re-send `evenodd` on every save so a save no
  longer clears it; and reject program ∉ 1–3. (The "parked times are wiped" fear from draft 2 was
  tested and is false, so it is not part of the hotfix.) Then **2.0.0** with the editor, calendar
  and `next_watering`. 2.0.0 changelog lists new entities and the editor move.

## 5. Questions (answered on Program 3, §7)

1. Text or fields? **Fields** (`stHr/stMin/merid`); text is ignored. v1 is not destructive for times.
2. Does omitting `evenodd` clear the filter? **Yes** (and omitting `everyNDays` clears every-N).
3. Slot 0 at 12:00 am? Stored as 00:00 and listed at midnight by the calendar, so it is armed.
   Real firing not observed.
4. Days vs even/odd vs every-N? Even/odd and every-N are mutually exclusive (even/odd wins on a
   conflicting post). Combination with partial day masks is **unknown**: the calendar generator is
   unreliable for partial masks (§2.2). Every-N anchor per the calendar: `epoch-days mod N == 1`.
5. Overlapping armed starts: queue or drop? Still unknown (informational).

Still untested with water: that the real scheduler matches the calendar for
slot 0 at midnight, every-N anchoring, even/odd across month ends, and partial day masks with a
filter. Settling these needs a real 1-minute run on Program 3 or watching the controller over days.

## 6. Review log (what changed from draft 1)

| Finding | Change |
|---|---|
| Firmware already exposes the expanded schedule | Occurrences come from `calendar.json`, not a hand-written expander (kept only for unsaved previews) |
| Slot 0 can never be disarmed | 4 armable slots; slot 0 "always on"; coordinator guess flagged |
| Payload must mirror the web UI; v1 may be destructive | `build_payload` spec'd; 1.5.1 hotfix gated on a test |
| `mode` enum wrong | `days` + independent `day_filter` |
| Timezone | Fixed offset from `settingsVars`; Repairs issue on mismatch |
| Calendar mirror unsound | Cut; read-only entity only |
| Removing the options-flow editor | Kept as a thin client; card is the primary UI; non-admin degrades |
| Lock scope, poll concurrency, read-back | Poll sequential under the lock; settle+retry; compare parsed schedules |
| Missing behaviours | Running-program refusal, `will_run` flag, `entry_id`, diagnostics |
| Overlap validation, `validate` command, per-program next-run sensors, daily reconcile/Store | Cut |
| Program 3 tests: `calendar.json` wrong for partial day masks | Calendar built from an HA-side `occurrences()` expander; `calendar.json` demoted to a diagnostic |
| Program 3 tests: firmware reads `stHr/stMin/merid`, ignores text | "v1 wipes parked times" fear dropped; payload keeps both for parity |
| Program 3 tests: omitted `evenodd` clears the filter | 1.5.1 hotfix re-sends it; editor modes are exclusive |

## 7. Program 3 test results (run 2026-12-02, approved)

Method: Program 3 (unused) only; one request at a time against the live controller; Program 3 was
**disabled** for every start-time / even-odd test (`/programData.json` shows what the firmware
stored), and was enabled for a few seconds, **all zones at 0 minutes**, only for the `calendar.json`
cases, with start times hours away from the current time. Nothing ran. Restored to its recorded
state in a `finally` block; afterwards Programs 1 and 2 were unchanged (ignoring the
`zoneDuration[9]` junk row) and Program 3 matched its baseline exactly. Scripts are not kept in the repo.

| Test | Posted | Stored / observed |
|---|---|---|
| Q1a | `stHr1=11 stMin1=30 merid1=am`, `startTime1=""`, no `stStat1` | slot 1 = 11:30, not armed |
| Q1b | fields 9:00 pm, text `10:15 am`, `stStat1=1` | slot 1 = **21:00**, armed (text ignored) |
| Q1c | fields blank, text `02:45 pm`, `stStat1=1` | slot 1 = 00:00, armed (text ignored) |
| Q1d | fields 3:20 pm, text blank, `stStat1=1` | slot 1 = 15:20, armed |
| Q2a | `evenodd=1` | `evenOdd` 1 (even), in use |
| Q2b | same post without `evenodd` | `evenOdd` 2 (off): **omission clears it** |
| Q2c | `evenodd=0`, then omitted | odd, then off |
| Q2d | `evenodd=1` + `everyNDays=3` | even in use, every-N **0** (even/odd wins) |
| R6 | `everyNDays=3`, then omitted | 3, then **0** (omission clears it) |
| Q3 | slot 0 = 12:00 am, all days, enabled | occurrences at 00:00 daily |
| Q5 | slots 05:00 (slot 0), 06:00 armed, 07:00 unarmed, 08:00 armed | 3 events a day: the unarmed slot is excluded |
| R4 / R4b | all days, every 1 / every 2 | daily / 2, 4, 6 ... (Dec); `epoch-days mod N == 1` |
| R2 | all days, every 3 | Dec 4, 7, 10, 13, 16 |
| R5 / R5b | all days, even / odd | even dates / odd dates |
| W-series | one weekday ticked, today = Wed | only Wed returns anything (today); other single days: **nothing** |
| W-series | `Wed+Thu+Fri+Sat`, today = Wed | Dec 2 to 5, then nothing: the generator stops at the first unselected day |
| W-series | all days but Wed, today = Wed | **nothing** |
| R1 / R3 | Mon+Wed; no days + every 3 | today only; nothing |
| Q4b/c | even or odd with no days | nothing |

Reading the W-series: `calendar.json` only emits a streak of consecutive selected days starting
today. That cannot be how a real scheduler works (Program 1's Wed/Fri/Sat would never run), so it
is a calendar-generator bug, and every "partial mask" row above is evidence about the calendar,
not about when the controller waters.

### Not tested and why

- A real fire of Program 3 (slot 0 at midnight, every-N anchor, even/odd across a month boundary,
  partial mask + filter): needs watering a zone for at least a minute. It was excluded from the
  approved plan; ask first.
- Whether `useMaster=1` cycles the master valve on a zero-duration run: no run was started.
