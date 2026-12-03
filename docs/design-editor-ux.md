# Schedule editor UX — design (draft 2)

Status: revised after an independent review (Opus). Stage 1 shipped in 1.6.0 and the card (stage 2) in 1.7.0; the calendar entity and next-watering sensor (stage 3) in 1.8.0. Extends
`design-schedule-v2.md` (the write path, `schedule.py`, firmware findings in §2 and §7 there still
apply and are not repeated). Review changes are listed in §8.

## 1. Problem

The dashboard's "Edit schedule" button runs a script whose form is **blank**: only the fields the user
fills in change. The user cannot see the current schedule while editing, so cannot see what they are
changing. Requirement: a **prefilled** editor opened from the dashboard that shows current values,
lets the user change them, shows what will change before saving, writes atomically, and works for the
household's non-admin users too.

## 2. What other integrations do (research 2026-12-02; V = read in source/docs, R = recalled)

| Pattern | Examples | Takeaway |
|---|---|---|
| Core `schedule` helper | HA core | V: weekly `{from,to}` on/off blocks, FullCalendar editor in Settings → Helpers, not extendable by custom integrations, cannot hold per-zone minutes or multiple starts. **Not usable.** |
| Component + separate card | nielsfaber scheduler | V: `switch.schedule_*` entities, `scheduler/*` websocket commands (not admin-gated), card in a separate repo, inline editor, admits it is awkward on narrow screens. |
| Irrigation integrations | Irrigation Unlimited, OpenSprinkler, Irrigation v5, Smart Irrigation | V/R: none offers a rich prefilled editor for the controller's own programs (YAML, non-persistent service, toggles, multi-step config flow). |
| On-device schedule editors | MOES TRV schedule card, weekly_scheduler | V: *device value exposed → card reads and **prefills** → edit in dialog/panel → write the whole object back.* weekly_scheduler added an explicit **edit mode** after accidental mobile edits. |
| Options flow | many | V: HA renders it (native a11y/mobile); prefill via `add_suggested_values_to_schema`; sections can't nest. It *is* a native prefilled dialog, but a dashboard cannot link straight into it (UNVERIFIED). |
| `ha-*` components in custom cards | — | V: HA "does not officially support or encourage" it (2026.4 blog); 2026.8 is softer ("internal APIs may change"); `ha-textfield` → `ha-input`. **Risky.** `ha-card` is used by the official custom-card example (safe). |
| Integration-bundled cards | alarmo-card etc. | The forum report of breakage around 2026.8 was resolved by the poster moving YAML resources into the UI: **weak evidence against bundling.** The real risk is calling `customElements.define` before the frontend is ready. |
| Native prefilled dialog for custom data | — | None found in 2026.10. |

## 3. Decision: editing permissions

Today `irrigation_caddy.set_program` has **no admin check**, and the dashboard script runs for any user,
so household members who are not HA admins can already edit schedules. An admin-only websocket API
would be a regression and, because the service is ungated, would protect nothing.

