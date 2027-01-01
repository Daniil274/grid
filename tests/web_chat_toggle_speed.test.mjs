/**
 * Скорость переключения режимов чата (prj-fd2a1edf-8k, диагностика 8i):
 * - тогла без дочерних реплик не перестраивает ход (та же панель в DOM);
 * - транскрипт применяет тогл ко всем сообщениям чанками по кадрам и
 *   возвращает место читателя;
 * - data-main-agent стоит только на плашке верхнего уровня.
 *
 * Автономно: fake DOM + реальные activity/transcript, без временных файлов.
 * Запуск: `node --test tests/web_chat_toggle_speed.test.mjs`.
 */

import { afterEach, test } from "node:test";
import assert from "node:assert/strict";

import { installFakeDom } from "./fake_dom.mjs";

installFakeDom();
document.addEventListener ??= () => {};
document.removeEventListener ??= () => {};

const { createActivityView } = await import("../apps/web_chat/js/ui/activity.js");
const { createTranscript } = await import("../apps/web_chat/js/ui/transcript.js");

const views = [];
afterEach(() => {
  for (const view of views.splice(0)) view.clear();
});
const createView = (options) => {
  const view = createActivityView(options);
  views.push(view);
  return view;
};

const step = (id, fields = {}) => ({
  id, kind: "tool", title: id, status: "done", subtitle: "", detail: "", body: "",
  refs: [], at_ms: 0, duration_ms: 1, tone: "neutral", policy: null, parent_id: null,
  ...fields,
});
const event = (id, fields = {}) => ({
  v: 1, id, kind: "message", visibility: "public", author: "", author_key: "",
  content: "", status: "done", at: null, at_ms: 0, turn_id: "t1", message_id: "m2",
  step_id: null, parent_id: null, ...fields,
});
const replicaFrames = (view, id, parentId, author, text, atMs) => {
  const fields = { kind: "message", title: "Message", subtitle: text, body: text, parent_id: parentId, at_ms: atMs };
  view.upsert(step(id, { ...fields, status: "running" }));
  view.upsert(step(id, { ...fields, status: "done" }));
  view.add(event(`e-${id}`, { step_id: id, parent_id: parentId, author, content: text, at_ms: atMs }));
};

test("тогл outside без дочерних реплик не перестраивает ход", () => {
  const view = createView();
  view.apply([event("e-top", { step_id: "mt1", author: "main", content: "главная реплика", at_ms: 20 })]);
  view.hydrate([
    step("s1", { title: "Read config", at_ms: 0 }),
    step("mt1", { kind: "message", title: "Message", body: "главная реплика", at_ms: 20 }),
    step("s2", { title: "Ran tests", at_ms: 30 }),
  ]);
  const panelBefore = view.el.find("reasoning");
  view.setChildMessagesOutside(false);
  assert.equal(view.childMessagesOutside, false);
  assert.equal(view.el.find("reasoning"), panelBefore, "панель не пересоздана");
  view.setChildMessagesOutside(true);
  assert.equal(view.el.find("reasoning"), panelBefore);
});

test("data-main-agent только у плашки верхнего уровня", () => {
  const view = createView();
  view.start();
  view.upsert(step("a1", { kind: "agent", title: "Kid", status: "running", at_ms: 0 }));
  replicaFrames(view, "mc1", "a1", "kid", "kid-1", 20);
  replicaFrames(view, "mt1", null, "main", "main-1", 40);
  view.finish();
  const badges = view.el.findAll("msg__activityAuthor");
  assert.equal(badges.length, 2);
  const byText = (text) => badges.find((b) => b.textContent === text);
  assert.equal(byText("main")?.dataset.mainAgent, "true");
  assert.equal(byText("kid")?.dataset.mainAgent, undefined);
});

