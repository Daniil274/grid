/**
 * The lazy agents' windows are the subscription's own: any set, of any length.
 *
 * The page and its dialogs name windows by what the subscription reports -
 * three here (a rolling, a weekly and a monthly one) - so nothing assumes the
 * fixed five-hour/weekly pair, and the default pair still reads as it did.
 *
 * Run with the rest of the UI tests: `node --test tests/lazy*.mjs`.
 */

import { test } from "node:test";
import assert from "node:assert/strict";
import { installFakeDom } from "./fake_dom.mjs";
import { pointsOf, windowsOf } from "../apps/web_chat/js/lazy/format.js";
import { openSettingsDialog, openTaskDialog } from "../apps/web_chat/js/lazy/dialogs.js";
import { api } from "../apps/web_chat/js/net/api.js";

const THREE = [
  { name: "rolling", label: "Rolling window" },
  { name: "weekly", label: "Weekly limit" },
  { name: "monthly", label: "Monthly limit" },
];
const PAIR = [
  { name: "five_hour", label: "5-hour window" },
  { name: "seven_day", label: "Weekly limit" },
];

const OPENCODE = {
  key: "opencode", label: "OpenCode Go", detail: "Reports its own windows (3): exact.",
  available: true, reports_windows: true, windows: THREE,
};
const CLAUDE = {
  key: "claude", label: "Claude", detail: "Reports its own windows (2): exact.",
  available: true, reports_windows: true, windows: PAIR,
};

const WINDOWS_NOW = {
  rolling: { label: "Rolling window", share: 20, safety: 7 },
  weekly: { label: "Weekly limit", share: 12, safety: 5 },
  monthly: { label: "Monthly limit", share: 10, safety: 4 },
};

// -- the names and the numbers ----------------------------------------------------------------
test("the windows come from the subscription, in the order it names them", () => {
  const state = { account: { key: "opencode" }, subscriptions: [CLAUDE, OPENCODE], windows: WINDOWS_NOW };
  assert.deepEqual(windowsOf(state).map((window) => window.name), ["rolling", "weekly", "monthly"]);
  assert.deepEqual(windowsOf(state, "claude").map((window) => window.label), ["5-hour window", "Weekly limit"]);
});

test("without a subscription the plan's windows stand in, and then the agreements", () => {
  const planned = windowsOf({ windows: WINDOWS_NOW });
  assert.deepEqual(planned.map((window) => window.label), ["Rolling window", "Weekly limit", "Monthly limit"]);
  const agreed = windowsOf({ settings: { allowances: { rolling: {}, weekly: {} } } });
  assert.deepEqual(agreed.map((window) => window.name), ["rolling", "weekly"]);
});

test("points are shown per window, never as a fixed pair", () => {
  const cost = { rolling: 0.45, weekly: 12, monthly: 40 };
  assert.equal(pointsOf(cost, THREE), "0.45 / 12 / 40");
  assert.equal(pointsOf(cost, PAIR), "0.45 / 12 / 40", "the cost's own keys when none of them match");
  assert.equal(pointsOf({ five_hour: 3.2, seven_day: 7.5 }, PAIR), "3.2 / 7.5");
  assert.equal(pointsOf({}, THREE), "0 / 0 / 0");
});

// -- the settings dialog ------------------------------------------------------------------------
function setupDom() {
  installFakeDom();
  const Element = document.createElement("div").constructor;
  Object.defineProperty(Element.prototype, "parentElement", { configurable: true, get() { return this.parentNode; } });
  Object.defineProperty(Element.prototype, "children", {
    configurable: true,
    get() { return this.childNodes.filter((node) => node instanceof Element); },
  });
  const byId = new Map();
  document.getElementById = (id) => {
    if (!byId.has(id)) {
      const dialog = document.createElement("dialog");
      dialog.showModal = () => { dialog.open = true; };
      dialog.close = () => { dialog.open = false; };
      byId.set(id, dialog);
    }
    return byId.get(id);
  };
  return { dialog: (id) => byId.get(id) };
}

const SETTINGS = {
  account: "opencode",
  allowances: { five_hour: { share: 10, safety: 10 }, seven_day: { share: 10, safety: 5 } },
  routine: { timezone: "UTC", hours: {} },
  capacity_tokens: {},
  yield_to_user: true,
  paused: false,
};

test("the settings show a slider for each window of the chosen subscription", () => {
  const { dialog } = setupDom();
  const state = {
    now: 1_800_000_000, loadedAt: 1_800_000_000,
    agents: [], subscriptions: [OPENCODE, CLAUDE], windows: WINDOWS_NOW,
    settings: structuredClone(SETTINGS),
  };
  openSettingsDialog(state, async () => true);
  const host = dialog("settings-dialog");
  const legends = host.findAll("allowance").map((fieldset) => fieldset.querySelector("legend").textContent);
  assert.deepEqual(legends, ["Rolling window", "Weekly limit", "Monthly limit"]);
  // A window the saved settings do not know yet takes the share it now reports.
  const first = host.findAll("allowance")[0].find("slider__input");
  assert.equal(first.getAttribute("value"), "20");
});

test("picking another subscription redraws the sliders for its windows", () => {
  const { dialog } = setupDom();
  const state = {
    now: 1_800_000_000, loadedAt: 1_800_000_000,
    agents: [], subscriptions: [OPENCODE, CLAUDE], windows: WINDOWS_NOW,
    settings: structuredClone(SETTINGS),
  };
  openSettingsDialog(state, async () => true);
  const host = dialog("settings-dialog");
  const cards = host.findAll("accountCard");
  cards.find((card) => card.textContent.includes("Claude")).click();
  const legends = host.findAll("allowance").map((fieldset) => fieldset.querySelector("legend").textContent);
  assert.deepEqual(legends, ["5-hour window", "Weekly limit"]);
});

// -- the plan preview ---------------------------------------------------------------------------
const wait = (ms = 0) => new Promise((resolve) => setTimeout(resolve, ms));

test("a placement's cost is shown in the task's own windows", async () => {
  const { dialog } = setupDom();
  const state = {
    now: 1_800_000_000, loadedAt: 1_800_000_000,
    agents: [{ system: "eng", agent: "engineer", account: "opencode", label: "Engineer", system_label: "eng" }],
    account: { key: "opencode", label: "OpenCode Go" },
    subscriptions: [OPENCODE],
    windows: WINDOWS_NOW,
    settings: { routine: { timezone: "UTC" }, allowances: {} },
    sizes: Object.fromEntries(["S", "M", "L"].map((size) => [size, {
      scout: { tokens: 1000 }, work: { tokens: 2000 }, verify: { tokens: 1000 }, extra: { tokens: 500 },
    }])),
  };
  const original = api.lazyPreviewNew;
  api.lazyPreviewNew = async () => ({
    plan: { state: "flexible", finish_at: null },
    steps: [{ kind: "scout", title: "Scout" }],
    placements: [{ kind: "scout", start: 1_800_000_100, cost: { rolling: 1, weekly: 2, monthly: 3 } }],
    others: [],
  });
  try {
    openTaskDialog(state, async () => true);
    const form = dialog("task-dialog");
    const title = form.querySelectorAll("input")[0];
    title.value = "Look at the logs";
    for (const fn of title.listeners.input ?? []) fn();
    await wait(450);
    assert.equal(form.find("preview__cost").textContent, "1 / 2 / 3 pts");
  } finally {
    api.lazyPreviewNew = original;
  }
});
