/**
 * Интеграция блокнота (ui/notebook.js) с композером на фейковом DOM:
 * лист уходит обычной картинкой, но текст/вложения/штрихи снимаются только
 * по принятию именно этого сообщения; обычная текстовая отправка не
 * расходится с локальным черновиком; scope без аккаунта - не общий;
 * Stop остаётся доступным, пока Send ждёт принятия.
 */

import { test } from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { installFakeDom } from "./fake_dom.mjs";
import { createStore } from "../web_chat/js/lib/store.js";
import { createComposer } from "../web_chat/js/ui/composer.js";
import { createNotebookPanel } from "../web_chat/js/ui/notebook.js";
import { ICONS } from "../web_chat/js/ui/icons.js";

const tick = (ms = 20) => new Promise((resolve) => setTimeout(resolve, ms));

/** Фейковый InkNotebook по контракту: setStrokes молчит, правки идут через onChange. */
function fakeInkFactory() {
  const instances = [];
  const createInk = ({ onChange }) => {
    const ink = {
      strokes: [],
      // Записанные вызовы панели: режимы, ширины и (вековая) попытка рулить
      // касанием — её у панели быть не должно, касание включено движком.
      toolCalls: [],
      penWidths: [],
      eraserWidths: [],
      touchCalls: [],
      setStrokes(strokes) { this.strokes = JSON.parse(JSON.stringify(strokes ?? [])); },
      getStrokes() { return JSON.parse(JSON.stringify(this.strokes)); },
      setTool(name) { this.toolCalls.push(name); },
      setPenWidth(width) { this.penWidths.push(width); },
      setEraserWidth(width) { this.eraserWidths.push(width); },
      setDrawWithTouch(on) { this.touchCalls.push(on); },
      undo() {},
      redo() {},
      refreshCalls: 0,
      refresh() { this.refreshCalls += 1; },
      cancelStroke() {},
      destroy() {},
      toImage(options = {}) {
        return this.strokes.length ? `data:image/jpeg;base64,FAKE${options.maxSide ?? 2048}` : null;
      },
      addStroke() {
        this.strokes = [...this.strokes, { points: [{ x: 1, y: 2, w: 3 }] }];
        onChange(this.getStrokes(), { canUndo: true, canRedo: false });
      },
    };
    instances.push(ink);
    return ink;
  };
  return { createInk, instances };
}

/** Фейковый стор черновиков поверх общей Map (один «браузер» на несколько панелей). */
function fakeDraftFactory(db = new Map()) {
  const scopes = [];
  const pendingLoads = [];
  let delayLoads = false;
  const keyOf = (scope, ctx) => `${scope}|${ctx}`;
  const createDraftStore = ({ scope }) => {
    scopes.push(scope);
    return {
      async load(ctx) {
        const saved = db.get(keyOf(scope, ctx));
        const found = saved ? JSON.parse(JSON.stringify(saved)) : null;
        if (delayLoads) await new Promise((resolve) => pendingLoads.push(resolve));
        return found;
      },
      async save(ctx, draft) {
        db.set(keyOf(scope, ctx), JSON.parse(JSON.stringify(draft)));
        return true;
      },
      async clear(ctx) {
        db.delete(keyOf(scope, ctx));
        return true;
      },
    };
  };
  return {
    createDraftStore,
    scopes,
    db,
    setDelayLoads(value) { delayLoads = value; },
    releaseLoads() { for (const resolve of pendingLoads.splice(0)) resolve(); },
    get(scope, ctx) {
      const saved = db.get(keyOf(scope, ctx));
      return saved ? JSON.parse(JSON.stringify(saved)) : null;
    },
  };
}

