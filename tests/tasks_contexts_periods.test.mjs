/**
 * Context names and period tags on the tracker page (web_chat/js/tasks/page.js):
 * board group headers name the source chat (the card does not repeat its
 * primary chip; the list keeps its chips), the search row carries a tag per
 * context of the loaded tasks that filters by it, and the period tags are
 * computed from the browser's current local day - Today ([today, tomorrow))
 * is the default with no period in the URL, All time clears it for good.
 * The API is stubbed throughout; expected dates are computed from the
 * runtime clock here, never copied from a fixed calendar.
 */

import { test } from "node:test";
import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";

import { installFakeDom } from "./fake_dom.mjs";

installFakeDom();

const {
  TasksPage, matchesFilters, periodRange, periodPresetKey, localDateString,
  uniqueTaskChats, groupTasksByChat, resolveTaskChat, NO_CONTEXT_LABEL, PERIOD_PRESETS,
} = await import("../apps/web_chat/js/tasks/page.js");
const { api } = await import("../apps/web_chat/js/net/api.js");

const el = (tag) => document.createElement(tag);
const tick = () => new Promise((resolve) => setImmediate(resolve));
const pad = (value) => String(value).padStart(2, "0");

/** A local YYYY-MM-DD *offset* days from today, computed here from the runtime clock. */
function localDay(offset = 0, from = new Date()) {
  const day = new Date(from.getFullYear(), from.getMonth(), from.getDate() + offset);
  return `${day.getFullYear()}-${pad(day.getMonth() + 1)}-${pad(day.getDate())}`;
}
const stampOn = (offset, time = "T10:00:00") => `${localDay(offset)}${time}`;

const buttonByText = (root, text) =>
  root.querySelectorAll("button").find((button) => button.textContent.trim() === text);

function nodes() {
  return {
    status: el("div"),
    presets: el("div"),
    activeFilters: el("div"),
    undo: el("div"),
    metrics: el("div"),
    board: el("div"),
    listWrap: el("div"),
    listRows: el("tbody"),
    search: el("input"),
    type: el("select"),
    priority: el("select"),
    statusFilter: el("select"),
    updatedFrom: el("input"),
    updatedTo: el("input"),
    contextTags: el("div"),
    contextTagsWrap: el("details"),
    contextTagsCount: el("span"),
    periodTags: el("div"),
    project: el("select"),
    viewBoard: el("button"),
    viewList: el("button"),
    newTask: el("button"),
    refresh: el("button"),
  };
}

const ALPHA = "ctx-alpha-123456789";
const BETA = "ctx-beta-9876543210";
const GAMMA = "ctx-gamma-long-id";
const OTHER = "ctx-other-111";

const base = (id, title, time) => ({
  id, title, state: "ready", status: "open", priority: 2, type: "task",
  assignee: null, description: "", acceptance: "", notes: "",
  depends_on: [], waits_for: [], updated_at: `2026-10-02${time}`,
});

const groupedTasks = () => [
  { ...base("bd-1", "Alpha one", "T15:00:00"), chats: [{ id: ALPHA, name: "Alpha context" }], chat_ids: [ALPHA] },
  { ...base("bd-2", "Alpha two", "T14:00:00"), chats: [{ id: ALPHA, name: "Alpha context" }], chat_ids: [ALPHA] },
  { ...base("bd-3", "Beta one", "T13:00:00"), chats: [{ id: BETA, name: "Beta context" }], chat_ids: [BETA] },
  { ...base("bd-4", "Gamma one", "T12:00:00"), chats: [{ id: GAMMA, name: "" }], chat_ids: [GAMMA] },
  { ...base("bd-5", "No chat", "T11:00:00") },
  {
    ...base("bd-6", "Alpha and other", "T10:00:00"),
    chats: [{ id: ALPHA, name: "Alpha context" }, { id: OTHER, name: "Other context" }],
    chat_ids: [ALPHA, OTHER],
  },
];

