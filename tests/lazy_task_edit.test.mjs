/**
 * Editing a planned lazy task (web_chat/js/lazy/edit.js, dialogs.js).
 *
 * The form that plans a task also edits one: it opens with what the task holds
 * and sends only what the user changed, under the version the dialog opened on
 * - so a step that ran meanwhile is refused instead of overwritten.
 *
 * Run with the rest of the UI tests: `node --test tests/*.test.mjs`.
 */

import { test } from "node:test";
import assert from "node:assert/strict";
import { installFakeDom } from "./fake_dom.mjs";
import { taskChanges } from "../apps/web_chat/js/lazy/edit.js";
import { openTaskDialog } from "../apps/web_chat/js/lazy/dialogs.js";
import { api } from "../apps/web_chat/js/net/api.js";

const TASK = {
  id: "lazy-1", title: "Weekly report", brief: "Look at the API errors", acceptance: "The report covers A and B",
  deadline: null, not_before: null, size: "M", priority: "normal", cap: null,
  repeat: 0, repeat_calendar: null, version: 4,
  system: "eng", agent: "engineer", account: "payg", account_label: "Pay as you go",
  status: "active", steps: [],
};

// -- what an edit sends ------------------------------------------------------------------------
test("an untouched task sends nothing at all", () => {
  const draft = { title: "Weekly report", brief: "Look at the API errors", acceptance: "The report covers A and B",
    deadline: null, not_before: null, size: "M", priority: "normal", cap: null, repeat_hours: 0, repeat: null };
  assert.deepEqual(taskChanges({ ...draft, title: " Weekly report " }, TASK), {});
  assert.deepEqual(taskChanges(draft, { ...TASK, repeat: 6 * 3600 }), { repeat_hours: 0, repeat: null });
});

test("the words and the plan are changed where they differ", () => {
  const draft = { title: "Weekly report v2", brief: "Only the 500s", acceptance: "The report covers A and B",
    deadline: null, not_before: null, size: "S", priority: "high", cap: 12, repeat_hours: 0, repeat: null };
  assert.deepEqual(taskChanges(draft, TASK), {
    title: "Weekly report v2", brief: "Only the 500s", size: "S", priority: "high", cap: 12,
  });
});

test("a cleared moment is sent as a clear, not left out", () => {
  const task = { ...TASK, deadline: 1_800_100_000, not_before: 1_800_000_000 };
  const draft = { title: TASK.title, brief: TASK.brief, acceptance: TASK.acceptance,
    deadline: null, not_before: null, size: "M", priority: "normal", cap: null, repeat_hours: 0, repeat: null };
  assert.deepEqual(taskChanges(draft, task), { deadline: null, not_before: null });
});

test("an interval is compared in hours, a calendar rule by what it means", () => {
  const interval = { ...TASK, repeat: 6 * 3600 };
  const draft = { title: TASK.title, brief: TASK.brief, acceptance: TASK.acceptance, deadline: null,
    not_before: null, size: "M", priority: "normal", cap: null, repeat_hours: 6, repeat: null };
  assert.deepEqual(taskChanges(draft, interval), {});
  assert.deepEqual(taskChanges({ ...draft, repeat_hours: 12 }, interval), { repeat_hours: 12, repeat: null });

  const rule = { kind: "daily", time: "04:00", timezone: "Europe/Moscow", missed: "skip" };
  const daily = { ...TASK, repeat: 0, repeat_calendar: rule };
  const same = { ...draft, repeat_hours: 0, repeat: { ...rule } };
  assert.deepEqual(taskChanges(same, daily), {}, "the stored rule's extra keys are not a change");
  const later = { ...same, repeat: { ...rule, time: "06:30" } };
  assert.deepEqual(taskChanges(later, daily), { repeat_hours: 0, repeat: later.repeat });
});

// -- the dialog -------------------------------------------------------------------------------
function setup(task) {
  installFakeDom();
  const Element = document.createElement("div").constructor;
  Object.defineProperty(Element.prototype, "parentElement", { configurable: true, get() { return this.parentNode; } });
  Object.defineProperty(Element.prototype, "children", {
    configurable: true,
    get() { return this.childNodes.filter((node) => node instanceof Element); },
  });
  const dialog = document.createElement("dialog");
  dialog.showModal = () => { dialog.open = true; };
  dialog.close = () => { dialog.open = false; };
  document.getElementById = () => dialog;

  const state = {
    now: 1_800_000_000, loadedAt: 1_800_000_000,
    agents: [{ system: "eng", agent: "engineer", account: "payg", label: "Engineer", system_label: "eng" }],
    account: { key: "payg", label: "Pay as you go" },
    subscriptions: [{ key: "payg", label: "Pay as you go", detail: "", available: true }],
    settings: { routine: { timezone: "Europe/Moscow" } },
    sizes: Object.fromEntries(["S", "M", "L"].map((size) => [size, {
      scout: { tokens: 1000 }, work: { tokens: 2000 }, verify: { tokens: 1000 }, extra: { tokens: 500 },
    }])),
  };
  const sent = [];
  const act = async (promise, label) => {
    const value = await promise;
    sent.push({ label, value });
    return value;
  };
  const originalUpdate = api.lazyUpdate;
  const originalPreview = api.lazyPreview;
  api.lazyUpdate = async (id, changes) => { sent.push({ label: "update", id, changes }); return { tasks: [] }; };
  api.lazyPreview = async () => ({ before: null, after: { state: "flexible", finish_at: null }, others: [] });

  openTaskDialog(state, act, task);

  const update = () => sent.find((entry) => entry.label === "update");
  const title = dialog.querySelectorAll("input")[0];
  const submit = () => dialog.find("btn--primary").click();
  const type = (node, value) => { node.value = value; for (const fn of node.listeners.input ?? []) fn(); };
  const error = () => dialog.find("lazyDialog__error").textContent;
  const restore = () => { api.lazyUpdate = originalUpdate; api.lazyPreview = originalPreview; };
  return { dialog, sent, title, submit, type, error, update, restore };
}

const flush = () => new Promise((resolve) => setTimeout(resolve, 0));

test("the dialog opens on the task it edits and sends only the change", async () => {
  const form = setup(TASK);
  try {
    assert.equal(form.title.getAttribute("value"), "Weekly report");
    assert.match(form.dialog.find("lazyDialog__head").textContent, /Weekly report/);
    form.type(form.title, "Weekly report v2");
    form.submit();
    await flush();
    assert.deepEqual(form.update().changes, { title: "Weekly report v2", expected_version: 4 });
  } finally {
    form.restore();
  }
});

test("saving an untouched task changes nothing and says so", async () => {
  const form = setup(TASK);
  try {
    form.submit();
    await flush();
    assert.equal(form.update(), undefined);
    assert.match(form.error(), /nothing to change/i);
  } finally {
    form.restore();
  }
});

test("the agent and the subscription are shown, not offered as editable", async () => {
  const form = setup(TASK);
  try {
    const text = form.dialog.find("lazyDialog__fields").textContent;
    assert.match(text, /engineer/);
    assert.match(text, /fixed when a task is planned/);
    assert.equal(form.dialog.find("accountCards"), null, "no subscription picker on an edit");
    assert.doesNotMatch(text, /Optional part/);
  } finally {
    form.restore();
  }
});
