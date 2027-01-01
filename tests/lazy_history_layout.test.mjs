import { test } from "node:test";
import assert from "node:assert/strict";
import { GUTTER, PAD, areaPath } from "../apps/web_chat/js/lazy/timeline.js";
import { historyLayout, visibleSteps } from "../apps/web_chat/js/lazy/history.js";

const NOW = 1_700_000_000;
const WEEK = 7 * 86400;

// -- the span behind now ------------------------------------------------------------------------
test("the span runs from since to now, left to right", () => {
  const geometry = historyLayout({ since: NOW - WEEK, now: NOW, width: 960 });
  assert.equal(geometry.start, NOW - WEEK);
  assert.equal(geometry.end, NOW);
  assert.equal(geometry.x(NOW - WEEK), GUTTER);
  assert.equal(geometry.x(NOW), GUTTER + geometry.inner);
  assert.equal(geometry.width, GUTTER + geometry.inner + PAD);
});

test("a moment outside the span is pinned to its edge, never drawn outside", () => {
  const geometry = historyLayout({ since: NOW - WEEK, now: NOW, width: 960 });
  assert.equal(geometry.x(NOW - WEEK - 86400), GUTTER);
  assert.equal(geometry.x(NOW + 86400), GUTTER + geometry.inner);
});

test("the days behind are the ticks: one per local midnight", () => {
  const geometry = historyLayout({ since: NOW - WEEK, now: NOW, width: 960 });
  assert.ok(geometry.days.length >= 6 && geometry.days.length <= 8);
  for (const day of geometry.days) {
    assert.ok(day > geometry.start && day < geometry.end);
  }
});

// -- the steps ---------------------------------------------------------------------------------
test("a step outside the span is dropped; one crossing an edge is clipped", () => {
  const geometry = historyLayout({ since: NOW - WEEK, now: NOW, width: 960 });
  const steps = [
    { task_id: "t1", step_id: "s1", start: NOW - 2 * 3600, end: NOW - 3600 },
    { task_id: "t1", step_id: "s2", start: NOW - WEEK - 7200, end: NOW - WEEK - 3600 },
    { task_id: "t1", step_id: "s3", start: NOW - WEEK - 3600, end: NOW - WEEK + 600 },
    { task_id: "t1", step_id: "s4", start: NOW - 600, end: NOW + 600 },
  ];
  const visible = visibleSteps(steps, geometry);
  assert.deepEqual(visible.map((step) => step.step_id), ["s1", "s3", "s4"]);
  assert.equal(visible[1].from, geometry.start);
  assert.equal(visible[2].to, geometry.end);
});

test("nothing to draw is an empty list, not a crash", () => {
  const geometry = historyLayout({ since: NOW - WEEK, now: NOW, width: 960 });
  assert.deepEqual(visibleSteps(undefined, geometry), []);
  assert.deepEqual(visibleSteps([], geometry), []);
});

// -- the curves --------------------------------------------------------------------------------
test("an area path follows the reported use and closes on the baseline", () => {
  const geometry = historyLayout({ since: NOW - WEEK, now: NOW, width: 960 });
  const path = areaPath([NOW - WEEK, NOW], [0, 50], null, geometry.x, 100, 50);
  assert.match(path, /^M/);
  assert.match(path, /Z$/);
  assert.equal((path.match(/L/g) || []).length, 3);
});

test("no readings draw no path at all", () => {
  const geometry = historyLayout({ since: NOW - WEEK, now: NOW, width: 960 });
  assert.equal(areaPath([], [], null, geometry.x, 100, 50), "");
});

// -- the picture -------------------------------------------------------------------------------
test("a three-window subscription draws three rows and its steps", async () => {
  const { installFakeDom } = await import("./fake_dom.mjs");
  installFakeDom();
  const { drawHistory } = await import("../apps/web_chat/js/lazy/history.js");
  const now = NOW;
  const state = {
    now,
    tasks: [{ id: "t1", title: "Проверить сборку", steps: [{ id: "s1", kind: "verify" }] }],
    history: {
      now, since: now - WEEK, span: WEEK, runs: 2, tokens: 500,
      steps: [
        { task_id: "t1", step_id: "s1", start: now - 3 * 3600, end: now - 2 * 3600, tokens: 300, outcome: "answered", source: "measured", used: { rolling: 4 } },
        { task_id: "t1", step_id: "s1", start: now - 600, end: now - 300, tokens: 200, outcome: "failed", source: "estimated", used: { weekly: 2 } },
      ],
      windows: {
        rolling: { label: "5-hour window", curve: { t: [now - WEEK, now - 3600], used: [0, 40] }, spent: 4, observed: 2 },
        weekly: { label: "Weekly limit", curve: { t: [now - WEEK, now], used: [10, 22] }, spent: 2, observed: 2 },
        monthly: { label: "Monthly limit", curve: { t: [], used: [] }, spent: 0, observed: 0 },
      },
    },
  };
  const svg = drawHistory(state, 960);
  assert.equal(svg.tagName.toLowerCase(), "svg");
  assert.ok(svg.classList.contains("tl--history"));

  const all = [];
  const walk = (node) => {
    for (const child of node.childNodes || []) {
      all.push(child);
      walk(child);
    }
  };
  walk(svg);

  const rows = all.filter((node) => node.getAttribute?.("data-window"));
  assert.deepEqual(rows.map((row) => row.getAttribute("data-window")), ["rolling", "weekly", "monthly"]);
  const blocks = all.filter((node) => node.classList?.contains("tl__step--past"));
  assert.equal(blocks.length, 2);
  assert.ok(blocks[1].classList.contains("is-failed"));
});

test("an empty week says so instead of drawing nothing", async () => {
  const { installFakeDom } = await import("./fake_dom.mjs");
  installFakeDom();
  const { drawHistory } = await import("../apps/web_chat/js/lazy/history.js");
  const svg = drawHistory({ now: NOW, tasks: [], history: { now: NOW, since: NOW - WEEK, steps: [], windows: {} } }, 960);
  const texts = [];
  const walk = (node) => {
    for (const child of node.childNodes || []) {
      if (typeof child.data === "string") texts.push(child.data);
      walk(child);
    }
  };
  walk(svg);
  assert.ok(texts.some((text) => text.includes("Nothing ran")));
});
