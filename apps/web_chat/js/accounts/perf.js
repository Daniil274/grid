/**
 * Performance & Regressions: the Server card's second half (web_chat/perf_monitor.py).
 *
 * One verdict first - this build against the previous stable one, and this
 * instance against its own drift - then four numbers, then one of two views:
 *
 * - Timeline: three hand-drawn SVGs on one time axis (memory against its idle
 *   baseline, p95 latencies against the event loop's lag, the databases and
 *   their WAL), with the deploys, restarts, trims and regressions that happened
 *   inside the span drawn as markers. Every chart is drawn from the samples the
 *   server kept, so one or two points right after a start still read.
 * - Builds: one row per build the server ever ran, the current one highlighted,
 *   a verdict per row against the build before it.
 *
 * Only the chosen view is in the DOM: the switch is a switch, not a pile of
 * hidden panels. The drawer polls this while it is open and stops when it closes.
 *
 * The arithmetic (`chartGeometry`, `linePath`, `areaPath`, `eventMarkers`,
 * `compareBuilds`, `buildRows`, `buildVerdict`) is plain functions: testable
 * without a DOM.
 */

import { h, replace } from "../lib/dom.js";
import { api } from "../net/api.js";
import { duration } from "../lib/format.js";
import { toast } from "../ui/toast.js";

const SVG = "http://www.w3.org/2000/svg";
const MIB = 1024 * 1024;

/** The windows the page offers, and how long each is. */
export const WINDOWS = ["1h", "24h", "7d", "30d"];
const WINDOW_SECONDS = { "1h": 3600, "24h": 86400, "7d": 7 * 86400, "30d": 30 * 86400 };

/** The two views; the chosen one is the only one drawn. */
const MODES = [["timeline", "Timeline"], ["builds", "Builds"]];

const REFRESH_MS = 30_000;
const CHART_HEIGHT = 118;
const CHART_PAD = { top: 14, right: 12, bottom: 18, left: 48 };
/** Above this many readings a dot per point is noise, not a tooltip. */
const MAX_DOTS = 12;

/** What a marker means, in a word. */
const MARKERS = {
  deploy: "deploy",
  restart: "restart",
  trim: "trim",
  regression: "regression",
};

// -- the numbers, as a person reads them --------------------------------------

const round = (value, digits = 1) => {
  const factor = 10 ** digits;
  return Math.round(value * factor) / factor;
};

/** MiB as the page says it: `812 MB`, `1.4 GB`, `—` for a gap. */
export function mib(value) {
  if (value == null || !Number.isFinite(+value)) return "—";
  const n = +value;
  if (Math.abs(n) >= 1024) return `${round(n / 1024, Math.abs(n) >= 10_240 ? 0 : 1)} GB`;
  return `${Math.abs(n) >= 100 ? Math.round(n) : round(n)} MB`;
}

/** Bytes from the server as MiB. */
export const mibFromBytes = (bytes) => (bytes == null ? "—" : mib(bytes / MIB));

/** Milliseconds as the page says them: `12 ms`, `1.4 s`, `—`. */
export function millis(value) {
  if (value == null || !Number.isFinite(+value)) return "—";
  const n = +value;
  if (Math.abs(n) >= 1000) return `${round(n / 1000)} s`;
  return `${Math.abs(n) >= 100 ? Math.round(n) : round(n)} ms`;
}

/** A slope: `+12.3 MB/h`, `-4 MB/h`, `—` when it is not significant. */
export function perHour(value) {
  if (value == null || !Number.isFinite(+value)) return "—";
  const n = +value;
  if (!n) return "flat";
  return `${n > 0 ? "+" : "-"}${mib(Math.abs(n))}/h`;
}

/** What the pill says about a change between builds: `+120 MB`, `-8 MB`. */
export function signedMib(value) {
  if (value == null || !Number.isFinite(+value)) return "";
  const n = +value;
  if (Math.abs(n) < 0.5) return "no change";
  return `${n > 0 ? "+" : "-"}${mib(Math.abs(n))}`;
}

