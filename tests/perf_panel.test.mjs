/**
 * Performance & Regressions in the #admin drawer (web_chat/js/accounts/perf.js):
 * the arithmetic the charts are drawn from, the build verdicts, and the panel
 * itself over the fake DOM with the API stubbed.
 */

import { test } from "node:test";
import assert from "node:assert/strict";
import {
  areaPath,
  bounds,
  buildDelta,
  buildRows,
  buildVerdict,
  chartGeometry,
  chartSpan,
  compareBuilds,
  eventMarkers,
  healthLabel,
  healthTone,
  linePath,
  mib,
  mibFromBytes,
  millis,
  perHour,
  points2d,
  shortCommit,
  signedMib,
  windowSeconds,
} from "../apps/web_chat/js/accounts/perf.js";

const NOW = 1_700_000_000;

// -- the numbers as a person reads them ---------------------------------------
test("memory and latency read in the unit that fits", () => {
  assert.equal(mib(812), "812 MB");
  assert.equal(mib(812.44), "812 MB");
  assert.equal(mib(12.345), "12.3 MB");
  assert.equal(mib(2048), "2 GB");
  assert.equal(mib(null), "—");
  assert.equal(mibFromBytes(64 * 1024 * 1024), "64 MB");
  assert.equal(millis(12.345), "12.3 ms");
  assert.equal(millis(2244), "2.2 s");
  assert.equal(millis(undefined), "—");
});

test("a slope and a change between builds carry their sign", () => {
  assert.equal(perHour(31.2), "+31.2 MB/h");
  assert.equal(perHour(-4), "-4 MB/h");
  assert.equal(perHour(0), "flat");
  assert.equal(signedMib(120), "+120 MB");
  assert.equal(signedMib(-8), "-8 MB");
  assert.equal(signedMib(0.2), "no change");
  assert.equal(signedMib(null), "");
});

test("a commit in a cell is short, and unknown is said so", () => {
  assert.equal(shortCommit("f244d18a9b1c2d3e4f"), "f244d18");
  assert.equal(shortCommit("f244d18"), "f244d18");
  assert.equal(shortCommit(""), "unknown");
  assert.equal(shortCommit(null), "unknown");
});

test("the verdict word and its tone agree", () => {
  assert.equal(healthLabel("ok"), "Stable");
  assert.equal(healthLabel("warn"), "Warning");
  assert.equal(healthLabel("regression"), "Regression");
  assert.equal(healthTone("regression"), "danger");
  assert.equal(healthTone("warn"), "warn");
  assert.equal(healthTone("ok"), "ok");
  assert.equal(healthTone(undefined), "muted");
});

test("a window is a span, and an unknown one is a day", () => {
  assert.equal(windowSeconds("1h"), 3600);
  assert.equal(windowSeconds("30d"), 30 * 86400);
  assert.equal(windowSeconds("nonsense"), 86400);
});

// -- the shared time axis -----------------------------------------------------
test("the span runs from the window's start to now, left to right", () => {
  const span = chartSpan({ window: "24h", now: NOW, width: 640 });
  assert.equal(span.from, NOW - 86400);
  assert.equal(span.to, NOW);
  assert.equal(span.x(span.from), span.plot.left);
  assert.equal(span.x(span.to), span.plot.right);
});

test("a moment outside the span is pinned to its edge, never drawn outside", () => {
  const span = chartSpan({ window: "1h", now: NOW, width: 640 });
  assert.equal(span.x(NOW - 7200), span.plot.left);
  assert.equal(span.x(NOW + 7200), span.plot.right);
});

test("the axis carries four ticks, oldest first", () => {
  const geometry = chartGeometry({ window: "7d", now: NOW, width: 640, keys: [] });
  assert.equal(geometry.ticks.length, 4);
  assert.equal(geometry.ticks[0].anchor, "start");
  assert.equal(geometry.ticks[3].anchor, "end");
  assert.ok(geometry.ticks[1].t > geometry.ticks[0].t);
  assert.ok(geometry.ticks[1].t < geometry.ticks[2].t);
});

test("a flat series still has a scale instead of dividing by zero", () => {
  const low = bounds([7, 7, 7]);
  assert.ok(low.high > low.low);
  const geometry = chartGeometry({
    window: "1h", now: NOW, width: 640, keys: ["rss_mb"], series: { rss_mb: [{ t: NOW - 10, v: 400 }] },
  });
  assert.ok(Number.isFinite(geometry.y(400)));
  assert.ok(geometry.plot.top <= geometry.y(400) && geometry.y(400) <= geometry.plot.bottom);
});