/** The contexts the server answers for a period: unique source chats of its tasks. */
const serverContexts = (tasks) => {
  const seen = new Map();
  for (const task of tasks) {
    for (const chat of task.chats ?? []) {
      if (chat?.id && !seen.has(chat.id)) seen.set(chat.id, chat.name || "");
    }
    for (const id of task.chat_ids ?? []) {
      if (!seen.has(id)) seen.set(id, "");
    }
  }
  return [...seen.entries()].map(([id, name]) => ({ id, name }));
};

const report = (tasks, contexts = serverContexts(tasks)) => ({
  available: true, reason: null, tasks, total: tasks.length, contexts,
});

/** A location/history stub that records every URL the page writes. */
function stubHistory(search) {
  const urls = [];
  const write = (url) => {
    globalThis.location = { pathname: "/tasks", search: url.includes("?") ? url.slice(url.indexOf("?")) : "" };
  };
  globalThis.history = {
    pushState: (_state, _title, url) => { urls.push(url); write(url); },
    replaceState: (_state, _title, url) => { urls.push(url); write(url); },
  };
  globalThis.location = { pathname: "/tasks", search };
  return {
    urls,
    cleanup: () => {
      delete globalThis.history;
      delete globalThis.location;
    },
  };
}

// -- period ranges are computed from the local day --------------------------------

test("periodRange derives every preset from the given local day, half-open", () => {
  const now = new Date(2026, 9, 15, 23, 30); // local 15 Oct 2026, late evening
  assert.equal(localDateString(now), "2026-10-15");
  assert.deepEqual(periodRange("today", now), { updated_from: "2026-10-15", updated_to: "2026-10-16" });
  assert.deepEqual(periodRange("yesterday", now), { updated_from: "2026-10-14", updated_to: "2026-10-15" });
  assert.deepEqual(periodRange("last7", now), { updated_from: "2026-10-09", updated_to: "2026-10-16" });
  assert.deepEqual(periodRange("last30", now), { updated_from: "2026-09-16", updated_to: "2026-10-16" });
  assert.deepEqual(periodRange("all", now), { updated_from: "", updated_to: "" });
  assert.equal(periodPresetKey("2026-10-15", "2026-10-16", now), "today");
  assert.equal(periodPresetKey("2026-10-01", "2026-10-31", now), null);
  assert.equal(periodPresetKey("", "", now, true), "all");
  assert.deepEqual(PERIOD_PRESETS.map((preset) => preset.label), ["Today", "Yesterday", "Last 7 days", "Last 30 days", "All time"]);
});

test("uniqueTaskChats and groupTasksByChat resolve names, short-id fallback included", () => {
  const tasks = groupedTasks();
  assert.deepEqual(uniqueTaskChats(tasks).map((chat) => chat.id), [ALPHA, BETA, GAMMA, OTHER]);
  assert.deepEqual(uniqueTaskChats(tasks).map((chat) => chat.label), ["Alpha context", "Beta context", "ctx-gamma-lo", "Other context"]);
  const groups = groupTasksByChat(tasks);
  assert.deepEqual(groups.map((group) => group.tasks.map((task) => task.id)), [["bd-1", "bd-2", "bd-6"], ["bd-3"], ["bd-4"], ["bd-5"]]);
  assert.equal(groups[3].chat, null, "the chat-less group carries no chat; rendering heads it with the no-context plate");
  // The label chain never runs empty: a name, else a short id, else the plate.
  assert.equal(resolveTaskChat({ id: GAMMA, name: "" }).label, "ctx-gamma-lo");
  assert.equal(resolveTaskChat({ id: "", name: "" }).label, NO_CONTEXT_LABEL);
  assert.equal(NO_CONTEXT_LABEL, "Без контекста");
  assert.equal(matchesFilters(tasks[0], { context: ALPHA }), true);
  assert.equal(matchesFilters(tasks[0], { context: BETA }), false);
  assert.equal(matchesFilters(tasks[4], { context: ALPHA }), false);
  assert.equal(matchesFilters(tasks[4], {}), true);
});