test("транскрипт применяет outside-тогл ко всем сообщениям чанками по кадрам", async () => {
  const container = document.createElement("div");
  const transcript = createTranscript({
    container,
    emptyState: document.createElement("div"),
    jumpButton: document.createElement("button"),
  });
  const handles = [];
  for (let n = 0; n < 3; n++) {
    const handle = transcript.add({ role: "assistant", content: "final" });
    handle.reasoning.apply([event(`e-kid-${n}`, { step_id: `mc-${n}`, parent_id: "a1", author: "kid", author_key: "k/exec", content: `kid-${n}`, at_ms: 20 })]);
    handle.reasoning.hydrate([
      step("a1", { kind: "agent", title: "Kid", at_ms: 0 }),
      step(`mc-${n}`, { kind: "message", title: "Message", body: `kid-${n}`, parent_id: "a1", at_ms: 20 }),
    ]);
    handles.push(handle);
  }
  const outsideCount = () => container.findAll("msg__activityMessage").length;
  assert.equal(outsideCount(), 3);
  transcript.setChildMessagesOutside(false);
  for (let attempt = 0; attempt < 100 && outsideCount() !== 0; attempt++) {
    await new Promise((resolve) => setTimeout(resolve, 10));
  }
  assert.equal(outsideCount(), 0, "все реплики убраны внутрь панелей");
  for (const handle of handles) assert.equal(handle.reasoning.childMessagesOutside, false);
});

test("мышиный клик снимает фокус с кнопок режимов, клавиатурный — нет", () => {
  const container = document.createElement("div");
  let modeToggles = 0;
  let outsideToggles = 0;
  const transcript = createTranscript({
    container,
    emptyState: document.createElement("div"),
    jumpButton: document.createElement("button"),
    onExecutionModeToggle: () => { modeToggles += 1; },
    onChildMessagesOutsideToggle: () => { outsideToggles += 1; },
  });
  const handle = transcript.add({ role: "assistant", content: "final" });
  const cases = [
    ["msgAction--executionMode", () => modeToggles],
    ["msgAction--childMessagesOutside", () => outsideToggles],
  ];
  for (const [className, toggles] of cases) {
    const button = handle.el.find(className);
    assert.ok(button, className);
    let blurred = false;
    button.blur = () => { blurred = true; };
    const fire = (detail) => {
      for (const fn of button.listeners.click ?? []) fn({ detail, currentTarget: button });
    };
    // Клавиатурная активация (detail 0): обработчик вызван, фокус остался.
    fire(0);
    assert.equal(toggles(), 1, `${className}: keyboard click toggles`);
    assert.equal(blurred, false, `${className}: keyboard click keeps focus`);
    // Клик указателем: обработчик вызван, фокус снят — обводка не залипает.
    fire(1);
    assert.equal(toggles(), 2, `${className}: pointer click toggles`);
    assert.equal(blurred, true, `${className}: pointer click blurs`);
  }
  transcript.clear();
});

// --- Гонки отложенного прохода (prj-fd2a1edf-8n): токены отмены ---