function makeEnv({ user = { id: "u1" }, contextId = "c1", streaming = false, db } = {}) {
  installFakeDom();
  // Панель подписывается на document "fullscreenchange" (системный выход из
  // полноэкранного режима), а фейковому DOM слушатели документа не положены:
  // ставим минимум — регистрацию и ручной fire для полноэкранных сценариев.
  const documentListeners = new Map();
  document.addEventListener = (type, fn) => {
    if (!documentListeners.has(type)) documentListeners.set(type, []);
    documentListeners.get(type).push(fn);
  };
  const fireFullscreenChange = () => {
    for (const fn of [...(documentListeners.get("fullscreenchange") ?? [])]) fn({ type: "fullscreenchange" });
  };
  Node.TEXT_NODE = 3;
  const root = document.createElement("div");
  const nodes = Object.fromEntries(
    ["input", "sendButton", "stopButton", "deliverySelect", "continueButton", "attachButton", "fileInput", "tray"]
      .map((key) => [key, document.createElement("div")]),
  );
  nodes.input.closest = () => root;
  nodes.input.value = "";
  nodes.input.scrollHeight = 30;
  const label = document.createTextNode("Stop");
  label.nodeType = Node.TEXT_NODE;
  nodes.stopButton.append(label);
  nodes.deliverySelect.value = "auto";
  nodes.deliverySelect.hidden = true;

  const store = createStore({
    streaming,
    contextId,
    user,
    uploads: { enabled: false, max_file_mb: 25, max_files: 10 },
  });
  const sent = [];
  const composer = createComposer({
    ...nodes,
    tools: null,
    store,
    onSend: (...args) => sent.push(args),
    onStop: () => {},
    onContinue: () => {},
  });

  const container = document.createElement("div");
  const openButton = document.createElement("button");
  const inkFactory = fakeInkFactory();
  const draftFactory = fakeDraftFactory(db);
  const panel = createNotebookPanel({
    container,
    openButton,
    store,
    composer,
    createInk: inkFactory.createInk,
    createDraftStore: draftFactory.createDraftStore,
    debounceMs: 1,
  });

  // Как браузер после ввода или диктовки: значение плюс событие input.
  const type = (value) => {
    nodes.input.value = value;
    for (const listener of [...nodes.input.listeners.input ?? []]) listener({});
  };

  return {
    ...nodes, root, store, composer, panel, sent, type, fireFullscreenChange,
    ink: inkFactory.instances[0],
    draftFactory,
  };
}

test("scope: signed-in user id; without account data - null (RAM only), never a shared local scope", async () => {
  const authed = makeEnv({ user: { id: "u1" } });
  assert.deepEqual(authed.draftFactory.scopes, ["u1"]);

  const anon = makeEnv({ user: null });
  assert.deepEqual(anon.draftFactory.scopes, [null]);
  assert.ok(!anon.draftFactory.scopes.includes("local"));

  // Аккаунт узнали после ввода: тот же чат и текст не теряются, снимок
  // сразу уходит в пользовательский scope.
  anon.type("pre-auth text");
  await tick();
  anon.store.set({ user: { id: "u9" } });
  await tick();
  assert.deepEqual(anon.draftFactory.scopes, [null, "u9"]);
  assert.equal(anon.input.value, "pre-auth text");
  assert.equal(anon.draftFactory.get("u9", "c1")?.text, "pre-auth text");

  // А вот между двумя названными аккаунтами экран не переезжает: черновик
  // первого остаётся его, второй стартует с пустого листа.
  const switched = makeEnv({ user: { id: "u1" } });
  await tick();
  switched.type("u1 private");
  await tick();
  switched.store.set({ user: { id: "u2" } });
  await tick();
  assert.equal(switched.input.value, "");
  assert.equal(switched.draftFactory.get("u1", "c1")?.text, "u1 private");
  assert.equal(switched.draftFactory.get("u2", "c1"), null);
});

test("text + sheet: nothing is cleared at submit; acceptance removes exactly the sent snapshot, late edit survives", async () => {
  const env = makeEnv();
  await tick();
  env.ink.addStroke();
  env.type("hello");
  await tick();
  assert.equal(env.draftFactory.get("u1", "c1")?.text, "hello");
  assert.equal(env.draftFactory.get("u1", "c1")?.strokes.length, 1);

  env.sendButton.click();
  assert.equal(env.sent.length, 1);
  const [text, images, , ack] = env.sent[0];
  assert.equal(text, "hello");
  assert.equal(images.length, 1);
  assert.match(images[0], /^data:image\/jpeg/);
  assert.equal(typeof ack?.onAccepted, "function");
  assert.equal(typeof ack?.onRefused, "function");
  // До принятия всё на экране и в хранилище.
  assert.equal(env.input.value, "hello");
  assert.equal(env.ink.getStrokes().length, 1);
  assert.equal(env.draftFactory.get("u1", "c1")?.text, "hello");

  // Правка во время отправки - уже новый черновик, её не стираем.
  env.type("hello edited");
  ack.onAccepted({ contextId: "c1" });
  assert.equal(env.input.value, "hello edited");
  await tick();
  assert.equal(env.draftFactory.get("u1", "c1")?.text, "hello edited");
  assert.deepEqual(env.draftFactory.get("u1", "c1")?.strokes, []);
});