/** A commit as the tables show it: short enough to sit in a cell. */
export function shortCommit(commit) {
  const text = String(commit ?? "").trim();
  if (!text || text === "unknown") return "unknown";
  return text.length > 10 ? text.slice(0, 7) : text;
}

/** The status word of the health banner. */
export function healthLabel(status) {
  if (status === "regression") return "Regression";
  if (status === "warn") return "Warning";
  if (status === "ok") return "Stable";
  return "Unknown";
}

/** The banner's tone: the same word the styles know. */
export function healthTone(status) {
  if (status === "regression") return "danger";
  if (status === "warn") return "warn";
  if (status === "ok") return "ok";
  return "muted";
}

// -- the time axis ------------------------------------------------------------

/** The length of a window in seconds; an unknown name is a day. */
export function windowSeconds(name) {
  return WINDOW_SECONDS[name] ?? WINDOW_SECONDS["24h"];
}

const clamp = (value, low, high) => Math.min(Math.max(value, low), high);

/** The span of a window: `from` to `to`, and where a moment sits in it. */
export function chartSpan({ window = "24h", now, width = 640 }) {
  const to = Math.round(now ?? Date.now() / 1000);
  const from = to - windowSeconds(window);
  const inner = Math.max(40, width - CHART_PAD.left - CHART_PAD.right);
  return {
    from,
    to,
    width,
    inner,
    plot: {
      left: CHART_PAD.left,
      right: CHART_PAD.left + inner,
      top: CHART_PAD.top,
      bottom: CHART_HEIGHT - CHART_PAD.bottom,
    },
    x: (t) => CHART_PAD.left + ((clamp(t, from, to) - from) / Math.max(1, to - from)) * inner,
  };
}

/** A low..high range a chart can read: zero-based when the values are near it. */
export function bounds(values) {
  const finite = (values || []).filter((value) => Number.isFinite(value));
  if (!finite.length) return { low: 0, high: 1 };
  let low = Math.min(...finite);
  let high = Math.max(...finite);
  if (high === low) {
    // One reading is a flat line, not a division by zero.
    const room = Math.max(1, Math.abs(low) * 0.1);
    low = low > 0 ? Math.max(0, low - room) : low - room;
    high += room;
    return { low, high };
  }
  if (low >= 0 && low < high * 0.5) low = 0;
  const pad = (high - low) * 0.08;
  return { low: low > 0 ? Math.max(0, low - pad) : low, high: high + pad };
}

const tickAnchor = (index, last) => (index === 0 ? "start" : index === last ? "end" : "middle");

function tickLabel(seconds, window) {
  const date = new Date(seconds * 1000);
  if (window === "1h" || window === "24h") {
    return date.toLocaleTimeString(undefined, { hour: "2-digit", minute: "2-digit" });
  }
  return date.toLocaleDateString(undefined, { day: "2-digit", month: "short" });
}

/**
 * Everything a chart needs: the shared time axis, its own vertical scale (the
 * keys it draws), the readable gridlines and the four ticks under the axis.
 * @param {{series?: object, keys?: string[], window?: string, now?: number,
 *          width?: number, format?: (value: number) => string}} spec
 */
export function chartGeometry({
  series = {},
  keys = [],
  window = "24h",
  now,
  width = 640,
  format = (value) => String(value),
} = {}) {
  const span = chartSpan({ window, now, width });
  const values = [];
  for (const key of keys) {
    for (const point of series[key] || []) {
      if (Number.isFinite(point?.v)) values.push(point.v);
    }
  }
  const { low, high } = bounds(values);
  const { plot } = span;
  const room = Math.max(1e-6, high - low);
  const y = (value) => plot.bottom - ((clamp(value, low, high) - low) / room) * (plot.bottom - plot.top);
  const ticks = [];
  for (let index = 0; index <= 3; index++) {
    const t = span.from + ((span.to - span.from) * index) / 3;
    ticks.push({ t, x: span.x(t), label: tickLabel(t, window), anchor: tickAnchor(index, 3) });
  }
  const gridlines = [high, (high + low) / 2, low].map((value, index) => ({
    value,
    label: format(value),
    y: plot.top + ((plot.bottom - plot.top) * index) / 2,
  }));
  return { ...span, height: CHART_HEIGHT, low, high, y, ticks, gridlines };
}