test("the shell carries the collapsed context-tags block under the search by the period tags, wired by id", async () => {
  const source = await readFile(new URL("../apps/web_chat/js/tasks/page.js", import.meta.url), "utf8");
  const html = await readFile(new URL("../apps/web_chat/tasks.html", import.meta.url), "utf8");
  const css = await readFile(new URL("../apps/web_chat/styles/tasks.css", import.meta.url), "utf8");
  assert.ok(html.includes('id="context-tags"'), "the context tags container is in the filter form");
  assert.ok(html.includes('id="period-tags"'), "the period tags container is in the filter form");
  assert.ok(html.includes('id="context-tags-wrap"'), "the collapsible wrap is in the filter form");
  assert.ok(html.includes('id="context-tags-count"'), "the summary carries a count");
  const positions = ['id="search"', 'id="context-tags-wrap"', 'id="period-tags"']
    .map((needle) => html.indexOf(needle));
  assert.deepEqual(positions, [...positions].sort((a, b) => a - b), "the wrap sits under the search, before the period tags");
  assert.match(html, /details[^>]*id="context-tags-wrap"[^>]*hidden/, "the wrap starts collapsed");
  assert.doesNotMatch(html, /details[^>]*\bopen\b/, "the wrap is not open by default");
  assert.match(html, /summary[^>]*>Contexts\s/, "the summary names the collapsed block");
  assert.match(source, /contextTagsWrap: \$\("context-tags-wrap"\)/);
  assert.match(source, /contextTagsCount: \$\("context-tags-count"\)/);
  for (const cls of [".tasksContextTagsWrap", ".tasksContextTagsWrap__summary", ".tasksContextTagsWrap__count", ".tasksContextGroup", ".tasksContextHead__toggle", ".tasksContextHead__label", ".tasksContextHead__open", ".tasksContextRow"]) {
    assert.ok(css.includes(cls), `tasks.css styles ${cls}`);
  }
  // The group header is a rectangular block filling the column width, not a
  // pill: a 999px radius on a wrapping name squeezes into an oval stub.
  const toggleRule = css.slice(css.indexOf(".tasksContextHead__toggle"), css.indexOf(".tasksContextHead__toggle:hover"));
  assert.ok(toggleRule.includes("border-radius: 6px"), "the context toggle is a rectangle, not a pill");
  assert.ok(toggleRule.includes("width: 100%"), "the context toggle fills the header plate");
  assert.ok(!toggleRule.includes("999px"), "no pill radius on the context toggle");
  const headRule = css.slice(css.indexOf(".tasksContextHead {"), css.indexOf(".tasksContextHead__toggle"));
  assert.ok(headRule.includes("width: 100%"), "the group header plate spans the column");
  assert.match(source, /contextTags: \$\("context-tags"\)/);
  assert.match(source, /periodTags: \$\("period-tags"\)/);
});

// -- names in the board group headers ----------------------------------------------