test("ordinary text-only send: local draft is kept until acceptance, then cleared", async () => {
  const env = makeEnv();
  await tick();
  env.type("plain text");
  await tick();
  assert.equal(env.draftFactory.get("u1", "c1")?.text, "plain text");

  env.sendButton.click();
  assert.equal(env.sent.length, 1);
  const [text, images, , ack] = env.sent[0];
  assert.equal(text, "plain text");
  assert.deepEqual(images, []);
  assert.equal(typeof ack?.onAccepted, "function", "ordinary send still reports acceptance to the panel");
  // Привычный вид: поле очищено сразу, но черновик ещё не снят.
  assert.equal(env.input.value, "");
  await tick();
  assert.equal(env.draftFactory.get("u1", "c1")?.text, "plain text");

  ack.onAccepted({ contextId: "c1" });
  await tick();
  assert.equal(env.draftFactory.get("u1", "c1"), null);
  assert.equal(env.input.value, "");
});

test("ordinary text send refused: text is restored and the draft kept for retry", async () => {
  const env = makeEnv();
  await tick();
  env.type("keep me");
  await tick();

  env.sendButton.click();
  const ack = env.sent[0][3];
  assert.equal(env.input.value, "");

  ack.onRefused({ contextId: "c1", reason: "unconfirmed" });
  assert.equal(env.input.value, "keep me");
  await tick();
  assert.equal(env.draftFactory.get("u1", "c1")?.text, "keep me");
});

test("sheet send refused: sheet and text stay on screen and in the draft", async () => {
  const env = makeEnv();
  await tick();
  env.ink.addStroke();
  env.type("with sheet");
  await tick();

  env.sendButton.click();
  const ack = env.sent[0][3];
  ack.onRefused({ contextId: "c1", reason: "unconfirmed" });

  assert.equal(env.input.value, "with sheet");
  assert.equal(env.ink.getStrokes().length, 1);
  await tick();
  assert.equal(env.draftFactory.get("u1", "c1")?.text, "with sheet");
  assert.equal(env.draftFactory.get("u1", "c1")?.strokes.length, 1);
});

test("sheet without text: sends as a lone image and clears on acceptance", async () => {
  const env = makeEnv();
  await tick();
  env.ink.addStroke();
  await tick();
  assert.equal(env.draftFactory.get("u1", "c1")?.strokes.length, 1);

  env.sendButton.click();
  assert.equal(env.sent.length, 1);
  const [text, images, , ack] = env.sent[0];
  assert.equal(text, "");
  assert.equal(images.length, 1);
  assert.match(images[0], /^data:image\/jpeg/);
  assert.equal(env.ink.getStrokes().length, 1, "sheet stays until acceptance");

  ack.onAccepted({ contextId: "c1" });
  assert.equal(env.ink.getStrokes().length, 0);
  await tick();
  assert.equal(env.draftFactory.get("u1", "c1"), null);
});

test("Stop stays available while a notebook send waits for acceptance; Send is held", async () => {
  const env = makeEnv({ streaming: true });
  await tick();
  env.ink.addStroke();
  env.type("during turn");
  await tick();

  env.sendButton.click();
  const ack = env.sent[0][3];
  assert.equal(env.stopButton.hidden, false, "Stop must stay reachable");
  assert.notEqual(env.stopButton.disabled, true);
  assert.equal(env.sendButton.disabled, true, "second send waits for acceptance of the first");

  ack.onRefused({ contextId: "c1", reason: "unconfirmed" });
  assert.equal(env.sendButton.disabled, false);
  assert.equal(env.stopButton.hidden, false);
});