let rafQueue = [];
const realNow = performance.now.bind(performance);
let fakeNow = 0;
const useFakeNow = (advanceMs) => {
  fakeNow = 0;
  performance.now = () => {
    const value = fakeNow;
    fakeNow += advanceMs;
    return value;
  };
};
const flushFrames = () => {
  let guard = 0;
  while (rafQueue.length && guard++ < 500) {
    const callbacks = rafQueue;
    rafQueue = [];
    for (const fn of callbacks) fn(16);
  }
};
const makeRaceTranscript = (count) => {
  rafQueue = [];
  globalThis.requestAnimationFrame = (fn) => {
    rafQueue.push(fn);
    return rafQueue.length;
  };
  const container = document.createElement("div");
  const transcript = createTranscript({
    container,
    emptyState: document.createElement("div"),
    jumpButton: document.createElement("button"),
    onExecutionModeToggle: () => {},
    onChildMessagesOutsideToggle: () => {},
  });
  const handles = [];
  for (let n = 0; n < count; n++) {
    const handle = transcript.add({
      role: "assistant", content: `final-${n}`, author: "Main", authorKey: "grid/main", messageId: `race-m${n}`,
    });
    handle.reasoning.apply([event(`e-kid-${n}`, { step_id: `mc-${n}`, parent_id: "a1", author: "kid", author_key: "k/exec", content: `kid-${n}`, at_ms: 20 })]);
    handle.reasoning.hydrate([
      step("a1", { kind: "agent", title: "Kid", at_ms: 0 }),
      step(`mc-${n}`, { kind: "message", title: "Message", body: `kid-${n}`, parent_id: "a1", at_ms: 20 }),
      step("t1", { title: `work-${n}`, parent_id: "a1", at_ms: 30 }),
    ]);
    handles.push(handle);
  }
  container.getBoundingClientRect = () => ({ top: 0 });
  container.clientHeight = 1000;
  container.scrollHeight = 100000;
  handles.forEach((handle, index) => {
    handle.el.getBoundingClientRect = () => ({ top: index * 100 - container.scrollTop });
  });
  rafQueue = [];
  return { container, transcript, handles };
};
const outsideState = (handles) => handles.map((h) => (h.reasoning.childMessagesOutside ? "T" : "F")).join("");

test("гонка: ручной скролл во время прохода отменяет восстановление, но не смену режима", () => {
  const { container, transcript, handles } = makeRaceTranscript(12);
  container.scrollTop = 250;
  useFakeNow(5);
  transcript.setChildMessagesOutside(false);
  container.scrollTop = 450;
  for (const fn of container.listeners.wheel ?? []) fn({ deltaY: -120 });
  flushFrames();
  performance.now = realNow;
  assert.equal(container.scrollTop, 450);
  assert.equal(outsideState(handles), "FFFFFFFFFFFF");
  transcript.clear();
});

test("гонка: render/clear отменяют отложенный проход без хвоста и восстановления", () => {
  const { container, transcript, handles } = makeRaceTranscript(12);
  container.scrollTop = 250;
  useFakeNow(5);
  transcript.setChildMessagesOutside(false);
  const appliedBeforeSwitch = outsideState(handles);
  transcript.clear();
  container.scrollTop = 1234;
  assert.doesNotThrow(() => flushFrames());
  performance.now = realNow;
  assert.equal(container.scrollTop, 1234);
  // Первый срез успел примениться, хвост прохода отменён: не все обработаны.
  assert.notEqual(appliedBeforeSwitch, "FFFFFFFFFFFF");
  assert.notEqual(outsideState(handles), "FFFFFFFFFFFF");
});

test("гонка: кнопки обоих режимов обновляются сразу, до завершения срезов", () => {
  const { transcript, handles } = makeRaceTranscript(12);
  useFakeNow(5);
  transcript.setChildMessagesOutside(false);
  // Срезы ещё не завершены (не все хэндлы перестроены), а кнопки — уже все синхронны.
  assert.notEqual(outsideState(handles), "FFFFFFFFFFFF");
  for (const handle of handles) {
    assert.equal(handle.el.find("msgAction--childMessagesOutside")?.getAttribute("aria-pressed"), "false");
  }
  flushFrames();
  performance.now = realNow;
  assert.equal(outsideState(handles), "FFFFFFFFFFFF");
  transcript.clear();
});

test("гонка: быстрое нажатие другой настройки до-применяет обе к каждому ходу", () => {
  const { transcript, handles } = makeRaceTranscript(12);
  useFakeNow(5);
  transcript.setChildMessagesOutside(false);
  transcript.setExecutionMode("combined");
  flushFrames();
  performance.now = realNow;
  assert.equal(outsideState(handles), "FFFFFFFFFFFF");
  assert.equal(handles.map((h) => (h.reasoning.mode === "combined" ? "C" : "S")).join(""), "CCCCCCCCCCCC");
  transcript.clear();
});