test("board columns group by context under a header naming it; cards do not repeat the primary chip, the list keeps chips", async () => {
  api.tasks = async () => report(groupedTasks());
  const page = new TasksPage(nodes());
  await page.load();

  const heads = page.nodes.board.findAll("tasksContextHead");
  assert.deepEqual(heads.map((head) => head.dataset.chat), [ALPHA, BETA, GAMMA, ""]);
  assert.match(heads[0].textContent, /Alpha context/);
  assert.match(heads[0].textContent, /3/, "the alpha group counts its three tasks");
  assert.match(heads[1].textContent, /Beta context/);
  assert.match(heads[2].textContent, /ctx-gamma-lo/, "an unnamed context falls back to a short id in its header");
  assert.match(heads[3].textContent, /Без контекста/, "the chat-less group is headed by its own plate, never by nothing");
  assert.match(heads[3].textContent, /1/, "the no-context plate counts its task");
  assert.ok(heads.every((head) => head.textContent.trim()), "every board group header is non-empty");
  // Groups are boxed plates: one per context, plus the no-context plate.
  assert.deepEqual(
    page.nodes.board.findAll("tasksContextGroup").map((group) => group.dataset.chat),
    [ALPHA, BETA, GAMMA, ""],
  );
  // The header name is a toggle button for this tracker's filter, never a link into the chat.
  const toggle = heads[0].findAll("tasksContextHead__toggle")[0];
  assert.ok(toggle, "the group header carries its name as a toggle");
  assert.equal(toggle.tagName, "BUTTON");
  assert.equal(toggle.getAttribute("href"), null, "the toggle is not a link to the chat");
  assert.equal(toggle.getAttribute("aria-pressed"), "false");
  assert.deepEqual(heads[0].findAll("tasksChip"), [], "no chip link in the group header");
  // The way into the chat is only the separate small open link beside the toggle.
  const open = heads[0].findAll("tasksContextHead__open")[0];
  assert.ok(open, "the group header carries a separate open link");
  assert.equal(open.tagName, "A");
  assert.equal(open.getAttribute("href"), `/?conversation=${ALPHA}`);
  // Clicking the header name toggles exactly that context filter on and off.
  toggle.listeners.click[0]();
  assert.equal(page._context, ALPHA);
  assert.deepEqual(page.shown().map((task) => task.id), ["bd-1", "bd-2", "bd-6"]);
  toggle.listeners.click[0]();
  assert.equal(page._context, "");
  assert.equal(page.shown().length, 6);
  assert.equal(page.nodes.board.findAll("tasksCard").length, 6, "grouping neither drops nor duplicates a card");

  const cardFor = (title) => page.nodes.board.findAll("tasksCardItem").find((card) => card.textContent.includes(title));
  assert.equal(cardFor("Alpha one").findAll("tasksChip").length, 0, "the grouped card does not repeat its context chip");
  assert.deepEqual(
    cardFor("Alpha and other").findAll("tasksChip").map((chip) => chip.textContent),
    ["Other context"],
    "a second source chat still shows on the card",
  );

  page.setView("list");
  const rowHeads = page.nodes.listRows.findAll("tasksContextRow");
  assert.deepEqual(rowHeads.map((row) => row.dataset.chat), [ALPHA, BETA, GAMMA, ""], "list groups sit under context rows, the chat-less one included");
  assert.match(rowHeads[3].textContent, /Без контекста/, "the list's chat-less group is headed too");
  assert.ok(rowHeads.every((row) => row.textContent.trim()), "every list group header is non-empty");
  const rowToggle = rowHeads[0].findAll("tasksContextHead__toggle")[0];
  assert.equal(rowToggle.tagName, "BUTTON", "a list group header toggles the filter too");
  assert.equal(rowToggle.getAttribute("href"), null, "and does not link into the chat");
  assert.equal(rowHeads[0].findAll("tasksContextHead__open")[0].getAttribute("href"), `/?conversation=${ALPHA}`);
  const rowChips = page.nodes.listRows.findAll("tasksChip");
  assert.deepEqual(
    rowChips.map((chip) => chip.textContent),
    ["Alpha context", "Alpha context", "Alpha context", "Other context", "Beta context", "ctx-gamma-lo"],
    "the grouped list keeps every source chip (group order, secondary chips included)",
  );
});