test("draft survives panel recreation (reload) and stays separated per context", async () => {
  const first = makeEnv();
  await tick();
  first.ink.addStroke();
  first.type("in chat one");
  await tick();
  const db = first.draftFactory.db;

  const reloaded = makeEnv({ db });
  await tick();
  assert.equal(reloaded.input.value, "in chat one");
  assert.equal(reloaded.ink.getStrokes().length, 1);

  // Другой чат - другой черновик; первый не тронут.
  reloaded.store.set({ contextId: "c2" });
  await tick();
  assert.equal(reloaded.input.value, "");
  assert.equal(reloaded.ink.getStrokes().length, 0);
  reloaded.type("in chat two");
  await tick();
  reloaded.store.set({ contextId: "c1" });
  await tick();
  assert.equal(reloaded.input.value, "in chat one");
  assert.equal(reloaded.ink.getStrokes().length, 1);
  assert.equal(reloaded.draftFactory.get("u1", "c2")?.text, "in chat two");

  // Другой пользователь тот же чат не видит.
  const other = makeEnv({ user: { id: "u2" }, db });
  await tick();
  assert.equal(other.input.value, "");
  assert.equal(other.ink.getStrokes().length, 0);
});

test("a late draft load does not overwrite edits made while it was loading", async () => {
  const db = new Map([["u1|c1", { text: "old draft", strokes: [{ points: [{ x: 0, y: 0, w: 3 }] }] }]]);
  const env = makeEnv({ db });
  // Загрузка стартует при создании панели и применяется асинхронно; правка,
  // сделанная до её применения, обязана её отбросить (поколение правок).
  env.type("my edit");
  await tick();
  assert.equal(env.input.value, "my edit");
  assert.equal(env.ink.getStrokes().length, 0);
});

test("wiring: main.js builds the panel and forwards acceptance; markup and CSS keep Stop reachable", () => {
  const main = readFileSync(new URL("../web_chat/js/main.js", import.meta.url), "utf8");
  assert.ok(main.includes("createNotebookPanel({"), "panel is created in main.js");
  assert.ok(main.includes('container: $("#notebook")'));
  assert.ok(main.includes('openButton: $("#notebook-open")'));
  assert.ok(main.includes("onAccepted: ack?.onAccepted"));
  assert.ok(main.includes("onRefused: ack?.onRefused"));

  const html = readFileSync(new URL("../web_chat/index.html", import.meta.url), "utf8");
  assert.ok(html.includes("/static/styles/notebook.css"));
  assert.ok(html.includes('id="notebook"'));
  assert.ok(html.includes('id="notebook-open"'));

  const css = readFileSync(new URL("../web_chat/styles/notebook.css", import.meta.url), "utf8");
  assert.ok(css.includes("position: fixed"), "mobile panel is near-fullscreen");
  assert.ok(css.includes("--composer-height"), "mobile panel ends above the composer so Stop/Send stay visible");
});

test("tools: pen, two erasers and hand sit before undo/redo, are mutually exclusive, and there is no finger toggle", async () => {
  const env = makeEnv();
  await tick();
  const allButtons = env.panel.elements.panelEl.findAll("notebook__tool");
  const labels = allButtons.map((b) => b.dataset.tool ?? b.getAttribute("aria-label"));
  // Порядок тулбара: четыре взаимоисключающих инструмента, только потом история.
  assert.deepEqual(labels, ["pen", "eraser", "strokeEraser", "hand", "Undo", "Redo"]);
  assert.ok(!labels.includes("finger"), "no finger button on the panel");
  // Кнопки «пальца» нет и в исходнике панели: касание не переключается, оно включено движком.
  const source = readFileSync(new URL("../web_chat/js/ui/notebook.js", import.meta.url), "utf8");
  assert.ok(!source.includes("setDrawWithTouch"), "panel never calls setDrawWithTouch");
  assert.ok(!source.toLowerCase().includes("finger"), "panel source has no finger remnants");
  // Значки ластиков разные, а «пальца» в иконках больше нет.
  assert.equal(typeof ICONS.strokeEraser, "string");
  assert.notEqual(ICONS.strokeEraser, ICONS.eraser);
  assert.equal(ICONS.finger, undefined);

  const byTool = new Map(allButtons.filter((b) => b.dataset.tool).map((b) => [b.dataset.tool, b]));
  const titles = [...byTool.values()].map((b) => b.getAttribute("title"));
  assert.equal(new Set(titles).size, 4, "every tool has its own hint");
  assert.match(byTool.get("eraser").getAttribute("title"), /part of a stroke/i);
  assert.match(byTool.get("strokeEraser").getAttribute("title"), /whole stroke/i);
  assert.match(byTool.get("hand").getAttribute("title"), /scroll/i);

  env.ink.toolCalls.length = 0;
  for (const name of ["eraser", "strokeEraser", "hand", "pen"]) {
    byTool.get(name).click();
    assert.equal(env.ink.toolCalls.at(-1), name, `clicking ${name} reaches the engine`);
    for (const [other, button] of byTool) {
      assert.equal(button.getAttribute("aria-pressed"), String(other === name), `${name}: only it is pressed`);
    }
  }
  assert.deepEqual(env.ink.touchCalls, [], "touch is never toggled by the panel");
});