/** The finite readings of *list* in pixels, oldest first. */
export function points2d(list, geometry) {
  return (list || [])
    .filter((point) => Number.isFinite(point?.t) && Number.isFinite(point?.v))
    .map((point) => ({ t: point.t, v: point.v, x: geometry.x(point.t), y: geometry.y(point.v) }))
    .sort((a, b) => a.t - b.t);
}

/** A polyline through the readings; "" when there are none. */
export function linePath(list, geometry) {
  const points = points2d(list, geometry);
  if (!points.length) return "";
  if (points.length === 1) {
    // One reading is a dot, not a line across time it did not measure.
    return `M${round(points[0].x, 2)} ${round(points[0].y, 2)}l0.01 0`;
  }
  return points
    .map((point, index) => `${index ? "L" : "M"}${round(point.x, 2)} ${round(point.y, 2)}`)
    .join("");
}

/** A filled area under the readings, closed on the baseline; "" when none. */
export function areaPath(list, geometry) {
  const points = points2d(list, geometry);
  if (!points.length) return "";
  const bottom = geometry.plot.bottom;
  if (points.length === 1) {
    // The gap between readings is unknown: a thin bar marks the one there is.
    const point = points[0];
    const x0 = round(point.x - 3, 2);
    const x1 = round(point.x + 3, 2);
    return `M${x0} ${bottom}L${x0} ${round(point.y, 2)}L${x1} ${round(point.y, 2)}L${x1} ${bottom}Z`;
  }
  const body = points.map((point) => `L${round(point.x, 2)} ${round(point.y, 2)}`).join("");
  return `M${round(points[0].x, 2)} ${bottom}${body}L${round(points[points.length - 1].x, 2)} ${bottom}Z`;
}

/** What a marker's tooltip says: when, what, and which build it was. */
export function markerTitle(event) {
  const when = new Date((event?.ts ?? 0) * 1000).toLocaleString();
  const kind = MARKERS[event?.kind] ?? event?.kind ?? "event";
  const title = event?.title || kind;
  const commit = event?.build_commit ? ` · ${shortCommit(event.build_commit)}` : "";
  const detail = event?.detail ? ` — ${event.detail}` : "";
  return `${when} · ${title}${commit}${detail}`;
}

/**
 * The events inside the span, as vertical markers on the shared axis.
 * @returns {{x: number, kind: string, title: string}[]}
 */
export function eventMarkers(events, geometry) {
  return (events || [])
    .filter((event) => Number.isFinite(+event?.ts) && +event.ts >= geometry.from - 1 && +event.ts <= geometry.to + 1)
    .map((event) => ({
      x: geometry.x(+event.ts),
      kind: MARKERS[event.kind] ? event.kind : "deploy",
      title: markerTitle(event),
    }));
}

// -- one build against the build before it ------------------------------------

/** The thresholds the server uses (web_chat/perf_monitor.py), so the table agrees with the verdict. */
const RSS_GROWTH_MIB = 120;
const RSS_RATIO = 1.3;
const LATENCY_DELTA_MS = 15;
const LATENCY_RATIO = 2;
const LOOP_MS = 25;
const LOOP_RATIO = 2;

const LATENCY_COLUMNS = [
  ["chat_list_p95_ms", "Chat list"],
  ["chat_open_p95_ms", "Chat open"],
  ["chat_step_p95_ms", "Chat step"],
];

/**
 * The metrics that got worse from *baseline* to *build*: the same rule the
 * server judges the current build by, applied to any two rows of the table.
 * @returns {{metric: string, label: string, detail: string}[]}
 */