test("a range near zero starts at zero; one far above it does not", () => {
  assert.deepEqual(bounds([0, 4, 9]).low, 0);
  assert.ok(bounds([400, 460]).low > 300);
  assert.deepEqual(bounds([]), { low: 0, high: 1 });
});

test("the gridlines span the plot from the top value down", () => {
  const geometry = chartGeometry({
    window: "1h", now: NOW, width: 640, keys: ["rss_mb"],
    series: { rss_mb: [{ t: NOW - 10, v: 100 }, { t: NOW, v: 200 }] },
    format: (value) => `${Math.round(value)}`,
  });
  assert.equal(geometry.gridlines.length, 3);
  assert.equal(geometry.gridlines[0].y, geometry.plot.top);
  assert.equal(geometry.gridlines[2].y, geometry.plot.bottom);
  assert.ok(Number(geometry.gridlines[0].label) > Number(geometry.gridlines[2].label));
});

// -- the lines ----------------------------------------------------------------
test("readings become a polyline; none is no path at all", () => {
  const geometry = chartGeometry({ window: "1h", now: NOW, width: 640, keys: [] });
  assert.equal(linePath([], geometry), "");
  assert.equal(linePath(undefined, geometry), "");
  const path = linePath([{ t: NOW - 600, v: 10 }, { t: NOW - 300, v: 20 }, { t: NOW, v: 15 }], geometry);
  assert.match(path, /^M/);
  assert.equal((path.match(/L/g) || []).length, 2);
});

test("a single reading is a dot, not a line across time it never measured", () => {
  const geometry = chartGeometry({ window: "1h", now: NOW, width: 640, keys: [] });
  const path = linePath([{ t: NOW, v: 10 }], geometry);
  assert.match(path, /^M/);
  assert.ok(!path.includes("L") || path.includes("l0.01"));
  assert.match(areaPath([{ t: NOW, v: 10 }], geometry), /^M.*Z$/);
});

test("an area closes on the baseline and skips what is not a number", () => {
  const geometry = chartGeometry({ window: "1h", now: NOW, width: 640, keys: [] });
  assert.equal(areaPath([], geometry), "");
  const path = areaPath([{ t: NOW - 600, v: 10 }, { t: NOW - 300, v: null }, { t: NOW, v: 30 }], geometry);
  assert.match(path, /^M/);
  assert.match(path, /Z$/);
  assert.equal(points2d([{ t: NOW, v: null }, { t: NOW - 5, v: 1 }], geometry).length, 1);
});

test("readings come out oldest first, whatever order they arrived in", () => {
  const geometry = chartGeometry({ window: "1h", now: NOW, width: 640, keys: [] });
  const points = points2d([{ t: NOW, v: 1 }, { t: NOW - 60, v: 2 }], geometry);
  assert.deepEqual(points.map((point) => point.v), [2, 1]);
});

// -- the markers --------------------------------------------------------------
test("only the events inside the span become markers, each with its tooltip", () => {
  const geometry = chartGeometry({ window: "1h", now: NOW, width: 640, keys: [] });
  const markers = eventMarkers(
    [
      { ts: NOW - 7200, kind: "deploy", title: "Deploy before the span" },
      { ts: NOW - 600, kind: "deploy", title: "Deploy e0a1b2c", build_commit: "e0a1b2c" },
      { ts: NOW - 120, kind: "trim", title: "Trim", detail: "freed 32 MB" },
      { ts: NOW, kind: "regression", title: "Idle RSS grew" },
    ],
    geometry,
  );
  assert.deepEqual(markers.map((marker) => marker.kind), ["deploy", "trim", "regression"]);
  assert.match(markers[0].title, /Deploy e0a1b2c · e0a1b2c/);
  assert.match(markers[1].title, /freed 32 MB/);
  assert.ok(markers[0].x >= geometry.plot.left && markers[0].x <= geometry.plot.right);
});

// -- one build against the one before it --------------------------------------
const build = (overrides = {}) => ({
  build_commit: "f244d18",
  first_seen: NOW - 1000,
  sample_count: 30,
  uptime_sec: 3600,
  idle_rss_mb: 400,
  peak_rss_mb: 520,
  chat_list_p95_ms: 10,
  chat_open_p95_ms: 20,
  chat_step_p95_ms: 90,
  loop_lag_p95_ms: 12,
  restarts: 0,
  ...overrides,
});

test("a build within its predecessor's range raises nothing", () => {
  assert.deepEqual(compareBuilds(build(), build({ build_commit: "old", idle_rss_mb: 390 })), []);
  assert.deepEqual(compareBuilds(null, build()), []);
});