test("width slider: pen and eraser widths are independent, both erasers share one, hand hides the slider", async () => {
  const env = makeEnv();
  await tick();
  const { widthControl, widthSlider, widthValue } = env.panel.elements;
  const byTool = new Map(
    env.panel.elements.panelEl.findAll("notebook__tool").filter((b) => b.dataset.tool).map((b) => [b.dataset.tool, b]),
  );
  // Как движение ползунка в браузере: новое value плюс событие input.
  const setWidth = (value) => {
    widthSlider.value = String(value);
    for (const listener of [...widthSlider.listeners.input ?? []]) listener({});
  };
  const resetCalls = () => {
    env.ink.penWidths.length = 0;
    env.ink.eraserWidths.length = 0;
  };

  // Старт: перо, его диапазон 1..16 и значение по умолчанию 3; движку уже
  // отправлены обе ширины по умолчанию (28 у ластиков — в запас).
  assert.equal(widthControl.hidden, false);
  assert.equal(widthSlider.min, "1");
  assert.equal(widthSlider.max, "16");
  assert.equal(widthSlider.value, "3");
  assert.equal(widthValue.textContent, "3");
  assert.equal(widthSlider.getAttribute("aria-label"), "Pen width");
  assert.equal(widthSlider.getAttribute("aria-valuetext"), "3");
  assert.deepEqual(env.ink.penWidths, [3]);
  assert.deepEqual(env.ink.eraserWidths, [28]);

  resetCalls();
  setWidth(7);
  assert.deepEqual(env.ink.penWidths, [7]);
  assert.deepEqual(env.ink.eraserWidths, [], "pen width does not touch the eraser width");
  assert.equal(widthValue.textContent, "7");

  // Ластик: свой диапазон 2..80 и своё значение; пера оно не трогает.
  resetCalls();
  byTool.get("eraser").click();
  assert.equal(widthSlider.min, "2");
  assert.equal(widthSlider.max, "80");
  assert.equal(widthSlider.value, "28");
  assert.equal(widthSlider.getAttribute("aria-label"), "Eraser width");
  assert.deepEqual(env.ink.eraserWidths, [28]);
  assert.deepEqual(env.ink.penWidths, []);
  setWidth(40);
  assert.deepEqual(env.ink.eraserWidths, [28, 40]);

  // Второй ластик делит ту же ширину: переключения её не сбрасывают.
  byTool.get("strokeEraser").click();
  assert.equal(widthSlider.value, "40");
  assert.equal(widthValue.textContent, "40");
  setWidth(12);
  byTool.get("eraser").click();
  assert.equal(widthSlider.value, "12", "partial eraser remembers the width set on the stroke eraser");

  // Перо помнит своё значение, независимое от ластиков.
  byTool.get("pen").click();
  assert.equal(widthSlider.min, "1");
  assert.equal(widthSlider.max, "16");
  assert.equal(widthSlider.value, "7");

  // Рука: ширины нет, ползунок скрыт и ничего движку не отправляет.
  resetCalls();
  byTool.get("hand").click();
  assert.equal(widthControl.hidden, true);
  setWidth(9);
  assert.deepEqual(env.ink.penWidths, []);
  assert.deepEqual(env.ink.eraserWidths, []);
  byTool.get("pen").click();
  assert.equal(widthControl.hidden, false);
  assert.equal(widthSlider.value, "7", "hand interlude did not overwrite the pen width");

  // Значения за пределами диапазона ползунка зажимаются к его границам.
  setWidth(999);
  assert.equal(widthValue.textContent, "16");
  assert.equal(env.ink.penWidths.at(-1), 16);
  setWidth(0);
  assert.equal(widthValue.textContent, "1");
  assert.equal(env.ink.penWidths.at(-1), 1);
});

