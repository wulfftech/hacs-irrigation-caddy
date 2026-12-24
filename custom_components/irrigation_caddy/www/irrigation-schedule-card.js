/*
 * Irrigation Caddy schedule card.
 *
 *   type: custom:irrigation-schedule-card
 *   program: 1            # 1, 2 or 3
 *   title: Program 1      # optional
 *   entity: sensor.programs_program_1_state   # optional, this is the default
 *
 * Shows a program's schedule read-only (from the sensor's `schedule` attribute); the Edit button
 * loads a fresh, prefilled copy from the integration (irrigation_caddy/schedule/get), shows what
 * will change, and saves it as one atomic write (irrigation_caddy/schedule/set).
 *
 * Plain DOM and native inputs only: no Home Assistant frontend components other than ha-card, so
 * it does not depend on internals that change between releases.
 */
(() => {
  if (customElements.get("irrigation-schedule-card")) return;

  const DAYS = [
    ["mon", "Mon"], ["tue", "Tue"], ["wed", "Wed"], ["thu", "Thu"],
    ["fri", "Fri"], ["sat", "Sat"], ["sun", "Sun"],
  ];
  const MODES = {
    days: "Chosen days",
    even: "Every even date",
    odd: "Every odd date",
    every_n: "Every N days",
    keep: "Keep as set on the controller",
  };
  const MON = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"];
  const DOW = ["Sun", "Mon", "Tue", "Wed", "Thu", "Fri", "Sat"];
  const REASONS = {
    disabled: "This program is switched off.",
    system_off: "The controller is switched off, so nothing will run.",
    rain_sensor: "The rain sensor is wet, so scheduled runs are skipped.",
    nothing_scheduled: "Nothing is scheduled: check the days and zone times.",
    rain_delay: "A rain delay is active.",
    restore_failed: "A rain delay ended but the controller could not be switched back on. Check the controller.",
    unknown: "Waiting for the controller to report this program.",
  };
  const BIG_ZONE_CHANGE = 20; // minutes: a change this large asks for a second confirmation
  let uid = 0;

  const esc = (s) =>
    String(s).replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
  const same = (a, b) => JSON.stringify(a) === JSON.stringify(b);

  // "2026-12-03T07:00:00+08:00" -> "Thu 3 Dec, 07:00" using the controller's own wall clock.
  function formatRun(iso) {
    const m = /^(\d{4})-(\d{2})-(\d{2})T(\d{2}):(\d{2})/.exec(iso || "");
    if (!m) return "";
    const d = new Date(Date.UTC(+m[1], +m[2] - 1, +m[3]));
    return `${DOW[d.getUTCDay()]} ${+m[3]} ${MON[+m[2] - 1]}, ${m[4]}:${m[5]}`;
  }

  // --- draft <-> schedule -------------------------------------------------------------------

  // A date filter on only some days: the card can keep that but not rebuild it (schedule.is_advanced).
  const isAdvanced = (schedule) => schedule.day_filter !== "none" && schedule.days.length !== DAYS.length;

  // The editable form as a flat map, so changes can be compared and re-applied field by field.
  function toFlat(schedule, advanced) {
    const f = {
      enabled: !!schedule.enabled,
      day_mode: advanced ? "keep" : schedule.day_filter === "none" ? "days" : schedule.day_filter,
      days: [...schedule.days],
      every_n: schedule.every_n || 2,
    };
    schedule.slots.forEach((s, i) => {
      const used = i === 0 || s.armed || s.time !== "00:00";
      f[`t${i}`] = used ? s.time : "";
      if (i > 0) f[`a${i}`] = used ? !!s.armed : true;
    });
    schedule.durations.forEach((m, i) => { f[`z${i + 1}`] = m; });
    return f;
  }

  // The schedule JSON the draft stands for, merged onto the loaded one (hidden zones, "keep" mode).
  function toSchedule(flat, loaded) {
    const s = { enabled: flat.enabled, days: loaded.days, day_filter: loaded.day_filter, every_n: loaded.every_n };
    if (flat.day_mode === "days") {
      s.days = DAYS.map((d) => d[0]).filter((d) => flat.days.includes(d));
      s.day_filter = "none"; s.every_n = 0;
    } else if (flat.day_mode !== "keep") {
      s.days = DAYS.map((d) => d[0]);
      s.day_filter = flat.day_mode;
      s.every_n = flat.day_mode === "every_n" ? Math.max(1, Math.min(30, parseInt(flat.every_n, 10) || 2)) : 0;
    }
    s.slots = loaded.slots.map((_, i) => {
      if (i === 0) return { time: flat.t0 || "00:00", armed: true };
      return flat[`t${i}`] ? { time: flat[`t${i}`], armed: !!flat[`a${i}`] } : { time: "00:00", armed: false };
    });
    s.durations = loaded.durations.map((_, i) => {
      const v = parseInt(flat[`z${i + 1}`], 10);
      return Number.isFinite(v) ? v : loaded.durations[i];
    });
    return s;
  }

  const slotText = (s) => `${s.time}${s.armed ? "" : " (off)"}`;

  function describeChanges(a, b, zones) {
    const out = [];
    const name = (i) => (zones[i] && zones[i].name) || `Zone ${i + 1}`;
    if (a.enabled !== b.enabled) out.push(b.enabled ? "Switch the program on" : "Switch the program off");
    if (!same(a.days, b.days)) out.push(`Days: ${DAYS.filter((d) => b.days.includes(d[0])).map((d) => d[1]).join(" ") || "none"}`);
    if (a.day_filter !== b.day_filter || a.every_n !== b.every_n) {
      const f = { none: "no date filter", even: "even dates", odd: "odd dates", every_n: `every ${b.every_n} days` }[b.day_filter];
      out.push(`Date filter: ${f}`);
    }
    a.slots.forEach((s, i) => {
      if (!same(s, b.slots[i])) out.push(`Start ${i + 1}: ${slotText(s)} → ${slotText(b.slots[i])}`);
    });
    a.durations.forEach((m, i) => {
      if (m !== b.durations[i]) out.push(`${name(i)}: ${m} → ${b.durations[i]} min`);
    });
    return out;
  }

  function risks(a, b, zones) {
    const out = [];
    const name = (i) => (zones[i] && zones[i].name) || `Zone ${i + 1}`;
    if (a.enabled && !b.enabled) out.push("This switches the program off.");
    b.slots.forEach((s, i) => {
      if (s.armed && s.time === "00:00" && !same(s, a.slots[i])) out.push(`Start ${i + 1} is midnight (00:00).`);
    });
    a.durations.forEach((m, i) => {
      if (Math.abs(b.durations[i] - m) >= BIG_ZONE_CHANGE) out.push(`${name(i)} changes by ${Math.abs(b.durations[i] - m)} minutes.`);
    });
    return out;
  }

  function problems(flat) {
    const out = [];
    if (!flat.t0) out.push("Start 1 needs a time: the controller cannot turn that slot off.");
    if (flat.day_mode === "days" && flat.enabled && !flat.days.length) out.push("Pick at least one day.");
    return out;
  }

  // --- the card ----------------------------------------------------------------------------

  const STYLE = `
    :host { display: block; }
    [hidden] { display: none !important; }
    ha-card { padding: 16px; }
    h2 { margin: 0; font-size: 1.15rem; font-weight: 500; }
    .head { display: flex; align-items: center; justify-content: space-between; gap: 8px; flex-wrap: wrap; }
    .pill { border-radius: 12px; padding: 2px 10px; font-size: .8rem; background: var(--divider-color, #ddd); color: var(--primary-text-color); }
    .pill.on { background: var(--success-color, #2e7d32); color: #fff; }
    .pill.run { background: var(--info-color, #1565c0); color: #fff; }
    .muted { color: var(--secondary-text-color); font-size: .85rem; }
    .row { margin-top: 12px; }
    .label { font-size: .8rem; color: var(--secondary-text-color); margin-bottom: 4px; }
    .chips { display: flex; flex-wrap: wrap; gap: 6px; }
    .chip { border: 1px solid var(--divider-color, #ccc); border-radius: 14px; padding: 3px 10px; font-size: .9rem; }
    .chip.on { background: var(--primary-color); color: var(--text-primary-color, #fff); border-color: var(--primary-color); }
    .chip.off { opacity: .55; }
    .banner { margin-top: 12px; padding: 8px 12px; border-radius: 8px; border: 1px solid var(--warning-color, #e65100); font-size: .9rem; }
    .banner.error { border-color: var(--error-color, #c62828); }
    .banner.ok { border-color: var(--success-color, #2e7d32); }
    button { font: inherit; min-height: 44px; min-width: 44px; padding: 0 16px; border-radius: 8px; cursor: pointer;
             border: 1px solid var(--divider-color, #ccc); background: var(--card-background-color, #fff); color: var(--primary-text-color); }
    button.primary { background: var(--primary-color); color: var(--text-primary-color, #fff); border-color: var(--primary-color); }
    button:disabled { opacity: .5; cursor: default; }
    button.day { min-width: 52px; }
    button.day[aria-pressed="true"] { background: var(--primary-color); color: var(--text-primary-color, #fff); border-color: var(--primary-color); }
    .actions { display: flex; gap: 8px; margin-top: 16px; flex-wrap: wrap; }
    input[type=time], input[type=number], select { font: inherit; min-height: 44px; box-sizing: border-box; padding: 0 8px; border-radius: 8px;
             border: 1px solid var(--divider-color, #ccc); background: var(--card-background-color, #fff); color: var(--primary-text-color); }
    input[type=number] { width: 72px; text-align: center; }
    input[type=checkbox] { width: 24px; height: 24px; }
    .field { display: flex; align-items: center; gap: 8px; margin: 6px 0; flex-wrap: wrap; }
    .field > label.name { min-width: 130px; }
    .changed input, .changed select { border-color: var(--warning-color, #e65100); border-width: 2px; }
    .was { font-size: .8rem; color: var(--warning-color, #e65100); }
    fieldset { border: 1px solid var(--divider-color, #ccc); border-radius: 8px; margin: 14px 0 0; padding: 8px 12px 12px; }
    legend { padding: 0 6px; color: var(--secondary-text-color); font-size: .85rem; }
    .diff { margin: 12px 0 0; padding: 8px 12px; border-radius: 8px; background: var(--secondary-background-color, #f3f3f3); font-size: .9rem; }
    .diff ul { margin: 4px 0 0; padding-left: 18px; }
    @media (max-width: 480px) { .field > label.name { min-width: 100%; } }
  `;

  class IrrigationScheduleCard extends HTMLElement {
    constructor() {
      super();
      this._uid = `isc${++uid}`;
      this._mode = "read"; // read | loading | edit | saving
      this._msg = null;
      this._sig = "";
      this._confirm = false;
      this.attachShadow({ mode: "open" });
    }

    setConfig(config) {
      const n = Number(config && config.program);
      if (![1, 2, 3].includes(n)) throw new Error("irrigation-schedule-card: program must be 1, 2 or 3");
      this._config = { ...config, program: n };
      this._entity = config.entity || `sensor.programs_program_${n}_state`;
      this._render();
    }

    set hass(hass) {
      this._hass = hass;
      if (this._mode !== "read") return; // never redraw under someone who is editing
      const st = hass.states[this._entity];
      const sig = st ? st.state + JSON.stringify(st.attributes.schedule || null) : "";
      if (sig !== this._sig) { this._sig = sig; this._render(); }
    }

    getCardSize() { return this._mode === "edit" ? 12 : 5; }
    static getStubConfig() { return { program: 1 }; }

    get _title() { return this._config.title || `Program ${this._config.program}`; }

    // The controller the card's entity belongs to, so that two controllers are not confused.
    // Empty when it can't be told: the integration then refuses if there is more than one.
    get _target() {
      const entity = this._hass.entities && this._hass.entities[this._entity];
      const device = entity && entity.platform === "irrigation_caddy" && this._hass.devices && this._hass.devices[entity.device_id];
      const id = device && (device.primary_config_entry || (device.config_entries || [])[0]);
      return id ? { entry_id: id } : {};
    }

    // ---- rendering ----
    _render() {
      if (!this._config) return;
      const root = this.shadowRoot;
      root.innerHTML = `<style>${STYLE}</style><ha-card>${this._mode === "read" || this._mode === "loading" ? this._readHtml() : this._editHtml()}</ha-card>`;
      this._bind();
      if (this._mode === "edit" || this._mode === "saving") this._refreshDerived();
    }

    _banner() {
      if (!this._msg) return `<div class="banner" hidden aria-live="polite"></div>`;
      return `<div class="banner ${this._msg.kind || ""}" role="status" aria-live="polite">${esc(this._msg.text)}</div>`;
    }

    _readHtml() {
      if (!this._hass) return `<div class="head"><h2>${esc(this._title)}</h2></div><p class="muted">Loading…</p>`;
      const st = this._hass.states[this._entity];
      const v = st && st.attributes && st.attributes.schedule;
      if (!st) return `<div class="head"><h2>${esc(this._title)}</h2></div><p class="muted">Entity ${esc(this._entity)} was not found.</p>${this._banner()}`;
      if (!v) return `<div class="head"><h2>${esc(this._title)}</h2></div><p class="muted">Waiting for the controller to report this program.</p>${this._banner()}`;
      const running = st.state === "running";
      const pill = running ? `<span class="pill run">Running</span>`
        : v.enabled ? `<span class="pill on">Enabled</span>` : `<span class="pill">Disabled</span>`;
      const reason = !v.will_run && REASONS[v.reason] && v.reason !== "disabled" ? `<div class="banner">${esc(REASONS[v.reason])}</div>` : "";
      const next = v.next_run ? `<div class="row"><span class="label">Next run</span><div>${esc(formatRun(v.next_run))}</div></div>` : "";
      const delayed = v.rain_delay_until
        ? `<div class="banner">Rain delay until ${esc(formatRun(v.rain_delay_until))}: runs before then are skipped.</div>` : "";
      const filter = { even: "every even date", odd: "every odd date", every_n: `every ${v.every_n} days` }[v.day_filter];
      const days = DAYS.map(([k, l]) => `<span class="chip ${v.days.includes(k) ? "on" : "off"}">${l}</span>`).join("");
      const starts = v.slots.filter((s, i) => s.armed || s.time !== "00:00" || i === 0)
        .map((s, i) => `<span class="chip ${s.armed ? "on" : "off"}">${esc(s.time)}${s.always_on ? "" : s.armed ? "" : " · off"}</span>`).join("");
      const zones = v.zones.filter((z) => z.minutes > 0)
        .map((z) => `<div>${esc(z.name)} <span class="muted">${z.minutes} min</span></div>`).join("") || `<span class="muted">No zones</span>`;
      const caveat = v.advanced || (v.day_filter && v.day_filter !== "none")
        ? `<p class="muted">Next run follows the controller's calendar rules for date filters and has not been checked against its scheduler.</p>` : "";
      return `
        <div class="head"><h2>${esc(this._title)}</h2>${pill}</div>
        ${delayed}${reason}${next}
        <div class="row"><span class="label">Days${filter ? ` · ${esc(filter)}` : ""}</span><div class="chips">${days}</div></div>
        <div class="row"><span class="label">Start times</span><div class="chips">${starts}</div></div>
        <div class="row"><span class="label">Zones · ${v.total_minutes} min in total</span>${zones}</div>
        ${caveat}${this._banner()}
        <div class="actions"><button class="primary" data-act="edit" ${this._mode === "loading" ? "disabled" : ""}>${this._mode === "loading" ? "Loading…" : "Edit schedule"}</button></div>`;
    }

    _editHtml() {
      const id = (k) => `${this._uid}-${k}`;
      const saving = this._mode === "saving";
      const d = this._draft;
      const meta = this._meta;
      const modes = ["days", "even", "odd", "every_n", ...(meta.view && meta.view.advanced ? ["keep"] : [])];
      const dayBtns = DAYS.map(([k, l]) => `<button type="button" class="day" data-day="${k}" aria-pressed="${d.days.includes(k)}" ${saving ? "disabled" : ""}>${l}</button>`).join("");
      const slotRows = [0, 1, 2, 3, 4].map((i) => {
        const label = i === 0 ? "Start 1 (always on)" : `Start ${i + 1}`;
        const arm = i === 0 ? "" : `<label><input type="checkbox" data-arm="${i}" ${d[`a${i}`] ? "checked" : ""} ${saving ? "disabled" : ""}> active</label>
          <button type="button" data-clear="${i}" aria-label="Clear start ${i + 1}" ${saving ? "disabled" : ""}>Clear</button>`;
        return `<div class="field" data-field="t${i}"><label class="name" for="${id(`t${i}`)}">${label}</label>
          <input type="time" step="60" id="${id(`t${i}`)}" data-time="${i}" value="${esc(d[`t${i}`] || "")}" ${saving ? "disabled" : ""}>${arm}
          <span class="was" data-was="t${i}"></span></div>`;
      }).join("");
      const max = meta.limits.max_zone_minutes;
      const zoneRows = meta.zones.filter((z) => z.shown).map((z) => `
        <div class="field" data-field="z${z.zone}"><label class="name" for="${id(`z${z.zone}`)}">${esc(z.name)}</label>
          <button type="button" data-step="${z.zone}" data-by="-1" aria-label="Less ${esc(z.name)}" ${saving ? "disabled" : ""}>−</button>
          <input type="number" inputmode="numeric" min="0" max="${max}" id="${id(`z${z.zone}`)}" data-zone="${z.zone}" value="${d[`z${z.zone}`]}" ${saving ? "disabled" : ""}>
          <button type="button" data-step="${z.zone}" data-by="1" aria-label="More ${esc(z.name)}" ${saving ? "disabled" : ""}>+</button>
          <span class="muted">min</span><span class="was" data-was="z${z.zone}"></span></div>`).join("");
      return `
        <div class="head"><h2>${esc(this._title)}</h2><span class="muted">Editing</span></div>
        ${this._banner()}
        <div class="field" data-field="enabled"><label class="name" for="${id("en")}">Schedule</label>
          <label><input type="checkbox" id="${id("en")}" data-enabled ${d.enabled ? "checked" : ""} ${saving ? "disabled" : ""}> enabled</label>
          <span class="was" data-was="enabled"></span></div>
        <fieldset><legend>Days</legend>
          <div class="field" data-field="day_mode"><label class="name" for="${id("mode")}">Run on</label>
            <select id="${id("mode")}" data-mode ${saving ? "disabled" : ""}>${modes.map((m) => `<option value="${m}" ${d.day_mode === m ? "selected" : ""}>${MODES[m]}</option>`).join("")}</select>
            <span class="was" data-was="day_mode"></span></div>
          <div class="chips" data-days ${d.day_mode === "days" ? "" : "hidden"}>${dayBtns}</div>
          <div class="field" data-everyn ${d.day_mode === "every_n" ? "" : "hidden"}><label class="name" for="${id("n")}">Every</label>
            <input type="number" inputmode="numeric" min="1" max="${meta.limits.max_every_n}" id="${id("n")}" data-n value="${d.every_n}" ${saving ? "disabled" : ""}><span class="muted">days</span></div>
          <p class="muted" data-modenote>${d.day_mode === "days" || d.day_mode === "keep" ? "" : "Every even, odd or N-day schedule waters on all seven days."}</p>
        </fieldset>
        <fieldset><legend>Start times</legend>${slotRows}
          <p class="muted">Untick “active” to keep a time without using it. Start 1 can’t be switched off: switch the whole program off instead.</p></fieldset>
        <fieldset><legend>Zone run times (minutes, up to ${max})</legend>${zoneRows}</fieldset>
        <div class="diff" data-diff aria-live="polite"></div>
        <div class="actions">
          <button class="primary" data-act="save" ${saving ? "disabled" : ""}>${saving ? "Saving…" : "Save"}</button>
          <button data-act="cancel" ${saving ? "disabled" : ""}>Cancel</button>
        </div>`;
    }

    // ---- events ----
    _bind() {
      const q = (s) => this.shadowRoot.querySelector(s);
      const qa = (s) => [...this.shadowRoot.querySelectorAll(s)];
      const edit = q('[data-act="edit"]');
      if (edit) edit.onclick = () => this._startEdit();
      if (this._mode !== "edit") return;
      q('[data-act="cancel"]').onclick = () => this._leave(null);
      q('[data-act="save"]').onclick = () => this._save();
      q("[data-enabled]").onchange = (e) => this._set({ enabled: e.target.checked });
      q("[data-mode]").onchange = (e) => {
        this._set({ day_mode: e.target.value });
        q("[data-days]").hidden = e.target.value !== "days";
        q("[data-everyn]").hidden = e.target.value !== "every_n";
        q("[data-modenote]").textContent = ["days", "keep"].includes(e.target.value) ? "" : "Every even, odd or N-day schedule waters on all seven days.";
      };
      const n = q("[data-n]");
      if (n) n.oninput = (e) => this._set({ every_n: e.target.value });
      qa("[data-day]").forEach((b) => {
        b.onclick = () => {
          const k = b.dataset.day;
          const days = this._draft.days.includes(k) ? this._draft.days.filter((x) => x !== k) : [...this._draft.days, k];
          b.setAttribute("aria-pressed", String(days.includes(k)));
          this._set({ days });
        };
      });
      qa("[data-time]").forEach((i) => { i.oninput = () => this._set({ [`t${i.dataset.time}`]: i.value }); });
      qa("[data-arm]").forEach((c) => { c.onchange = () => this._set({ [`a${c.dataset.arm}`]: c.checked }); });
      qa("[data-clear]").forEach((b) => {
        b.onclick = () => {
          const i = b.dataset.clear;
          q(`[data-time="${i}"]`).value = "";
          this._set({ [`t${i}`]: "" });
        };
      });
      qa("[data-zone]").forEach((i) => { i.oninput = () => this._set({ [`z${i.dataset.zone}`]: i.value }); });
      qa("[data-step]").forEach((b) => {
        b.onclick = () => {
          const z = b.dataset.step;
          const input = q(`[data-zone="${z}"]`);
          const next = Math.max(0, Math.min(this._meta.limits.max_zone_minutes, (parseInt(input.value, 10) || 0) + Number(b.dataset.by)));
          input.value = next;
          this._set({ [`z${z}`]: next });
        };
      });
    }

    _set(patch) {
      Object.assign(this._draft, patch);
      this._confirm = false;
      this._refreshDerived();
    }

    // The diff box, the "was ..." notes and the Save button follow the draft without a redraw.
    _refreshDerived() {
      const root = this.shadowRoot;
      const loaded = this._loaded;
      const built = toSchedule(this._draft, loaded);
      const zones = this._meta.zones;
      const changes = describeChanges(loaded, built, zones);
      const probs = problems(this._draft);
      const base = this._base;
      const diff = root.querySelector("[data-diff]");
      if (diff) {
        diff.innerHTML = probs.length
          ? `<strong>Fix before saving</strong><ul>${probs.map((p) => `<li>${esc(p)}</li>`).join("")}</ul>`
          : changes.length
            ? `<strong>This will change</strong><ul>${changes.map((c) => `<li>${esc(c)}</li>`).join("")}</ul>`
            : `<span class="muted">No changes yet.</span>`;
        const risky = risks(loaded, built, zones);
        if (this._confirm && risky.length && !probs.length) {
          diff.insertAdjacentHTML("beforeend", `<p><strong>Check:</strong> ${risky.map(esc).join(" ")}</p>`);
        }
      }
      const wasText = {
        enabled: () => (loaded.enabled ? "was on" : "was off"),
        day_mode: () => `was ${MODES[base.day_mode].toLowerCase()}`,
      };
      root.querySelectorAll("[data-field]").forEach((row) => {
        const k = row.dataset.field;
        let changed = !same(this._draft[k], base[k]);
        if (k.startsWith("z")) changed = Number(this._draft[k]) !== Number(base[k]);
        if (/^t[1-4]$/.test(k)) changed = changed || this._draft[`a${k[1]}`] !== base[`a${k[1]}`];
        row.classList.toggle("changed", changed);
        const was = row.querySelector("[data-was]");
        if (was) {
          const text = wasText[k] ? wasText[k]()
            : k.startsWith("t") ? `was ${base[k] || "empty"}${k !== "t0" && base[k] && !base[`a${k[1]}`] ? " (off)" : ""}`
              : `was ${base[k]} min`;
          was.textContent = changed ? text : "";
        }
      });
      const save = root.querySelector('[data-act="save"]');
      if (save && this._mode === "edit") {
        const risky = risks(loaded, built, zones);
        save.disabled = probs.length > 0 || changes.length === 0;
        save.textContent = this._confirm && risky.length ? "Confirm and save" : "Save";
      }
    }

    // ---- actions ----
    async _startEdit() {
      this._mode = "loading"; this._msg = null; this._render();
      try {
        const res = await this._hass.callWS({ type: "irrigation_caddy/schedule/get", program: this._config.program, ...this._target });
        if (!res.ok) throw new Error(res.message || res.error);
        if (!res.can_edit) { this._leave({ kind: "error", text: "Only administrators can edit irrigation schedules." }); return; }
        this._meta = res;
        this._loaded = res.schedule;
        this._base = toFlat(res.schedule, !!(res.view && res.view.advanced));
        this._draft = JSON.parse(JSON.stringify(this._base));
        this._mode = res.running ? "read" : "edit";
        this._msg = res.running ? { kind: "error", text: "This program is running right now. Try again when it has finished." } : null;
        this._confirm = false;
        this._render();
      } catch (err) {
        this._leave({ kind: "error", text: `Could not load the schedule: ${err.message || err}` });
      }
    }

    _leave(msg) {
      this._mode = "read"; this._msg = msg; this._confirm = false;
      const st = this._hass && this._hass.states[this._entity];
      this._sig = st ? st.state + JSON.stringify(st.attributes.schedule || null) : "";
      this._render();
    }

    async _save() {
      const loaded = this._loaded;
      const built = toSchedule(this._draft, loaded);
      const risky = risks(loaded, built, this._meta.zones);
      if (risky.length && !this._confirm) {
        this._confirm = true; // the second click is the confirmation
        this._refreshDerived();
        return;
      }
      this._mode = "saving"; this._msg = null; this._render();
      let res;
      try {
        res = await this._hass.callWS({
          type: "irrigation_caddy/schedule/set", program: this._config.program, schedule: built, expected: loaded,
          entry_id: this._meta.entry_id, // save to the controller that was read
        });
      } catch (err) {
        // The connection may have dropped after the controller already stored it: look before retrying.
        this._mode = "edit";
        this._msg = { kind: "error", text: `The connection dropped while saving (${err.message || err}). Check the program before saving again.` };
        this._render();
        return;
      }
      if (res.ok) {
        const unconfirmed = res.state === "saved_unconfirmed";
        this._leave({
          kind: unconfirmed ? "" : "ok",
          text: res.state === "unchanged" ? "Already up to date."
            : unconfirmed ? "Sent to the controller, which was too busy to confirm yet. This view updates when it does."
              : "Saved and confirmed on the controller.",
        });
        return;
      }
      this._mode = "edit";
      if (res.error === "conflict") {
        // Someone changed it on the controller meanwhile: show the new values, keep only this user's edits.
        const oldBase = this._base;
        const advanced = isAdvanced(res.live);
        this._meta.view = { ...this._meta.view, advanced };
        const liveBase = toFlat(res.live, advanced);
        const next = JSON.parse(JSON.stringify(liveBase));
        Object.keys(this._draft).forEach((k) => { if (!same(this._draft[k], oldBase[k])) next[k] = this._draft[k]; });
        // Mode, days and interval are one choice: an edit to any of them keeps all three.
        const dayKeys = ["day_mode", "days", "every_n"];
        if (dayKeys.some((k) => !same(this._draft[k], oldBase[k]))) dayKeys.forEach((k) => { next[k] = this._draft[k]; });
        if (next.day_mode === "keep" && !advanced) next.day_mode = liveBase.day_mode;
        this._loaded = res.live; this._base = liveBase; this._draft = next;
        this._msg = { kind: "error", text: "This program was changed on the controller while you were editing. The form now shows its current values with your changes kept: check them and save again." };
      } else if (res.error === "invalid") {
        this._msg = { kind: "error", text: res.errors.map((e) => e.message).join(" ") };
      } else if (res.error === "busy") {
        this._msg = { kind: "error", text: "This program is running right now. Try again when it has finished." };
      } else if (res.error === "not_stored") {
        this._msg = { kind: "error", text: "The controller did not store the schedule as sent. Check it and try again." };
      } else if (res.error === "forbidden") {
        this._msg = { kind: "error", text: res.message };
      } else {
        this._msg = { kind: "error", text: `Could not save: ${res.message || res.error}` };
      }
      this._render();
    }
  }

  function register() {
    if (customElements.get("irrigation-schedule-card")) return;
    customElements.define("irrigation-schedule-card", IrrigationScheduleCard);
    window.customCards = window.customCards || [];
    window.customCards.push({
      type: "irrigation-schedule-card",
      name: "Irrigation schedule",
      description: "Shows and edits one Irrigation Caddy program, with a prefilled editor.",
    });
  }

  // Home Assistant imports integration-served modules very early, before its frontend has installed
  // the custom element registry that Lovelace looks cards up in. A card defined that early exists in
  // the browser but Lovelace reports "Custom element doesn't exist". So wait until the frontend is up
  // (the <home-assistant> element has its `hass`), and only then define. Lovelace rebuilds a card that
  // was missing as soon as it gets defined. Outside Home Assistant's own page, define straight away.
  const frontendUp = () => {
    const ha = document.querySelector("home-assistant");
    return !ha || !!ha.hass;
  };
  if (frontendUp()) {
    register();
  } else {
    const timer = setInterval(() => { if (frontendUp()) { clearInterval(timer); register(); } }, 100);
    setTimeout(() => { clearInterval(timer); register(); }, 60000); // never wait forever
  }
})();