test("memory that grew past the thresholds is a regression, with the delta said", () => {
  const found = compareBuilds(build({ idle_rss_mb: 430 }), build({ idle_rss_mb: 300 }));
  assert.equal(found.length, 1);
  assert.equal(found[0].metric, "idle_rss");
  assert.match(found[0].detail, /\+130 MB/);
});

test("a small growth is noise, not a regression", () => {
  assert.deepEqual(compareBuilds(build({ idle_rss_mb: 400 }), build({ idle_rss_mb: 300 })), []);
});

test("latency must both double and add fifteen milliseconds", () => {
  const doubled = compareBuilds(build({ chat_open_p95_ms: 41 }), build({ chat_open_p95_ms: 20 }));
  assert.deepEqual(doubled.map((issue) => issue.metric), ["chat_open_p95_ms"]);
  assert.match(doubled[0].detail, /\+21 ms/);
  assert.deepEqual(compareBuilds(build({ chat_open_p95_ms: 34 }), build({ chat_open_p95_ms: 20 })), []);
});

test("an event loop that lags both long and suddenly is called out", () => {
  assert.deepEqual(compareBuilds(build({ loop_lag_p95_ms: 26 }), build({ loop_lag_p95_ms: 10 })).map((issue) => issue.metric), ["loop_lag_p95_ms"]);
  assert.deepEqual(compareBuilds(build({ loop_lag_p95_ms: 30 }), build({ loop_lag_p95_ms: 20 })), []);
});

test("builds line up newest first, each with the one it is judged against", () => {
  const rows = buildRows(
    [build({ build_commit: "old", first_seen: NOW - 9000 }), build({ build_commit: "f244d18", first_seen: NOW - 1000 })],
    "f244d18",
  );
  assert.deepEqual(rows.map((row) => row.build.build_commit), ["f244d18", "old"]);
  assert.equal(rows[0].current, true);
  assert.equal(rows[0].baseline.build_commit, "old");
  assert.equal(rows[1].baseline, null);
  assert.deepEqual(rows[1].issues, []);
  assert.deepEqual(buildRows(undefined, "x"), []);
});

test("the delta of a build against the one before it is what the pill shows", () => {
  const builds = [build({ idle_rss_mb: 430 }), build({ build_commit: "old", first_seen: NOW - 9000, idle_rss_mb: 300 })];
  assert.equal(buildDelta(builds, "f244d18", "idle_rss_mb"), 130);
  assert.equal(buildDelta(builds.slice(0, 1), "f244d18", "idle_rss_mb"), null);
  assert.equal(buildDelta([], "f244d18", "idle_rss_mb"), null);
});

test("the verdict cell says stable, regressed, or that there is nothing to compare", () => {
  assert.equal(buildVerdict({ issues: [], baseline: null }).text, "first build");
  assert.equal(buildVerdict({ issues: [], current: true, baseline: {} }).text, "stable, current");
  const one = buildVerdict({ issues: [{ label: "Idle RSS", detail: "+130 MB" }], baseline: {} });
  assert.equal(one.text, "1 regression");
  assert.equal(one.tone, "danger");
  assert.match(one.title, /Idle RSS: \+130 MB/);
  assert.equal(buildVerdict({ issues: [{}, {}], baseline: {} }).text, "2 regressions");
});

// -- the panel over the page ---------------------------------------------------