test("width slider styling: compact on desktop, a 44px touch target that wraps on mobile", () => {
  const css = readFileSync(new URL("../web_chat/styles/notebook.css", import.meta.url), "utf8");
  assert.ok(css.includes(".notebook__widthControl[hidden]"), "hidden width control stays hidden despite inline-flex");
  assert.ok(css.includes(".notebook__width { min-height: 44px; }"), "mobile slider keeps a 44px touch target");
  const mobile = css.slice(css.indexOf("@media (max-width: 720px)"));
  assert.ok(mobile.includes(".notebook__widthControl"), "mobile rules size the width control for narrow screens");
});

test("fullscreen (api): button enters element fullscreen, reflects state and exits, sheet and tool survive", async () => {
  const env = makeEnv();
  await tick();
  env.panel.open();
  env.ink.addStroke();
  const { panelEl, fullscreenButton } = env.panel.elements;
  // Не-перо активно: вход/выход не должны сбрасывать инструмент.
  const strokeEraser = panelEl.findAll("notebook__tool").find((b) => b.dataset.tool === "strokeEraser");
  strokeEraser.click();
  assert.equal(fullscreenButton.getAttribute("aria-pressed"), "false");
  assert.equal(fullscreenButton.getAttribute("aria-label"), "Fullscreen notebook");

  let requested = 0;
  let exited = 0;
  panelEl.requestFullscreen = async () => {
    requested += 1;
    document.fullscreenElement = panelEl;
    env.fireFullscreenChange();
  };
  document.exitFullscreen = async () => {
    exited += 1;
    document.fullscreenElement = null;
    env.fireFullscreenChange();
  };

  const refreshBefore = env.ink.refreshCalls;
  fullscreenButton.click();
  await tick();
  assert.equal(requested, 1, "click asks the panel element for fullscreen");
  assert.equal(fullscreenButton.getAttribute("aria-pressed"), "true");
  assert.match(fullscreenButton.getAttribute("aria-label"), /Exit/i);
  assert.ok(env.ink.refreshCalls > refreshBefore, "engine is told the canvas size changed");
  assert.equal(env.ink.getStrokes().length, 1, "sheet survives entering fullscreen");
  assert.equal(env.ink.toolCalls.at(-1), "strokeEraser", "tool survives entering fullscreen");

  fullscreenButton.click();
  await tick();
  assert.equal(exited, 1, "second click asks the browser to exit");
  assert.equal(fullscreenButton.getAttribute("aria-pressed"), "false");
  assert.equal(fullscreenButton.getAttribute("aria-label"), "Fullscreen notebook");
  assert.equal(env.panel.isOpen, true, "exiting fullscreen keeps the panel open");
  assert.equal(env.ink.getStrokes().length, 1, "sheet survives exiting fullscreen");
  assert.equal(env.ink.toolCalls.at(-1), "strokeEraser", "no tool reset on exit either");
});

test("fullscreen fallback: no API or refused request uses the CSS mode; Escape leaves it, Done closes the panel", async () => {
  const env = makeEnv();
  await tick();
  env.panel.open();
  env.ink.addStroke();
  const { panelEl, fullscreenButton } = env.panel.elements;
  const escapePanel = () => {
    for (const fn of [...(panelEl.listeners.keydown ?? [])]) fn({ key: "Escape" });
  };

  // API нет вообще (как на iPhone): клик включает CSS-режим.
  assert.equal(typeof panelEl.requestFullscreen, "undefined");
  fullscreenButton.click();
  await tick();
  assert.equal(panelEl.classList.contains("notebook__panel--fullscreen"), true, "no API: CSS fullscreen instead");
  assert.equal(fullscreenButton.getAttribute("aria-pressed"), "true");

  // Escape в CSS-режиме: выходим из режима, панель и лист остаются.
  escapePanel();
  assert.equal(panelEl.classList.contains("notebook__panel--fullscreen"), false);
  assert.equal(fullscreenButton.getAttribute("aria-pressed"), "false");
  assert.equal(env.panel.isOpen, true, "Escape exits fullscreen first; the panel stays open");
  assert.equal(env.ink.getStrokes().length, 1, "sheet survives Escape");

  // Браузер отказал в запросе: тот же CSS-запас, без падения панели.
  panelEl.requestFullscreen = () => Promise.reject(new Error("denied by policy"));
  fullscreenButton.click();
  await tick(40);
  assert.equal(panelEl.classList.contains("notebook__panel--fullscreen"), true, "refused API falls back to CSS mode");

  // Done в полноэкранном режиме: выходим из режима и закрываем панель.
  panelEl.find("notebook__done").click();
  assert.equal(panelEl.classList.contains("notebook__panel--fullscreen"), false, "Done leaves CSS fullscreen");
  assert.equal(env.panel.isOpen, false);
  assert.equal(panelEl.hidden, true);
  assert.equal(env.ink.getStrokes().length, 1, "sheet survives Done in fullscreen");
});