export function compareBuilds(build, baseline) {
  const found = [];
  if (!build || !baseline) return found;
  const idle = build.idle_rss_mb;
  const baseIdle = baseline.idle_rss_mb;
  if (Number.isFinite(idle) && Number.isFinite(baseIdle) && baseIdle > 0) {
    const growth = idle - baseIdle;
    if (growth >= RSS_GROWTH_MIB && idle >= baseIdle * RSS_RATIO) {
      found.push({ metric: "idle_rss", label: "Idle RSS", detail: `${signedMib(growth)} (${round(idle / baseIdle, 2)}×)` });
    }
  }
  for (const [key, label] of LATENCY_COLUMNS) {
    const base = baseline[key];
    const current = build[key];
    if (!Number.isFinite(base) || !Number.isFinite(current) || base <= 0) continue;
    const delta = current - base;
    if (delta >= LATENCY_DELTA_MS && current >= base * LATENCY_RATIO) {
      found.push({ metric: key, label: `${label} p95`, detail: `+${round(delta)} ms (${round(current / base, 2)}×)` });
    }
  }
  const baseLag = baseline.loop_lag_p95_ms;
  const currentLag = build.loop_lag_p95_ms;
  if (Number.isFinite(baseLag) && Number.isFinite(currentLag) && baseLag > 0
      && currentLag >= LOOP_MS && currentLag >= baseLag * LOOP_RATIO) {
    found.push({ metric: "loop_lag_p95_ms", label: "Event loop", detail: `${millis(currentLag)} vs ${millis(baseLag)}` });
  }
  return found;
}

/** The builds newest first, each with the build it is judged against. */
export function buildRows(builds, currentCommit) {
  const list = [...(builds || [])].sort((a, b) => (b.first_seen ?? 0) - (a.first_seen ?? 0));
  return list.map((build, index) => {
    const baseline = list[index + 1] ?? null;
    return {
      build,
      baseline,
      current: Boolean(currentCommit) && build.build_commit === currentCommit,
      issues: compareBuilds(build, baseline),
    };
  });
}

/** The current build's value of *field* and its change against the build before it. */
export function buildDelta(builds, currentCommit, field) {
  const rows = buildRows(builds, currentCommit);
  const row = rows.find((entry) => entry.current) ?? rows[0];
  if (!row || !row.baseline) return null;
  const now = row.build?.[field];
  const before = row.baseline?.[field];
  if (!Number.isFinite(now) || !Number.isFinite(before)) return null;
  return now - before;
}

/**
 * What the Verdict cell says for one row.
 * @returns {{tone: string, text: string, title: string}}
 */
export function buildVerdict({ issues = [], current = false, baseline = null } = {}) {
  if (!baseline) {
    return { tone: "muted", text: "first build", title: "No earlier build to compare with" };
  }
  if (issues.length) {
    return {
      tone: "danger",
      text: issues.length === 1 ? "1 regression" : `${issues.length} regressions`,
      title: issues.map((issue) => `${issue.label}: ${issue.detail}`).join("; "),
    };
  }
  return { tone: "ok", text: current ? "stable, current" : "stable", title: "Within the previous build's range" };
}

// -- the picture --------------------------------------------------------------

function s(tag, attrs = {}, ...children) {
  const node = document.createElementNS(SVG, tag);
  for (const [key, value] of Object.entries(attrs)) {
    if (value != null) node.setAttribute(key, String(value));
  }
  for (const child of children.flat()) {
    if (child == null) continue;
    node.append(typeof child === "string" ? document.createTextNode(child) : child);
  }
  return node;
}

/**
 * One chart: the shared axis, the gridlines, the event markers behind the data,
 * one area at most, up to four lines, and the legend under the title.
 *
 * @param {{geo: object, layers: {key: string, label: string, values: object[], tone: string,
 *          area?: boolean, dashed?: boolean, format?: (v: number) => string}[], markers: object[],
 *          aria: string}} spec
 */