test("in project mode the group headers and tags take their names from the project's chats", async () => {
  api.tasks = async () => { throw new Error("the tracker must not be asked in project mode"); };
  api.projectPlan = async () => ({
    tasks: [
      { id: "bd-1", title: "Alpha", state: "ready", status: "open", priority: 0, type: "task", chat_ids: ["c1"] },
      { id: "bd-2", title: "Beta", state: "ready", status: "open", priority: 1, type: "task", chat_ids: ["c2"] },
    ],
    chats: { c1: { title: "Chat one" }, c2: "Chat two" },
    total: 2,
  });
  const page = new TasksPage(nodes());
  page.nodes.project.value = "p1";
  await page.load();

  assert.deepEqual(page.nodes.board.findAll("tasksContextHead").map((head) => head.textContent.trim().replace(/\s+/g, " ")).map((text) => text.split(" ")[0]), ["Chat", "Chat"]);
  assert.match(page.nodes.board.findAll("tasksContextHead")[0].textContent, /Chat one/);
  assert.match(page.nodes.board.findAll("tasksContextHead")[1].textContent, /Chat two/);
  assert.deepEqual(
    page.nodes.contextTags.querySelectorAll("button").map((tag) => tag.textContent),
    ["Chat one", "Chat two"],
  );
});

// -- context tags at the search row ---------------------------------------------------

test("context tags come from the server contexts field, filter them, toggle off, and are removable as a chip", async () => {
  const history = stubHistory("?period=all");
  // The server answers only Alpha and Beta for this period, though the tasks
  // also carry Gamma and Other: the tags must render the server list, never
  // a client-side re-derivation from the loaded tasks.
  api.tasks = async () => report(groupedTasks(), [
    { id: ALPHA, name: "Alpha context" },
    { id: BETA, name: "Beta context" },
  ]);
  try {
    const page = new TasksPage(nodes());
    await page.load();

    let tags = page.nodes.contextTags.querySelectorAll("button");
    assert.deepEqual(tags.map((tag) => tag.textContent), ["Alpha context", "Beta context"]);
    assert.ok(tags.every((tag) => tag.getAttribute("aria-pressed") === "false"));
    assert.equal(page.nodes.contextTagsWrap.hidden, false, "the collapsed block shows while contexts exist");
    assert.equal(page.nodes.contextTagsCount.hidden, false);
    assert.match(page.nodes.contextTagsCount.textContent, /2/, "the summary counts the server contexts");

    const alpha = buttonByText(page.nodes.contextTags, "Alpha context");
    alpha.listeners.click[0]();
    assert.deepEqual(page.shown().map((task) => task.id), ["bd-1", "bd-2", "bd-6"]);
    assert.equal(page.nodes.board.findAll("tasksCard").length, 3);
    tags = page.nodes.contextTags.querySelectorAll("button");
    assert.equal(tags.find((tag) => tag.dataset.context === ALPHA).getAttribute("aria-pressed"), "true", "the active tag is visible");
    assert.ok(globalThis.location.search.includes(`context=${ALPHA}`), "the filter is in the URL state");
    assert.equal(readContext(page), ALPHA);

    const chip = page.nodes.activeFilters.findAll("tasksFilterChip").find((node) => node.dataset.kind === "context");
    assert.ok(chip, "the active context shows as a removable chip");
    assert.match(chip.textContent, /Alpha context/);

    // Picking the active tag again removes it.
    buttonByText(page.nodes.contextTags, "Alpha context").listeners.click[0]();
    assert.equal(page._context, "");
    assert.equal(page.shown().length, 6);
    assert.ok(!globalThis.location.search.includes("context="));

    // And the chip removes it too.
    buttonByText(page.nodes.contextTags, "Beta context").listeners.click[0]();
    assert.deepEqual(page.shown().map((task) => task.id), ["bd-3"]);
    page.nodes.activeFilters.findAll("tasksFilterChip").find((node) => node.dataset.kind === "context").listeners.click[0]();
    assert.equal(page._context, "");
    assert.equal(page.shown().length, 6);
  } finally {
    history.cleanup();
  }
});

test("with no server contexts the collapsed block stays hidden, whatever the tasks carry", async () => {
  const history = stubHistory("?period=all");
  api.tasks = async () => report(groupedTasks(), []);
  try {
    const page = new TasksPage(nodes());
    await page.load();
    assert.equal(page.nodes.contextTags.querySelectorAll("button").length, 0);
    assert.equal(page.nodes.contextTagsWrap.hidden, true, "no contexts hides the whole block");
    assert.equal(page.nodes.contextTagsCount.hidden, true);
  } finally {
    history.cleanup();
  }
});