test("fullscreen: system exit and chat switch leave fullscreen; the draft is not lost", async () => {
  const env = makeEnv();
  await tick();
  env.panel.open();
  env.ink.addStroke();
  env.type("draft c1");
  await tick();
  const { panelEl, fullscreenButton } = env.panel.elements;
  let exited = 0;
  panelEl.requestFullscreen = async () => {
    document.fullscreenElement = panelEl;
    env.fireFullscreenChange();
  };
  document.exitFullscreen = async () => {
    exited += 1;
    document.fullscreenElement = null;
    env.fireFullscreenChange();
  };

  fullscreenButton.click();
  await tick();
  assert.equal(fullscreenButton.getAttribute("aria-pressed"), "true");

  // Системный выход (Escape/жест браузера): событие без нашего exitFullscreen.
  document.fullscreenElement = null;
  env.fireFullscreenChange();
  assert.equal(fullscreenButton.getAttribute("aria-pressed"), "false", "button resyncs after a system exit");
  assert.equal(env.panel.isOpen, true);
  assert.equal(env.ink.getStrokes().length, 1, "sheet survives a system exit");

  // Входим снова и меняем чат: панель обязана выйти из fullscreen.
  fullscreenButton.click();
  await tick();
  assert.equal(fullscreenButton.getAttribute("aria-pressed"), "true");
  env.store.set({ contextId: "c2" });
  await tick();
  assert.ok(exited >= 1, "chat switch asks the browser to exit fullscreen");
  assert.equal(fullscreenButton.getAttribute("aria-pressed"), "false");

  // Черновик c1 при этом не потерян: возвращаемся — лист и текст на месте.
  env.store.set({ contextId: "c1" });
  await tick();
  assert.equal(env.ink.getStrokes().length, 1);
  assert.equal(env.input.value, "draft c1");
});

test("fullscreen styling: whole panel, sheet takes the rest, safe-area padding, rules after the mobile ones", () => {
  const css = readFileSync(new URL("../web_chat/styles/notebook.css", import.meta.url), "utf8");
  assert.ok(css.includes(".notebook__panel:fullscreen"), "real Fullscreen API has its own rules");
  assert.ok(css.includes(".notebook__panel--fullscreen"), "CSS fallback mode is styled");
  // Полноэкранные правила идут после мобильных, иначе bottom выше композера
  // перебивал бы выход в полный экран на телефоне.
  assert.ok(css.indexOf(".notebook__panel:fullscreen") > css.indexOf("@media (max-width: 720px)"));
  const fsBlock = css.slice(css.indexOf(".notebook__panel--fullscreen, .notebook__panel:fullscreen"));
  assert.ok(fsBlock.includes("inset: 0"), "fullscreen panel covers the whole window");
  for (const edge of ["top", "right", "bottom", "left"]) {
    assert.ok(fsBlock.includes(`env(safe-area-inset-${edge})`), `safe-area padding on the ${edge} edge keeps the exit reachable`);
  }
  assert.ok(css.includes(".notebook__panel--fullscreen .notebook__scroll, .notebook__panel:fullscreen .notebook__scroll { flex: 1 1 auto;"), "sheet area takes the remaining space");
  assert.ok(css.includes(".notebook__panel:fullscreen .notebook__canvas { height: 100%;"), "canvas fills the sheet area height");
});