export function drawChart({ geo, layers, markers, aria }) {
  const svg = s("svg", {
    class: "adminPerf__chart",
    width: geo.width,
    height: geo.height,
    viewBox: `0 0 ${geo.width} ${geo.height}`,
    role: "img",
    "aria-label": aria,
  });

  for (const line of geo.gridlines) {
    svg.append(
      s("line", { x1: geo.plot.left, x2: geo.plot.right, y1: line.y, y2: line.y, class: "adminPerf__grid" }),
      s("text", { x: geo.plot.left - 6, y: round(line.y + 3.5, 2), class: "adminPerf__axisValue", "text-anchor": "end" }, line.label),
    );
  }
  for (const tick of geo.ticks) {
    svg.append(s("text", { x: tick.x, y: geo.height - 4, class: "adminPerf__axisValue", "text-anchor": tick.anchor }, tick.label));
  }

  // Where the server was deployed, restarted, trimmed, or judged: behind the data.
  for (const marker of markers) {
    svg.append(
      s(
        "g",
        { class: `adminPerf__marker adminPerf__marker--${marker.kind}` },
        s("line", { x1: marker.x, x2: marker.x, y1: geo.plot.top - 2, y2: geo.plot.bottom }),
        s("path", {
          d: `M${round(marker.x - 3, 2)} ${geo.plot.top - 10}L${round(marker.x + 3, 2)} ${geo.plot.top - 10}L${round(marker.x, 2)} ${geo.plot.top - 3}Z`,
          class: "adminPerf__markerHead",
        }),
        s("title", {}, marker.title),
      ),
    );
  }

  const drawn = s("g", { class: "adminPerf__series" });
  for (const layer of layers) {
    const points = points2d(layer.values, geo);
    if (!points.length) continue;
    const path = layer.area ? areaPath(layer.values, geo) : linePath(layer.values, geo);
    if (path) {
      drawn.append(
        s("path", {
          d: path,
          class: `adminPerf__${layer.area ? "area" : "line"} adminPerf__${layer.area ? "area" : "line"}--${layer.tone}`
            + (layer.dashed ? " is-dashed" : ""),
        }, s("title", {}, `${layer.label} · ${(layer.format ?? String)(points[points.length - 1].v)} now`)),
      );
    }
    // A tooltip needs a target: dots while there are few readings, never a crowd.
    if (points.length <= MAX_DOTS) {
      for (const point of points) {
        drawn.append(
          s("circle", {
            cx: round(point.x, 2),
            cy: round(point.y, 2),
            r: 2.4,
            class: `adminPerf__dot adminPerf__dot--${layer.tone}`,
          }, s("title", {}, `${layer.label} · ${(layer.format ?? String)(point.v)} · ${new Date(point.t * 1000).toLocaleTimeString()}`)),
        );
      }
    }
  }
  svg.append(drawn);

  if (!layers.some((layer) => points2d(layer.values, geo).length)) {
    svg.append(s("text", { x: geo.plot.left + 8, y: (geo.plot.top + geo.plot.bottom) / 2, class: "adminPerf__axisValue" }, "No readings in this span yet"));
  }
  return svg;
}

// -- the panel ----------------------------------------------------------------

/**
 * The section in the #admin drawer: read once when it opens, then every thirty
 * seconds while it stays open.
 */
export class PerfPanel {
  /** @param {{root: Element}} nodes the `#admin-perf` section */
  constructor({ root } = {}) {
    this.root = root ?? null;
    this.mode = "timeline";
    this.window = "24h";
    this.data = null;
    this.note = { text: "", tone: "" };
    this.trimming = false;
    this.timer = null;
    this.token = 0;
  }

  /** The drawer opened: read now, then on every tick until it closes. */
  start() {
    this.stop();
    this.refresh();
    this.timer = setInterval(() => this.refresh(), REFRESH_MS);
  }

  /** The drawer closed: no more reads, and one already in flight is dropped. */
  stop() {
    if (this.timer != null) clearInterval(this.timer);
    this.timer = null;
    this.token++;
  }

  async refresh() {
    const token = ++this.token;
    this._say(this.data ? "" : `Reading the last ${this.window}…`);
    try {
      const data = await api.adminPerf(this.window);
      if (token !== this.token) return;
      this.data = data;
      this._render();
    } catch (error) {
      if (token !== this.token) return;
      this._say(error.message, "error");
      this._render();
    }
  }

  /** The chosen window changed: the same view, over another span. */
  async _pickWindow(name) {
    if (name === this.window) return;
    this.window = name;
    await this.refresh();
  }

  _pickMode(name) {
    if (name === this.mode) return;
    this.mode = name;
    this._render();
  }

