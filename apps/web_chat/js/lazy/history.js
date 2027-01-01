/**
 * The days behind us, as one SVG - the plan chart's mirror image:
 *
 * - each step that ran, a block in its task's color, as wide as it took;
 * - each window's use, as the subscription itself reported it while the steps
 *   ran (a reset shows as the fall back to zero);
 * - what the steps took from each window in the span;
 * - now, at the right edge.
 *
 * The rows follow the subscription's own windows, so a three-window
 * subscription draws three rows here exactly as it does in the plan.
 *
 * `historyLayout` and `visibleSteps` are the arithmetic, testable without a
 * DOM; `drawHistory` builds the SVG from them.
 */

import { colorSlot, moment, points } from "./format.js";
import { GUTTER, PAD, areaPath, spanLayout } from "./timeline.js";

const SVG = "http://www.w3.org/2000/svg";
const DAYS = ["Sun", "Mon", "Tue", "Wed", "Thu", "Fri", "Sat"];
const ROWS = { axis: 26, steps: 40, window: 54, gap: 10 };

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

/** Where things go: the span behind now, and how a moment maps to x. */
export function historyLayout({ since, now, width }) {
  return spanLayout({ start: since, end: now, width });
}

/** The steps that fall inside the span at all, clipped to its edges. */
export function visibleSteps(steps, geometry) {
  return (steps || [])
    .filter((step) => step.end >= geometry.start && step.start <= geometry.end)
    .map((step) => ({
      ...step,
      from: Math.max(step.start, geometry.start),
      to: Math.min(step.end, geometry.end),
    }));
}

function pastWindowRow(name, data, geometry, y0) {
  const { x } = geometry;
  const height = ROWS.window - 8;
  const bottom = y0 + ROWS.window - 4;
  const curve = data.curve || { t: [], used: [] };
  const label = data.label || name;
  return s("g", { class: "tl__window", "data-window": name },
    s("rect", { x: GUTTER, y: bottom - height, width: geometry.inner, height, class: "tl__windowBg" }),
    s("path", { d: areaPath(curve.t, curve.used, null, x, bottom, height), class: "tl__agents" }),
    // What the steps took from this window over the span, in points.
    data.spent == null ? null : s("text", {
      x: GUTTER + geometry.inner - 6, y: y0 + 12, class: "tl__spent", "text-anchor": "end",
    }, `${points(data.spent)} pts`),
    s("text", { x: 10, y: y0 + ROWS.window / 2 + 4, class: "tl__label" }, label),
    s("title", {}, `${label} · ${curve.t.length} readings over the span`),
  );
}

/**
 * @param {object} state the page's state (GET /api/lazy)
 * @param {number} width the space to fill
 * @param {(taskId: string|null) => void} [onHover] a past step is pointed at
 */
export function drawHistory(state, width, onHover = () => {}) {
  const data = state.history || {};
  const now = data.now ?? state.now;
  const since = data.since ?? now - 7 * 86400;
  const geometry = { ...historyLayout({ since, now, width }), now };
  const { x } = geometry;
  const tasks = new Map((state.tasks || []).map((task) => [task.id, task]));
  const windows = Object.entries(data.windows || {});
  const steps = visibleSteps(data.steps, geometry);
  const top = ROWS.axis;
  const stepsY = top + 4;
  const firstY = stepsY + ROWS.steps + ROWS.gap;
  const height = firstY + Math.max(1, windows.length) * (ROWS.window + 2) + 6;

  const svg = s("svg", {
    class: "tl tl--history", width: geometry.width, height, viewBox: `0 0 ${geometry.width} ${height}`,
    role: "img", "aria-label": "The last seven days of lazy work",
  });

  // The axis: days, back to front.
  const axis = s("g", { class: "tl__axis" });
  for (const day of geometry.days) {
    const date = new Date(day * 1000);
    axis.append(
      s("line", { x1: x(day), x2: x(day), y1: 6, y2: height, class: "tl__day" }),
      s("text", { x: x(day) + 6, y: 17, class: "tl__dayLabel" }, `${DAYS[date.getDay()]} ${date.getDate()}`),
    );
  }
  svg.append(axis);
  svg.append(s("text", { x: 10, y: stepsY + ROWS.steps / 2 + 4, class: "tl__label" }, "Steps"));

  // Each window's use, then the steps on top.
  for (const [index, [name, window]] of windows.entries()) {
    svg.append(pastWindowRow(name, window || {}, geometry, firstY + index * (ROWS.window + 2)));
  }

  const blocks = s("g", { class: "tl__steps" });
  for (const step of steps) {
    const task = tasks.get(step.task_id);
    const taskStep = task?.steps?.find((item) => item.id === step.step_id);
    const x0 = x(step.from);
    const w = Math.max(3, x(step.to) - x0);
    const label = `${task?.title ?? "Task"} · ${taskStep?.kind ?? "step"} · ${moment(step.from, now)}`
      + ` · ${step.tokens ? `${step.tokens} tokens` : "no tokens"} · ${step.outcome}`
      + (step.source ? ` (${step.source})` : "");
    const block = s("rect", {
      x: x0, y: stepsY + 6, width: w, height: ROWS.steps - 12, rx: 4,
      class: `tl__step tl__step--past c${colorSlot(step.task_id)}${step.outcome === "failed" ? " is-failed" : ""}`,
      "data-task": step.task_id,
    }, s("title", {}, label));
    block.addEventListener("mouseenter", () => onHover(step.task_id));
    block.addEventListener("mouseleave", () => onHover(null));
    blocks.append(block);
  }
  svg.append(blocks);

  if (!steps.length && !windows.some(([, window]) => (window?.curve?.t || []).length)) {
    svg.append(s("text", { x: GUTTER + 8, y: stepsY + ROWS.steps / 2 + 4, class: "tl__label" },
      "Nothing ran in this span yet"));
  }

  // Now, at the right edge.
  const nx = x(now);
  svg.append(s("g", { class: "tl__now" },
    s("line", { x1: nx, x2: nx, y1: 4, y2: height })));
  return svg;
}