/** The answer GET /api/admin/perf gives a page that just opened. */
function perfData(window = "24h") {
  // The charts are drawn against the clock the panel reads now, not the fixed test one.
  const now = Math.round(Date.now() / 1000);
  const series = {
    rss_mb: [{ t: now - 120, v: 430 }, { t: now, v: 431 }],
    pss_mb: [{ t: now - 120, v: 300 }, { t: now, v: 302 }],
    idle_rss_mb: [{ t: now - 120, v: 380 }, { t: now, v: 381 }],
    chat_list_p95_ms: [{ t: now - 120, v: 8 }, { t: now, v: 9 }],
    chat_open_p95_ms: [{ t: now - 120, v: 20 }, { t: now, v: 21 }],
    chat_step_p95_ms: [{ t: now - 120, v: 88 }, { t: now, v: 90 }],
    loop_lag_p95_ms: [{ t: now - 120, v: 11 }, { t: now, v: 12.5 }],
    db_total_mb: [{ t: now - 120, v: 812 }, { t: now, v: 813 }],
    wal_total_mb: [{ t: now - 120, v: 12 }, { t: now, v: 13 }],
  };
  return {
    window,
    current_build: "f244d18",
    health: {
      status: "warn",
      headline: "Idle RSS is climbing.",
      regressions: [{
        kind: "memory_drift", severity: "warn", metric: "idle_rss",
        title: "Idle RSS is climbing", detail: "+31.0 MiB/h over the last six hours (R² 0.81)",
      }],
      memory_slope_mb_h: 31,
      baseline_commit: "e0a1b2c",
    },
    kpis: {
      rss_mb: 431.5, pss_mb: 302, idle_rss_mb: 381, peak_rss_mb: 520,
      loop_lag_p95_ms: 12.5, loop_lag_max_ms: 30,
      chat_list_p95_ms: 9, chat_open_p95_ms: 21, chat_step_p95_ms: 90,
      db_total_mb: 813, wal_total_mb: 13,
      chats_hot: 2, chats_known: 9, spaces_alive: 3, active_turns: 0,
      sample_count: 42, last_sample_ts: now,
    },
    series,
    events: [{ id: 1, ts: now - 600, kind: "deploy", build_commit: "e0a1b2c", title: "Deploy e0a1b2c", detail: null }],
    builds: [
      build({ build_commit: "f244d18", first_seen: NOW - 1000, uptime_sec: 3720, sample_count: 42, idle_rss_mb: 381 }),
      build({ build_commit: "e0a1b2c", first_seen: NOW - 90000, uptime_sec: 86400, sample_count: 900, idle_rss_mb: 300 }),
    ],
    runtime: null,
  };
}

const byText = (root, className, text) =>
  root.querySelectorAll(`.${className}`).find((node) => node.textContent === text) ?? null;

test("the panel draws the verdict, the four numbers and the three charts", async () => {
  const { installFakeDom } = await import("./fake_dom.mjs");
  installFakeDom();
  const { api } = await import("../apps/web_chat/js/net/api.js");
  const { h } = await import("../apps/web_chat/js/lib/dom.js");
  const { PerfPanel } = await import("../apps/web_chat/js/accounts/perf.js");

  api.adminPerf = async (window) => perfData(window);
  const root = h("section.card.adminPerf");
  const panel = new PerfPanel({ root });
  await panel.refresh();

  const banner = root.find("adminPerf__banner");
  assert.equal(banner.dataset.tone, "warn");
  assert.equal(root.find("adminPerf__badge").textContent, "Warning");
  assert.match(root.find("adminPerf__headline").textContent, /Idle RSS is climbing/);
  assert.equal(root.findAll("adminPerf__causes").length, 1);
  assert.match(root.find("adminPerf__causes").textContent, /\+31.0 MiB\/h/);
  assert.match(root.textContent, /Compared with build e0a1b2c/);

  assert.equal(root.findAll("adminPerf__pill").length, 4);
  assert.match(root.findAll("adminPerf__pill")[0].textContent, /RAM · RSS \/ idle.*432 MB.*idle 381 MB.*\+81 MB vs previous build.*\+31 MB\/h.*2\/9 hot chats/s);
  assert.match(root.findAll("adminPerf__pill")[1].textContent, /API p95 · list.*9 ms.*open 21 ms · step 90 ms/);
  assert.match(root.findAll("adminPerf__pill")[3].textContent, /Storage & WAL.*813 MB.*WAL 13 MB/);

  assert.equal(root.findAll("adminPerf__chart").length, 3);
  assert.equal(root.findAll("adminPerf__marker").length, 3);
  assert.ok(root.findAll("adminPerf__dot").length >= 6);
  assert.equal(root.findAll("adminPerf__builds").length, 0);
  panel.stop();
});

test("the Builds switch replaces the charts with the comparison table", async () => {
  const { installFakeDom } = await import("./fake_dom.mjs");
  installFakeDom();
  const { api } = await import("../apps/web_chat/js/net/api.js");
  const { h } = await import("../apps/web_chat/js/lib/dom.js");
  const { PerfPanel } = await import("../apps/web_chat/js/accounts/perf.js");

  api.adminPerf = async (window) => perfData(window);
  const root = h("section.card.adminPerf");
  const panel = new PerfPanel({ root });
  await panel.refresh();

  byText(root, "adminPerf__option", "Builds").click();
  assert.equal(root.findAll("adminPerf__chart").length, 0);
  const table = root.find("adminPerf__builds");
  assert.ok(table);
  assert.equal(table.querySelectorAll("tbody")[0].querySelectorAll("tr").length, 2);
  assert.equal(table.querySelectorAll("thead")[0].querySelectorAll("th").length, 10);
  assert.match(table.textContent, /f244d18/);
  assert.match(table.textContent, /current/);
  assert.match(table.textContent, /62m · 42/);
  // The current build grew 81 MB at rest: below the threshold, so both are stable.
  assert.match(table.textContent, /stable/);

  byText(root, "adminPerf__option", "Timeline").click();
  assert.equal(root.findAll("adminPerf__chart").length, 3);
  assert.equal(root.findAll("adminPerf__builds").length, 0);
  panel.stop();
});