  async _trim() {
    if (this.trimming) return;
    this.trimming = true;
    this._say("Trimming memory and folding the WAL…");
    try {
      const result = await api.trimServerMemory();
      const freed = result?.freed_bytes;
      toast(`${mibFromBytes(freed)} freed`, { tone: "success" });
      this.trimming = false;
      // The read comes first: it clears the line, so the result is said after it.
      await this.refresh();
      this._say(`Trimmed: ${mibFromBytes(freed)} freed · RSS ${mibFromBytes(result?.rss_after)}`, "ok");
      return;
    } catch (error) {
      this._say(error.message, "error");
    }
    this.trimming = false;
    this._render();
  }

  _say(text, tone = "") {
    this.note = { text: text || "", tone: tone || "" };
    this._render();
  }

  _render() {
    if (!this.root) return;
    if (!this.data) {
      replace(
        this.root,
        this._head(),
        this.note.text ? h("p.adminPerf__note", { dataset: { tone: this.note.tone }, text: this.note.text }) : null,
      );
      return;
    }
    const data = this.data;
    replace(
      this.root,
      this._head(),
      this._bar(data),
      this._banner(data),
      this._pills(data),
      this.mode === "builds" ? this._builds(data) : this._timeline(data),
      this.note.text ? h("p.adminPerf__note", { dataset: { tone: this.note.tone }, text: this.note.text }) : null,
    );
  }

  _head() {
    return h(
      "div.card__head",
      {},
      h("div", {},
        h("h3", { text: "Performance & Regressions" }),
        h("p.field__hint", {
          text: this.data
            ? `Build ${shortCommit(this.data.current_build)} · ${this.data.kpis?.sample_count ?? 0} reading(s), window ${this.window}.`
            : "How this build behaves against the one before it.",
        }),
      ),
      h("button.btn.btn--ghost.btn--xs", {
        type: "button",
        text: "Trim memory & WAL",
        disabled: this.trimming,
        title: "Hand memory back to the OS and fold the SQLite WAL down",
        on: { click: () => this._trim() },
      }),
    );
  }

  /** The two switches: which view, and over what span. Only the view chosen is drawn. */
  _bar(data) {
    const mode = h(
      "div.adminPerf__switch",
      { role: "group", "aria-label": "View" },
      MODES.map(([value, label]) =>
        h("button.adminPerf__option", {
          type: "button",
          text: label,
          class: value === this.mode ? "is-active" : "",
          "aria-pressed": value === this.mode ? "true" : "false",
          on: { click: () => this._pickMode(value) },
        }),
      ),
    );
    const span = h(
      "div.adminPerf__switch",
      { role: "group", "aria-label": "Window" },
      WINDOWS.map((name) =>
        h("button.adminPerf__option", {
          type: "button",
          text: name,
          class: name === this.window ? "is-active" : "",
          "aria-pressed": name === this.window ? "true" : "false",
          on: { click: () => this._pickWindow(name) },
        }),
      ),
    );
    return h(
      "div.adminPerf__bar",
      {},
      mode,
      h("span.adminPerf__barSpace"),
      data?.kpis?.last_sample_ts
        ? h("span.field__hint", { text: `Last reading ${new Date(data.kpis.last_sample_ts * 1000).toLocaleTimeString()}` })
        : null,
      span,
    );
  }

  /** The verdict, and the concrete reasons behind it. */
  _banner(data) {
    const health = data.health || {};
    const regressions = health.regressions || [];
    return h(
      "div.adminPerf__banner",
      { dataset: { tone: healthTone(health.status) } },
      h("span.adminPerf__badge", { text: healthLabel(health.status) }),
      h(
        "div.adminPerf__bannerText",
        {},
        h("p.adminPerf__headline", { text: health.headline || "No verdict yet." }),
        regressions.length
          ? h(
              "ul.adminPerf__causes",
              {},
              regressions.map((regression) =>
                h(
                  "li",
                  {},
                  h("strong", { text: regression.title || regression.metric || "Regression" }),
                  regression.detail ? h("span", { text: ` ${regression.detail}` }) : null,
                ),
              ),
            )
          : null,
        health.baseline_commit
          ? h("p.field__hint", { text: `Compared with build ${shortCommit(health.baseline_commit)}.` })
          : h("p.field__hint", { text: "No earlier build has enough readings to compare with yet." }),
      ),
    );
  }

