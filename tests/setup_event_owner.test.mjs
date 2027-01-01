/**
 * Подготовка родителя не принадлежит исполнителю.
 *
 * Сценарий со скриншотов: ход Coordinator готовится (блок подготовки с тремя
 * шагами, предупреждение о проблемах инструментов и три set-up вызова хоста),
 * затем модель зовёт orchestrate, и в панели появляется блок Executor с его
 * init_tools (beads_show, beads_update). Родительские шаги должны остаться
 * строками верхнего уровня панели, а в блоке Executor — только его шаги.
 * Сводный (липкий) заголовок панели обязан начинаться с имени родителя, а не
 * с имени последнего исполнителя: иначе панель читается как блок Executor.
 *
 * Проверяются оба пути: live (кадры по мере поступления) и reload (hydrate
 * сохранённого трейса). Только синтетические кадры, живые данные не читаются.
 */
import { afterEach, test } from "node:test";
import assert from "node:assert/strict";

import { installFakeDom } from "./fake_dom.mjs";

installFakeDom();
document.addEventListener ??= () => {};
document.removeEventListener ??= () => {};

const { createActivityView } = await import("../apps/web_chat/js/ui/activity.js");

const views = [];
afterEach(() => {
  for (const view of views.splice(0)) view.clear();
});

const S = (id, fields = {}) => ({
  id, kind: "tool", title: id, status: "done", subtitle: "", detail: "", body: "",
  refs: [], at_ms: 0, duration_ms: 1, tone: "neutral", policy: null, parent_id: null,
  ...fields,
});

const EXECUTOR = "Executor · prj-fd2a1edf-fq [strong]";
const PARENT = "Coordinator";

const frames = [
  ["step", S("s1", { kind: "prepare", title: "Prepared · Coordinator", at_ms: 0, duration_ms: 3300 })],
  ["step", S("s2", { kind: "prepare", title: "Admitted", parent_id: "s1", at_ms: 10 })],
  ["step", S("s3", { kind: "prepare", title: "History loaded", parent_id: "s1", at_ms: 20 })],
  ["step", S("s4", { kind: "prepare", title: "Runtime ready · Coordinator", parent_id: "s1", at_ms: 30 })],
  ["step", S("s5", { kind: "error", title: "1 tool problem(s) · Coordinator", at_ms: 40, tone: "warn" })],
  ["step", S("s6", { title: "Initialize beads", subtitle: "set-up step", startup: true, at_ms: 50, duration_ms: 16 })],
  ["step", S("s7", { title: "systems_list", subtitle: "{}", startup: true, at_ms: 60, status: "error", duration_ms: 5 })],
  ["step", S("s8", { title: "init_codegraph", subtitle: "{}", startup: true, at_ms: 70, duration_ms: 3000 })],
  ["step", S("s9", { title: "Create plan", generation_id: "g1", at_ms: 80, duration_ms: 6500 })],
  ["step", S("s10", {
    kind: "agent", title: EXECUTOR, tool: "orchestrate", generation_id: "g2",
    status: "running", at_ms: 90, duration_ms: null,
  })],
  ["step", S("s11", { title: "beads_show", parent_id: "s10", at_ms: 100, duration_ms: 20 })],
  ["step", S("s12", { title: "beads_update", parent_id: "s10", at_ms: 110, duration_ms: 20 })],
];

const liveView = () => {
  const view = createActivityView();
  views.push(view);
  view.setAuthor(PARENT, "sys/coordinator");
  view.start();
  for (const [type, frame] of frames) {
    if (type === "step") {
      view.upsert(frame);
      view.observeStep(frame);
    } else view.add(frame);
  }
  return view;
};

const storedView = () => {
  const steps = new Map();
  for (const [type, frame] of frames) if (type === "step") steps.set(frame.id, frame);
  const view = createActivityView();
  views.push(view);
  view.setAuthor(PARENT, "sys/coordinator");
  view.hydrate([...steps.values()]);
  return view;
};

/** Строки панели: заголовок и прямые дети блока (agent__steps), без вложенности. */
const layout = (view) => {
  const top = view.el.find("reasoning__steps");
  return top.childrenWith("step").map((row) => ({
    title: row.find("step__title")?.textContent ?? "",
    kind: row.dataset.kind,
    children: row.find("agent__steps")?.childrenWith("step")
      .map((child) => child.find("step__title")?.textContent ?? "") ?? [],
  }));
};

const rowTitled = (view, title) => view.el.findAll("step")
  .find((row) => row.find("step__title")?.textContent === title);

test("подготовка родителя остаётся верхним уровнем, а в блоке Executor — только его init_tools (live)", () => {
  const view = liveView();
  const rows = layout(view);

  // Родительские шаги — соседи блока Executor, а не его потомки.
  const titles = rows.map((row) => row.title);
  assert.ok(titles.includes("Prepared · Coordinator"));
  assert.ok(titles.includes("1 tool problem(s) · Coordinator"));
  assert.ok(titles.includes("Set-up calls"));
  assert.ok(titles.includes("Create plan"));
  assert.ok(titles.includes(EXECUTOR));

  // Блок подготовки держит свои три шага.
  const prepare = rows.find((row) => row.title === "Prepared · Coordinator");
  assert.deepEqual(prepare.children, [
    "Admitted", "History loaded", "Runtime ready · Coordinator",
  ]);

  // Set-up вызовы хоста — отдельный блок верхнего уровня.
  const setup = rows.find((row) => row.title === "Set-up calls");
  assert.deepEqual([...setup.children].sort(), [
    "Initialize beads", "init_codegraph", "systems_list",
  ]);

  // В блоке Executor — ровно его init_tools, ни одного родительского шага.
  const executor = rows.find((row) => row.title === EXECUTOR);
  assert.deepEqual(executor.children, ["beads_show", "beads_update"]);

  // Родительские шаги не являются потомками блока Executor.
  const executorRow = rowTitled(view, EXECUTOR);
  const executorSteps = executorRow.find("agent__steps");
  for (const parentTitle of [
    "Prepared · Coordinator", "1 tool problem(s) · Coordinator",
    "Set-up calls", "Create plan",
  ]) {
    assert.ok(
      !executorSteps.findAll("step__title").some((node) => node.textContent === parentTitle),
      `${parentTitle} не внутри блока Executor`,
    );
  }

  // Сводный заголовок начинается с родителя, а не с имени исполнителя.
  const headline = view.el.find("reasoning__headline").textContent;
  assert.ok(headline.startsWith(`${PARENT} › `), `заголовок от родителя: ${headline}`);
  assert.ok(headline.includes(EXECUTOR), `заголовок называет работающего исполнителя: ${headline}`);
});

test("reload сохраняет ту же структуру и те же шаги исполнителя", () => {
  const live = liveView();
  const stored = storedView();

  assert.deepEqual(layout(stored), layout(live));

  const executor = layout(stored).find((row) => row.title === EXECUTOR);
  assert.deepEqual(executor.children, ["beads_show", "beads_update"]);

  // Реальные дочерние шаги не потеряны и после перезагрузки.
  assert.equal(rowTitled(stored, "beads_show") !== undefined, true);
  assert.equal(rowTitled(stored, "beads_update") !== undefined, true);
});