test("in project mode the first request carries the default period and the tags render the server contexts only", async () => {
  const history = stubHistory("");
  const seen = [];
  const todayTask = {
    ...base("bd-today", "Today project task", "T09:00:00"), updated_at: stampOn(0, "T09:00:00"),
    chats: [{ id: "c1", name: "Chat one" }], chat_ids: ["c1"],
  };
  const oldTask = {
    ...base("bd-old", "Old project task", "T09:00:00"), updated_at: stampOn(-30, "T09:00:00"),
    chats: [{ id: "c2", name: "Chat two" }], chat_ids: ["c2"],
  };
  api.tasks = async () => { throw new Error("the tracker must not be asked in project mode"); };
  api.projectPlan = async (id, opts) => {
    seen.push([id, opts]);
    return {
      tasks: [todayTask, oldTask],
      chats: { c1: { title: "Chat one" }, c2: "Chat two", c3: "Chat three, no period tasks" },
      contexts: [{ id: "c1", name: "Chat one" }],
      total: 2,
    };
  };
  try {
    const page = new TasksPage(nodes());
    page.nodes.project.value = "p1";
    await page.load();
    assert.deepEqual(seen, [["p1", { updated_from: localDay(0), updated_to: localDay(1) }]],
      "the default Today period goes with the project's first request, not just the URL");
    assert.deepEqual(
      page.nodes.contextTags.querySelectorAll("button").map((tag) => tag.textContent),
      ["Chat one"],
      "the tags are the server contexts of the period, never every chat in the project's chats map",
    );
    assert.deepEqual(page.shown().map((task) => task.id), ["bd-today"]);
  } finally {
    history.cleanup();
  }
});

test("a server that sends no contexts field falls back to the chats of the period tasks only", async () => {
  const history = stubHistory("");
  // An older server: no `contexts` field at all (and, in project mode, a
  // chats map holding every chat the project ever had). The tags may only
  // come from the loaded tasks inside the period in force.
  const todayTask = {
    ...base("bd-today", "Today task", "T09:00:00"), updated_at: stampOn(0, "T09:00:00"),
    chats: [{ id: ALPHA, name: "Alpha context" }], chat_ids: [ALPHA],
  };
  const oldTask = {
    ...base("bd-old", "Old task", "T09:00:00"), updated_at: stampOn(-30, "T09:00:00"),
    chats: [{ id: BETA, name: "Beta context" }], chat_ids: [BETA],
  };
  api.tasks = async () => ({ available: true, reason: null, tasks: [todayTask, oldTask], total: 2 });
  api.projectPlan = async () => ({
    tasks: [todayTask, oldTask],
    chats: { [ALPHA]: "Alpha context", [BETA]: "Beta context", [GAMMA]: "Gamma, whole history" },
    total: 2,
  });
  try {
    const global = new TasksPage(nodes());
    await global.load();
    assert.deepEqual(
      global.nodes.contextTags.querySelectorAll("button").map((tag) => tag.textContent),
      ["Alpha context"],
      "global mode without the field: only today's task's context is tagged",
    );

    const project = new TasksPage(nodes());
    project.nodes.project.value = "p1";
    await project.load();
    assert.deepEqual(
      project.nodes.contextTags.querySelectorAll("button").map((tag) => tag.textContent),
      ["Alpha context"],
      "project mode without the field: the whole-history chats map never becomes tags",
    );
  } finally {
    history.cleanup();
  }
});

function readContext(page) {
  return page._urlState().get("context");
}

// -- period tags: default Today, All time, preset reset --------------------------------