test("another window is another read of the same view", async () => {
  const { installFakeDom } = await import("./fake_dom.mjs");
  installFakeDom();
  const { api } = await import("../apps/web_chat/js/net/api.js");
  const { h } = await import("../apps/web_chat/js/lib/dom.js");
  const { PerfPanel } = await import("../apps/web_chat/js/accounts/perf.js");

  const asked = [];
  api.adminPerf = async (window) => {
    asked.push(window);
    return perfData(window);
  };
  const root = h("section.card.adminPerf");
  const panel = new PerfPanel({ root });
  await panel.refresh();
  assert.deepEqual(asked, ["24h"]);

  byText(root, "adminPerf__option", "7d").click();
  await new Promise((resolve) => setTimeout(resolve, 0));
  assert.deepEqual(asked, ["24h", "7d"]);
  assert.equal(panel.window, "7d");
  assert.match(root.textContent, /window 7d/);
  panel.stop();
});

test("trim asks the server, says what it freed and reads again", async () => {
  const { installFakeDom } = await import("./fake_dom.mjs");
  installFakeDom();
  const { api } = await import("../apps/web_chat/js/net/api.js");
  const { h } = await import("../apps/web_chat/js/lib/dom.js");
  const { PerfPanel } = await import("../apps/web_chat/js/accounts/perf.js");

  let trimmed = 0;
  let reads = 0;
  api.adminPerf = async (window) => {
    reads++;
    return perfData(window);
  };
  api.trimServerMemory = async () => {
    trimmed++;
    return { ok: true, freed_bytes: 32 * 1024 * 1024, rss_before: 431 * 1024 * 1024, rss_after: 399 * 1024 * 1024 };
  };
  const root = h("section.card.adminPerf");
  const panel = new PerfPanel({ root });
  await panel.refresh();

  byText(root, "btn", "Trim memory & WAL").click();
  await new Promise((resolve) => setTimeout(resolve, 0));
  await new Promise((resolve) => setTimeout(resolve, 0));
  assert.equal(trimmed, 1);
  assert.equal(reads, 2);
  assert.match(root.textContent, /Trimmed: 32 MB freed · RSS 399 MB/);
  panel.stop();
});

test("the drawer's timer starts on open, stops on close, and a closed panel takes no answer", async () => {
  const { installFakeDom } = await import("./fake_dom.mjs");
  installFakeDom();
  const { api } = await import("../apps/web_chat/js/net/api.js");
  const { h } = await import("../apps/web_chat/js/lib/dom.js");
  const { PerfPanel } = await import("../apps/web_chat/js/accounts/perf.js");

  api.adminPerf = async (window) => perfData(window);
  const root = h("section.card.adminPerf");
  const panel = new PerfPanel({ root });

  panel.start();
  assert.ok(panel.timer != null);
  await new Promise((resolve) => setTimeout(resolve, 0));
  panel.stop();
  assert.equal(panel.timer, null);

  // An answer that lands after the drawer closed must not touch the page.
  let finish;
  api.adminPerf = () => new Promise((resolve) => { finish = resolve; });
  const pending = panel.refresh();
  panel.stop();
  finish(perfData("1h"));
  await pending;
  assert.equal(panel.data.window, "24h");
});

test("a failed read says so instead of leaving an empty card", async () => {
  const { installFakeDom } = await import("./fake_dom.mjs");
  installFakeDom();
  const { api } = await import("../apps/web_chat/js/net/api.js");
  const { h } = await import("../apps/web_chat/js/lib/dom.js");
  const { PerfPanel } = await import("../apps/web_chat/js/accounts/perf.js");

  api.adminPerf = async () => {
    throw new Error("GET /api/admin/perf failed (500)");
  };
  const root = h("section.card.adminPerf");
  const panel = new PerfPanel({ root });
  await panel.refresh();

  assert.match(root.textContent, /failed \(500\)/);
  assert.equal(root.find("adminPerf__note").dataset.tone, "error");
  assert.ok(root.textContent.includes("Performance & Regressions"));
  panel.stop();
});