  _pill(title, main, meta, tone = "") {
    return h(
      "div.adminPerf__pill",
      { dataset: { tone } },
      h("span.adminPerf__pillTitle", { text: title }),
      h("span.adminPerf__pillMain", { text: main }),
      h("span.adminPerf__pillMeta", { text: meta }),
    );
  }

  /** Four numbers: memory, the API's p95, the event loop, and the disk. */
  _pills(data) {
    const kpis = data.kpis || {};
    const health = data.health || {};
    const slope = health.memory_slope_mb_h;
    const idleDelta = buildDelta(data.builds, data.current_build, "idle_rss_mb");
    const slopeNote = Number.isFinite(slope) && Math.abs(slope) >= 1 ? ` · ${perHour(slope)}` : "";
    return h(
      "div.adminPerf__pills",
      {},
      this._pill(
        "RAM · RSS / idle",
        mib(kpis.rss_mb),
        `idle ${mib(kpis.idle_rss_mb)}${idleDelta == null ? "" : ` (${signedMib(idleDelta)} vs previous build)`}`
          + `${slopeNote} · ${kpis.chats_hot ?? 0}/${kpis.chats_known ?? 0} hot chats`,
        Number.isFinite(slope) && Math.abs(slope) >= 1 ? "warn" : "",
      ),
      this._pill("API p95 · list", millis(kpis.chat_list_p95_ms), `open ${millis(kpis.chat_open_p95_ms)} · step ${millis(kpis.chat_step_p95_ms)}`),
      this._pill(
        "Event loop lag p95",
        millis(kpis.loop_lag_p95_ms),
        `max ${millis(kpis.loop_lag_max_ms)} · ${kpis.active_turns ?? 0} active turn(s)`,
        Number.isFinite(kpis.loop_lag_p95_ms) && kpis.loop_lag_p95_ms >= LOOP_MS ? "warn" : "",
      ),
      this._pill("Storage & WAL", mib(kpis.db_total_mb), `WAL ${mib(kpis.wal_total_mb)} · ${kpis.spaces_alive ?? 0} space(s)`),
    );
  }

  _chartWidth() {
    const width = this.root?.clientWidth ?? 0;
    return Math.max(300, Math.round((width || 660) - 34));
  }

  _chart({ title, legend, keys, layers, now, aria, format }) {
    const width = this._chartWidth();
    const geo = chartGeometry({ series: this.data.series || {}, keys, window: this.window, now, width, format });
    const markers = eventMarkers(this.data.events, geo);
    return h(
      "figure.adminPerf__figure",
      {},
      h(
        "figcaption.adminPerf__caption",
        {},
        h("span.adminPerf__chartTitle", { text: title }),
        legend?.length
          ? h("span.adminPerf__legend", {}, legend.map((item) =>
              h("span.adminPerf__legendItem", { dataset: { tone: item.tone } }, h("i.adminPerf__swatch"), item.label)))
          : null,
      ),
      drawChart({ geo, layers: layers.map((layer) => ({ ...layer, values: this.data.series?.[layer.key] || [] })), markers, aria }),
    );
  }