test("with no period in the URL the default period is Today [today, tomorrow), computed locally", async () => {
  const history = stubHistory("");
  const seen = [];
  const todayTask = { ...base("bd-today", "Today task", ""), updated_at: stampOn(0, "T09:00:00") };
  const yesterdayTask = { ...base("bd-yesterday", "Yesterday task", ""), updated_at: stampOn(-1, "T09:00:00") };
  api.tasks = async (status, opts) => { seen.push(opts); return report([todayTask, yesterdayTask]); };
  try {
    const expected = { updated_from: localDay(0), updated_to: localDay(1) };
    const page = new TasksPage(nodes());
    assert.equal(page.nodes.updatedFrom.value, expected.updated_from, "the from field defaults to today (local)");
    assert.equal(page.nodes.updatedTo.value, expected.updated_to, "the to field defaults to tomorrow (local): [today, tomorrow)");
    await page.load();
    assert.deepEqual(seen, [expected], "the default period is sent to the API");
    assert.deepEqual(page.shown().map((task) => task.id), ["bd-today"], "yesterday is outside the default period");
    const todayTag = page.nodes.periodTags.querySelectorAll("button").find((tag) => tag.dataset.period === "today");
    assert.equal(todayTag.getAttribute("aria-pressed"), "true", "the Today tag is active by default");
    assert.equal(
      page.nodes.periodTags.querySelectorAll("button").find((tag) => tag.dataset.period === "all").getAttribute("aria-pressed"),
      "false",
    );
  } finally {
    history.cleanup();
  }
});

test("?period=all stays All time (no dates sent), and the period tags move the period", async () => {
  const history = stubHistory("?period=all");
  const seen = [];
  const todayTask = { ...base("bd-today", "Today task", ""), updated_at: stampOn(0, "T09:00:00") };
  const yesterdayTask = { ...base("bd-yesterday", "Yesterday task", ""), updated_at: stampOn(-1, "T09:00:00") };
  api.tasks = async (status, opts) => { seen.push(opts); return report([todayTask, yesterdayTask]); };
  try {
    const page = new TasksPage(nodes());
    await page.load();
    assert.equal(page.nodes.updatedFrom.value, "");
    assert.equal(page.nodes.updatedTo.value, "");
    assert.deepEqual(seen.at(-1), { updated_from: "", updated_to: "" }, "All time sends no period");
    assert.equal(page.shown().length, 2, "All time shows every loaded task");
    assert.equal(
      page.nodes.periodTags.querySelectorAll("button").find((tag) => tag.dataset.period === "all").getAttribute("aria-pressed"),
      "true",
    );

    const byPeriod = (key) => page.nodes.periodTags.querySelectorAll("button").find((tag) => tag.dataset.period === key);
    byPeriod("yesterday").listeners.click[0]();
    await tick();
    assert.equal(page.nodes.updatedFrom.value, localDay(-1));
    assert.equal(page.nodes.updatedTo.value, localDay(0));
    assert.deepEqual(page.shown().map((task) => task.id), ["bd-yesterday"]);
    assert.equal(byPeriod("yesterday").getAttribute("aria-pressed"), "true");

    byPeriod("all").listeners.click[0]();
    await tick();
    assert.equal(page.nodes.updatedFrom.value, "");
    assert.deepEqual(seen.at(-1), { updated_from: "", updated_to: "" }, "All time removes the period again");
    assert.equal(page.shown().length, 2);
    assert.equal(page._urlState().get("period"), "all", "the cleared period is explicit in the URL");
    assert.equal(page._urlState().get("updated_from"), null);

    // Hand-set bounds win over the All time flag: they are a period again.
    page.nodes.updatedFrom.value = localDay(-1);
    page.nodes.updatedTo.value = localDay(0);
    assert.equal(page._activePeriodKey(), "yesterday");
    await page.load();
    assert.deepEqual(seen.at(-1), { updated_from: localDay(-1), updated_to: localDay(0) });
  } finally {
    history.cleanup();
  }
});