**Proposal (needs the user's decision):** any authenticated HA user may view and edit schedules,
consistently across the card, websocket API and service. Add one config option, **"Only administrators
can edit schedules"** (default off), enforced in all three. When on, non-admins get the read view.

## 4. Editor rules (apply to the card, the options flow and the service)

1. **Slot 0 is always on.** The firmware has no arm bit for it (v2 §2.1), and a slot 0 stored as
   `00:00` is listed at midnight (v2 §7, Q3). Editors show it as "Start 1 (always on)", **refuse to
   leave it blank on an enabled program**, and never save the "off" sentinel `00:00` as a placeholder.
   The coordinator's read-side normalisation (`isOn = hr or min`) is fixed to treat slot 0 as always on.
2. **Parked slots are shown and preserved.** All five slots are displayed with their arm state
   (slots 2–5 get an arm checkbox); a disarmed slot keeps its time on save.
3. **Day mode** selector (Chosen days / Even dates / Odd dates / Every N days) with the "Advanced: days +
   filter" pass-through, exactly as v2 §4.4, so a schedule set from the controller is never silently
   rewritten.
4. **Zones:** show the zones the user has enabled; **echo hidden zones unchanged** on save.
5. **Running program:** Save is disabled and the service raises while that program is running.
6. **Data is fresh:** entering edit mode does a locked read from the controller (not the 30 s poll).

## 5. Proposal

Staged so each stage is shippable and fixes something real:

1. **1.6.0, backend and safety (no new frontend):** `schedule.py`; the locked write path with
   read-back and `expected`/conflict (v2 §4.1–4.2); fix the **options flow** (it currently arms a
   midnight run if slot 0 is blanked, drops parked slots, never shows day filters, and reads stale
   data) as a thin client of `schedule.py` with all five slots, arm checkboxes and the day mode; fix
   the **service** (padding unarmed slots with `00:00` can arm slot 0; unlisted zones become 0 which
   wipes hidden zones); add a read-only `schedule` attribute on `sensor.program_N_state` (parsed
   `Schedule`, `next_run`, `will_run`) listed in `_unrecorded_attributes`. Skip cosmetic options-flow
   polish. **Keep the script tile until the card ships** (it is the only non-admin path); until then its
   known caveats stand: it drops parked start times and zeroes zones 6–9 whenever any zone is filled.
2. **2.0.0, the card** `custom:irrigation-schedule-card`, **plain native inputs** with HA theme
   variables and `ha-card`; no other `ha-*`. Read view from `hass.states` (the `schedule` attribute, so
   all open dashboards update through the normal state push; no websocket subscription).
   - Read view: days chips, start times with arm state, zones with minutes, total, next run, and
     `will_run` (system off / rain); next-run text carries the v2 §5 caveat for even/odd, every-N and
     partial day masks. One **Edit** button.
   - Edit mode (explicit): fresh `irrigation_caddy/schedule/get`; every field prefilled; changed fields
     show "was 15:00" as text (not colour alone); an **inline diff summary** above Save lists the
     changes in words; an extra confirm only for risky changes (disabling a program, a slot at 00:00,
     any zone changing by 20 minutes or more). Revert discards. Inputs are not re-rendered while the
     user is editing, even if `hass` updates.
   - Phones: single column; `<input type=time>` for times (follows the device locale, noted); number
     fields use `inputmode=numeric` with +/- buttons and 44 px targets because iOS lacks steppers; labels
     on every input; `aria-live` for save status.
3. **Calendar and next-watering sensor** follow v2 §4.3 and §4.5.

**Not doing:** panel_custom, weekly grid, drag editing, per-field entities, the core `schedule` helper,
a websocket subscription, a navigate-to-settings tile (non-admins cannot use it).

## 6. Websocket API (any authenticated user unless the option in §3 is on)

- `irrigation_caddy/schedule/get {entry_id, program}` → fresh `{schedule, snapshot, limits, zones}`
  read under the controller lock.
- `irrigation_caddy/schedule/set {entry_id, program, schedule, expected, dry_run}` → `{schedule,
  state}` where `state` is `confirmed` or `saved_unconfirmed` (POST ok, read-back failed because the
  controller is busy: the card keeps re-checking and says so, it does **not** show a failure and invite
  a retry), or an error: `conflict` (with the live schedule), `running`, `validation` (field-level),
  `unreachable`, `forbidden`.
- **Idempotent:** if the live schedule already equals the requested one, return success even when
  `expected` is stale (a double tap or a retry after a lost response is not a conflict).
- The card shows progress and a timeout while the call waits behind the controller lock. On websocket
  reconnect (phone app resumed) or `visibilitychange` it re-reads and shows the stored schedule.

## 7. Packaging

Ship the card in `custom_components/irrigation_caddy/www/`, serve via `async_register_static_paths`
and load via `frontend.add_extra_js_url(?v=<version>)`, **registered once in `async_setup`**, not per
config entry; add `frontend` and `http` to the manifest dependencies (currently empty; exact 2026.10
signatures UNVERIFIED, so confirm against core before coding). The module guards `if
(!customElements.get("irrigation-schedule-card"))` so a manual Lovelace resource that also loads it
does not throw "already defined"; manual registration is the documented fallback. The card renders a
visible "failed to load" notice instead of failing silently. Test in the companion app (cache
staleness: the `?v=` buster and a version-mismatch toast).

## 8. Review log (Opus, 2026-12-02)

| Finding | Verified | Change |
|---|---|---|
| Options flow can arm a midnight run (blank slot 0 saved as 00:00; read side shows "off") | Yes: `config_flow.py` `_collect_start_times`, `coordinator.py` slot-0 normalisation, `__init__.py` padding | §4 rule 1; fixed in 1.6.0 for flow and service |
| "Already prefilled" is false for parked slots; day filters never shown; stale data | Yes: `config_flow.py` prefills only `isOn` slots; saving writes 00:00 to the rest | §4 rules 2, 3, 6; options flow rebuilt as thin client |
| Admin-only API regresses household users; gating the websocket alone protects nothing | Yes: service has no admin check; scripts are non-admin-callable | §3 decision; consistent gating via one option |
| v2 §4.4 behaviours dropped from draft 1 | Yes | §4 copies them in |
| Read path | Review suggestion | Entity attributes instead of subscription/`read_only` |
| Save-outcome states, idempotency, reconnect, lock queueing | Review (UNVERIFIED partial-POST behaviour) | §6 |
| Phones/accessibility | Review | §5 stage 2 |
| Bundling: register once, guard `define`, manifest deps; forum thread resolved | Partly (forum), rest UNVERIFIED | §7, §2 re-tagged |
| Version numbers | 1.5.1 shipped (manifest) | 1.6.0 then 2.0.0 |
| Cosmetic options-flow polish | Review | Cut |

## 9. Open questions

1. Admin option default (§3): off, i.e. any household user can edit? (user decision)
2. Does an HA POST to `/program.htm` race with an edit in progress in the controller's own web UI
   (its "selected program" server state)? Untested; the `expected` check narrows but does not close it.
3. Exact 2026.10 `add_extra_js_url` / `StaticPathConfig` signatures and whether first-load works from
   `async_setup` on that version.