  /** Three charts on one time axis; the markers repeat so they read on each. */
  _timeline(data) {
    const now = Math.round(Date.now() / 1000);
    const series = data.series || {};
    const memory = this._chart({
      title: "Memory",
      now,
      aria: "RSS, PSS and the idle baseline over the chosen span",
      keys: ["rss_mb", "pss_mb", "idle_rss_mb"],
      format: (value) => mib(value),
      legend: [
        { label: "RSS", tone: "rss" },
        { label: "PSS", tone: "pss" },
        { label: "Idle baseline", tone: "idle" },
      ],
      layers: [
        { key: "rss_mb", label: "RSS", tone: "rss", area: true, format: mib },
        { key: "pss_mb", label: "PSS", tone: "pss", format: mib },
        { key: "idle_rss_mb", label: "Idle baseline", tone: "idle", dashed: true, format: mib },
      ],
    });
    const latency = this._chart({
      title: "API latency p95 & event loop",
      now,
      aria: "p95 latency of the canonical routes and the event loop's lag over the chosen span",
      keys: ["chat_list_p95_ms", "chat_open_p95_ms", "chat_step_p95_ms", "loop_lag_p95_ms"],
      format: (value) => millis(value),
      legend: [
        { label: "list", tone: "list" },
        { label: "open", tone: "open" },
        { label: "step", tone: "step" },
        { label: "loop lag", tone: "loop" },
      ],
      layers: [
        { key: "chat_list_p95_ms", label: "chat.list p95", tone: "list", format: millis },
        { key: "chat_open_p95_ms", label: "chat.open p95", tone: "open", format: millis },
        { key: "chat_step_p95_ms", label: "chat.step p95", tone: "step", format: millis },
        { key: "loop_lag_p95_ms", label: "Event loop lag p95", tone: "loop", format: millis },
      ],
    });
    const storage = this._chart({
      title: "Storage & SQLite WAL",
      now,
      aria: "Total database size and the WAL beside it over the chosen span",
      keys: ["db_total_mb", "wal_total_mb"],
      format: (value) => mib(value),
      legend: [
        { label: "databases", tone: "db" },
        { label: "WAL", tone: "wal" },
      ],
      layers: [
        { key: "db_total_mb", label: "Databases", tone: "db", area: true, format: mib },
        { key: "wal_total_mb", label: "WAL", tone: "wal", format: mib },
      ],
    });
    const markers = eventMarkers(data.events, chartSpan({ window: this.window, now }));
    return h(
      "div.adminPerf__timeline",
      {},
      memory,
      latency,
      storage,
      markers.length
        ? h(
            "p.adminPerf__events",
            {},
            markers.map((marker) =>
              h("span.adminPerf__eventChip", { dataset: { kind: marker.kind }, title: marker.title },
                `${MARKERS[marker.kind]} · ${marker.title.split(" · ")[0]}`)),
          )
        : null,
    );
  }

  /** One row per build, the current one lit, each judged against the one before it. */
  _builds(data) {
    const rows = buildRows(data.builds, data.current_build);
    if (!rows.length) return h("p.pane__empty", { text: "No build has reported yet." });
    const cell = (value) => h("td", { text: value == null ? "—" : value });
    return h(
      "table.adminTable.adminPerf__builds",
      {},
      h(
        "thead",
        {},
        h("tr", {}, [
          "Build", "Uptime / samples", "Idle RSS p50", "Peak RSS",
          "chat.list p95", "chat.open p95", "chat.step p95", "Loop lag p95", "Restarts", "Verdict",
        ].map((title) => h("th", { text: title }))),
      ),
      h(
        "tbody",
        {},
        rows.map(({ build, baseline, current, issues }) => {
          const verdict = buildVerdict({ issues, current, baseline });
          const uptime = Number.isFinite(build.uptime_sec) ? duration(build.uptime_sec * 1000) : null;
          return h(
            "tr",
            { class: `${current ? "is-current" : ""}${issues.length ? " is-regression" : ""}`.trim() },
            h(
              "td",
              {},
              h("code", { text: shortCommit(build.build_commit), title: build.build_commit || "" }),
              current ? h("span.adminPerf__chip", { dataset: { tone: "current" }, text: "current" }) : null,
            ),
            cell(`${uptime || "—"} · ${build.sample_count ?? 0}`),
            cell(mib(build.idle_rss_mb)),
            cell(mib(build.peak_rss_mb)),
            cell(millis(build.chat_list_p95_ms)),
            cell(millis(build.chat_open_p95_ms)),
            cell(millis(build.chat_step_p95_ms)),
            cell(millis(build.loop_lag_p95_ms)),
            cell(String(build.restarts ?? 0)),
            h("td", {}, h("span.adminPerf__chip", { dataset: { tone: verdict.tone }, text: verdict.text, title: verdict.title })),
          );
        }),
      ),
    );
  }
}