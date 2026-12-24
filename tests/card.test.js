// The schedule card's requests and form state, driven without drawing it (run by test_card_js.py).
const test = require("node:test");
const assert = require("node:assert");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");

// Just enough of a browser to define the card.
let Card;
globalThis.HTMLElement = class { attachShadow() {} };
globalThis.customElements = { get: () => Card, define: (_, c) => { Card = c; } };
globalThis.window = {};
globalThis.document = { querySelector: () => null };
vm.runInThisContext(fs.readFileSync(
  path.join(__dirname, "../custom_components/irrigation_caddy/www/irrigation-schedule-card.js"), "utf8"));

const ALL_DAYS = ["mon", "tue", "wed", "thu", "fri", "sat", "sun"];
const schedule = (over) => ({
  enabled: true, days: ["mon"], day_filter: "none", every_n: 0,
  slots: [{ time: "07:00", armed: true }, ...[2, 3, 4, 5].map(() => ({ time: "00:00", armed: false }))],
  durations: [5, 0, 0, 0, 0, 0, 0, 0, 0], ...over,
});
const loaded = (over) => ({
  ok: true, can_edit: true, entry_id: "b", schedule: schedule(), view: { advanced: false },
  zones: [1, 2, 3, 4, 5, 6, 7, 8, 9].map((zone) => ({ zone, name: `Zone ${zone}`, shown: true })),
  limits: { max_zone_minutes: 40, max_every_n: 30 }, ...over,
});

// A card whose websocket calls are answered in order from `replies` and recorded in `sent`.
function makeCard(replies, registry = {}) {
  const sent = [];
  const card = new Card();
  card._render = () => {};
  card._refreshDerived = () => {};
  card.setConfig({ program: 1 });
  card.hass = { states: {}, callWS: async (msg) => { sent.push(msg); return replies.shift(); }, ...registry };
  return { card, sent };
}

test("the card reads and saves on the controller its entity belongs to", async () => {
  const { card, sent } = makeCard([loaded(), { ok: true, state: "confirmed" }], {
    entities: { "sensor.programs_program_1_state": { platform: "irrigation_caddy", device_id: "d2" } },
    devices: { d2: { config_entries: ["b"] } },
  });
  await card._startEdit();
  card._draft.z1 = 6;
  await card._save();
  assert.deepStrictEqual(sent.map((m) => m.entry_id), ["b", "b"]);
});

test("no controller is named when the card's entity is not one of the integration's", async () => {
  const { card, sent } = makeCard([loaded()], {
    entities: { "sensor.programs_program_1_state": { platform: "template", device_id: "d9" } },
    devices: { d9: { config_entries: ["other"] } },
  });
  await card._startEdit();
  assert.ok(!("entry_id" in sent[0]));
});

const conflict = (over) => ({ ok: false, error: "conflict", live: schedule(over) });
const afterConflict = async (first, live, edit) => {
  const { card } = makeCard([first, conflict(live)]);
  await card._startEdit();
  Object.assign(card._draft, edit);
  await card._save();
  return card;
};

test("a conflict shows days plus a date filter set meanwhile, and keeps it", async () => {
  const card = await afterConflict(loaded(), { day_filter: "even" }, { z1: 6 });
  assert.strictEqual(card._draft.day_mode, "keep");
  assert.strictEqual(card._meta.view.advanced, true); // so the form offers "keep"
});

test("a conflict drops 'keep' once the controller's filter is no longer on only some days", async () => {
  const first = loaded({ schedule: schedule({ day_filter: "even" }), view: { advanced: true } });
  const card = await afterConflict(first, { days: ["tue"] }, { z1: 6 });
  assert.strictEqual(card._draft.day_mode, "days");
  assert.deepStrictEqual(card._draft.days, ["tue"]);
  assert.strictEqual(card._meta.view.advanced, false);
});

test("days the user picked survive a conflict that adds a date filter", async () => {
  const card = await afterConflict(loaded(), { day_filter: "odd" }, { days: ["mon", "fri"] });
  assert.strictEqual(card._draft.day_mode, "days");
  assert.deepStrictEqual(card._draft.days, ["mon", "fri"]);
});

test("a conflict with a plain date filter shows that filter", async () => {
  const card = await afterConflict(loaded(), { day_filter: "even", days: ALL_DAYS }, { z1: 6 });
  assert.strictEqual(card._draft.day_mode, "even");
});