test("a status preset resets the period to the default Today instead of clearing it", async () => {
  const history = stubHistory("?period=all");
  api.tasks = async () => report(groupedTasks());
  try {
    const page = new TasksPage(nodes());
    await page.load();
    assert.equal(page._periodAll, true);

    buttonByText(page.nodes.presets, "P0").listeners.click[0]();
    await tick();
    assert.equal(page.nodes.updatedFrom.value, localDay(0));
    assert.equal(page.nodes.updatedTo.value, localDay(1));
    assert.equal(page._periodAll, false);
    assert.equal(page._activePeriodKey(), "today");
    assert.equal(page._urlState().get("period"), null, "Today is written as its dates, not as period=all");
    assert.equal(page._urlState().get("updated_from"), localDay(0));
    assert.equal(page._urlState().get("updated_to"), localDay(1));
  } finally {
    history.cleanup();
  }
});

test("context tags are the period facet: status and context filters narrowed the board, not the tags", async () => {
  const history = stubHistory("?period=all");
  // The server answers the facet for the whole period (Alpha *and* Beta)
  // although this load - asked with a status - returned only Alpha's task.
  // The tags render the facet, however the client filters then narrow the
  // board; they are never re-derived from the shown tasks.
  const alphaTask = groupedTasks()[0];
  const facet = [
    { id: ALPHA, name: "Alpha context" },
    { id: BETA, name: "Beta context" },
    { id: BETA, name: "" },
    { id: GAMMA, name: "Shared name" },
    { id: OTHER, name: "Shared name" },
  ];
  api.tasks = async () => report([alphaTask], facet);
  try {
    const page = new TasksPage(nodes());
    await page.load();
    const tagTexts = () => page.nodes.contextTags.querySelectorAll("button").map((tag) => tag.textContent);
    // Deduplicated by chat id (Beta once, its named entry kept): two
    // different chats sharing a name stay two tags.
    assert.deepEqual(tagTexts(), ["Alpha context", "Beta context", "Shared name", "Shared name"]);

    page.nodes.statusFilter.value = "closed";
    page.render();
    assert.equal(page.shown().length, 0, "the status filter hides the open task");
    assert.deepEqual(tagTexts(), ["Alpha context", "Beta context", "Shared name", "Shared name"], "the facet survives the status filter");

    page.nodes.statusFilter.value = "open";
    page.render();
    buttonByText(page.nodes.contextTags, "Beta context").listeners.click[0]();
    assert.equal(page.shown().length, 0, "Beta's task was not in this status load");
    assert.deepEqual(tagTexts(), ["Alpha context", "Beta context", "Shared name", "Shared name"], "the facet survives the context filter too");
  } finally {
    history.cleanup();
  }
});

test("in project mode a chat-less task is headed by the no-context plate", async () => {
  const history = stubHistory("?period=all");
  api.tasks = async () => { throw new Error("the tracker must not be asked in project mode"); };
  api.projectPlan = async () => ({
    tasks: [
      { ...base("bd-1", "Planned", ""), updated_at: stampOn(0), chat_ids: ["c1"] },
      { ...base("bd-2", "Unplanned", ""), updated_at: stampOn(0), chat_ids: [], source: "bd" },
    ],
    chats: { c1: "Chat one" },
    contexts: [{ id: "c1", name: "Chat one" }],
    total: 2,
  });
  try {
    const page = new TasksPage(nodes());
    page.nodes.project.value = "p1";
    await page.load();
    const heads = page.nodes.board.findAll("tasksContextHead");
    assert.match(heads[0].textContent, /Chat one/);
    assert.match(heads[1].textContent, /Без контекста/);
    assert.ok(heads.every((head) => head.textContent.trim()), "every project group header is non-empty");
    page.setView("list");
    const rows = page.nodes.listRows.findAll("tasksContextRow");
    assert.ok(rows.every((row) => row.textContent.trim()), "every project list header is non-empty");
    assert.match(rows.at(-1).textContent, /Без контекста/);
  } finally {
    history.cleanup();
  }
});
