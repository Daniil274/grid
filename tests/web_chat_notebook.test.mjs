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
import { createStore } from "../apps/web_chat/js/lib/store.js";
import { createComposer } from "../apps/web_chat/js/ui/composer.js";
import { createNotebookPanel, imageCrossOriginFor } from "../apps/web_chat/js/ui/notebook.js";
import { ICONS } from "../apps/web_chat/js/ui/icons.js";

const tick = (ms = 20) => new Promise((resolve) => setTimeout(resolve, ms));

// Миниатюры готовых листов живут в штатном лотке композера рядом с файлами:
// элемент с картинкой, чья подпись начинается с «Notebook sheet».
const sheetTrayItems = (env) => env.tray.childNodes.filter((item) => {
  const img = item.find?.("attachment__img");
  return Boolean(img) && String(img.alt ?? img.getAttribute?.("alt") ?? "").startsWith("Notebook sheet");
});
// Карандаш миниатюры листа (слева) открывает правку именно этого документа.
const clickSheetEdit = (env, index = 0) => sheetTrayItems(env)[index].find("attachment__edit").click();
// Крестик миниатюры листа (справа) удаляет именно этот документ.
const clickSheetRemove = (env, index = 0) => sheetTrayItems(env)[index].find("attachment__remove").click();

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
      backgrounds: [],
      background: null,
      colors: [],
      backgroundPendingCalls: [],
      backgroundPending: false,
      showOriginalCalls: [],
      zoom: 1,
      zoomCalls: [],
      failExports: false,
      setStrokes(strokes) { this.strokes = JSON.parse(JSON.stringify(strokes ?? [])); },
      getStrokes() { return JSON.parse(JSON.stringify(this.strokes)); },
      setTool(name) { this.toolCalls.push(name); },
      setPenWidth(width) { this.penWidths.push(width); },
      setEraserWidth(width) { this.eraserWidths.push(width); },
      setDrawWithTouch(on) { this.touchCalls.push(on); },
      setBackground(image) { this.backgrounds.push(image ?? null); this.background = image ?? null; },
      setColor(hex) { this.colors.push(hex); },
      setBackgroundPending(pending) { this.backgroundPendingCalls.push(Boolean(pending)); this.backgroundPending = Boolean(pending); },
      setShowOriginal(on) { this.showOriginalCalls.push(Boolean(on)); },
      setZoom(factor) { this.zoomCalls.push(factor); this.zoom = Math.min(5, Math.max(1, factor)); },
      getZoom() { return this.zoom; },
      undo() {},
      redo() {},
      refreshCalls: 0,
      refresh() { this.refreshCalls += 1; },
      cancelStroke() {},
      destroy() {},
      toImage(options = {}) {
        if (this.failExports) throw new Error("export boom");
        if (!this.strokes.length && !this.background) return null;
        return `data:image/jpeg;base64,MARKED${this.strokes.length}${this.background ? "B" : ""}S${options.maxSide ?? 2048}`;
      },
      toImageForStrokes(strokes, { background = null, maxSide } = {}) {
        if (this.failExports) throw new Error("export boom");
        if (!strokes.length && !background) return null;
        return `data:image/jpeg;base64,MARKED${strokes.length}${background ? "B" : ""}S${maxSide ?? 2048}`;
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

function makeEnv({ user = { id: "u1" }, contextId = "c1", streaming = false, db, decodeImage } = {}) {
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
  // Карандаш картинки в истории: панель слушает то же событие на document.
  const fireAnnotate = (src) => {
    for (const fn of [...(documentListeners.get("grid:annotate-image") ?? [])]) {
      fn({ type: "grid:annotate-image", detail: { src } });
    }
  };
  // Безопасная загрузка картинки по умолчанию: dataURL как есть, внешний
  // источник превращается в собственную dataURL-копию (как браузерный путь).
  const decodeCalls = [];
  const fakeDecodeImage = decodeImage ?? (async (src) => {
    decodeCalls.push(src);
    if (String(src).includes("broken")) throw new Error("cannot decode");
    return {
      image: { decodedFrom: src },
      dataUrl: String(src).startsWith("data:") ? src : "data:image/jpeg;base64,SAFE",
    };
  });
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
    decodeImage: fakeDecodeImage,
    debounceMs: 1,
  });

  // Как браузер после ввода или диктовки: значение плюс событие input.
  const type = (value) => {
    nodes.input.value = value;
    for (const listener of [...nodes.input.listeners.input ?? []]) listener({});
  };

  return {
    ...nodes, root, openButton, store, composer, panel, sent, type, fireFullscreenChange, fireAnnotate, decodeCalls,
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
  env.panel.open();
  env.ink.addStroke();
  env.panel.elements.doneButton.click();
  env.type("hello");
  await tick();
  assert.equal(env.draftFactory.get("u1", "c1")?.text, "hello");
  assert.equal(env.draftFactory.get("u1", "c1")?.strokes.length, 1);
  assert.equal(env.draftFactory.get("u1", "c1")?.documents.length, 1);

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
  assert.equal(env.panel.snapshot().documents.length, 1);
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
  env.panel.open();
  env.ink.addStroke();
  env.panel.elements.doneButton.click();
  env.type("with sheet");
  await tick();

  env.sendButton.click();
  const ack = env.sent[0][3];
  ack.onRefused({ contextId: "c1", reason: "unconfirmed" });

  assert.equal(env.input.value, "with sheet");
  assert.equal(env.panel.snapshot().documents.length, 1);
  assert.equal(env.panel.snapshot().strokes.length, 1);
  await tick();
  assert.equal(env.draftFactory.get("u1", "c1")?.text, "with sheet");
  assert.equal(env.draftFactory.get("u1", "c1")?.strokes.length, 1);
});

test("sheet without text: sends as a lone image and clears on acceptance", async () => {
  const env = makeEnv();
  await tick();
  env.panel.open();
  env.ink.addStroke();
  env.panel.elements.doneButton.click();
  await tick();
  assert.equal(env.draftFactory.get("u1", "c1")?.strokes.length, 1);

  env.sendButton.click();
  assert.equal(env.sent.length, 1);
  const [text, images, , ack] = env.sent[0];
  assert.equal(text, "");
  assert.equal(images.length, 1);
  assert.match(images[0], /^data:image\/jpeg/);
  assert.equal(env.panel.snapshot().documents.length, 1, "sheet stays until acceptance");

  ack.onAccepted({ contextId: "c1" });
  assert.equal(env.ink.getStrokes().length, 0);
  await tick();
  assert.equal(env.draftFactory.get("u1", "c1"), null);
});

test("Stop stays available while a notebook send waits for acceptance; Send is held", async () => {
  const env = makeEnv({ streaming: true });
  await tick();
  env.panel.open();
  env.ink.addStroke();
  env.panel.elements.doneButton.click();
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
  first.panel.open();
  first.ink.addStroke();
  first.panel.elements.doneButton.click();
  first.type("in chat one");
  await tick();
  const db = first.draftFactory.db;

  const reloaded = makeEnv({ db });
  await tick();
  assert.equal(reloaded.input.value, "in chat one");
  assert.equal(reloaded.panel.snapshot().documents.length, 1);
  assert.equal(reloaded.panel.snapshot().strokes.length, 1);

  // Другой чат - другой черновик; первый не тронут.
  reloaded.store.set({ contextId: "c2" });
  await tick();
  assert.equal(reloaded.input.value, "");
  assert.equal(reloaded.panel.snapshot().documents.length, 0);
  reloaded.type("in chat two");
  await tick();
  reloaded.store.set({ contextId: "c1" });
  await tick();
  assert.equal(reloaded.input.value, "in chat one");
  assert.equal(reloaded.panel.snapshot().strokes.length, 1);
  assert.equal(reloaded.draftFactory.get("u1", "c2")?.text, "in chat two");

  // Другой пользователь тот же чат не видит.
  const other = makeEnv({ user: { id: "u2" }, db });
  await tick();
  assert.equal(other.input.value, "");
  assert.equal(other.panel.snapshot().documents.length, 0);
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
  const main = readFileSync(new URL("../apps/web_chat/js/main.js", import.meta.url), "utf8");
  assert.ok(main.includes("createNotebookPanel({"), "panel is created in main.js");
  assert.ok(main.includes('container: $("#notebook")'));
  assert.ok(main.includes('openButton: $("#notebook-open")'));
  assert.ok(main.includes("onAccepted: ack?.onAccepted"));
  assert.ok(main.includes("onRefused: ack?.onRefused"));

  const html = readFileSync(new URL("../apps/web_chat/index.html", import.meta.url), "utf8");
  assert.ok(html.includes("/static/styles/notebook.css"));
  assert.ok(html.includes('id="notebook"'));
  assert.ok(html.includes('id="notebook-open"'));

  const css = readFileSync(new URL("../apps/web_chat/styles/notebook.css", import.meta.url), "utf8");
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
  const source = readFileSync(new URL("../apps/web_chat/js/ui/notebook.js", import.meta.url), "utf8");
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
  const css = readFileSync(new URL("../apps/web_chat/styles/notebook.css", import.meta.url), "utf8");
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

test("fullscreen fallback: no API or refused request uses the CSS mode; Escape leaves it, Done collapses the editor to the tray", async () => {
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

  // Done в полноэкранном режиме сворачивает редактор в покой целиком:
  // панель скрыта, fullscreen снят, лист со штрихами сохранён и виден
  // только миниатюрой в штатном лотке композера. Обзора у панели нет.
  panelEl.find("notebook__done").click();
  assert.equal(panelEl.classList.contains("notebook__panel--fullscreen"), false, "Done collapses the editor and leaves fullscreen");
  assert.equal(env.panel.isOpen, false, "Done collapses the panel; no overview stays behind");
  assert.equal(panelEl.hidden, true);
  assert.equal(env.panel.elements.editorView.hidden, true, "editor is hidden at rest");
  assert.equal(env.panel.snapshot().documents.length, 1, "sheet survives Done in fullscreen");
  assert.equal(sheetTrayItems(env).length, 1, "finished sheet shows as a tray thumbnail");
  assert.equal(env.root.find("notebook__overviewView"), null, "no overview element exists anywhere");
  assert.equal(env.panel.isOpen, false);
  assert.equal(panelEl.hidden, true);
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
  assert.equal(env.panel.snapshot().strokes.length, 1);
  assert.equal(env.input.value, "draft c1");
});

test("fullscreen styling: whole panel, sheet takes the rest, safe-area padding, rules after the mobile ones", () => {
  const css = readFileSync(new URL("../apps/web_chat/styles/notebook.css", import.meta.url), "utf8");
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

const docsOf = (env) => env.panel.snapshot().documents;
const fireEl = (el, type) => { for (const fn of [...(el.listeners[type] ?? [])]) fn({ type }); };

test("several clean sheets: every new sheet starts blank, thumbs edit/remove independently", async () => {
  const env = makeEnv();
  await tick();
  env.panel.open();
  assert.equal(env.panel.elements.editorView.hidden, false, "empty notebook opens straight on a fresh sheet");
  env.ink.addStroke();
  env.panel.elements.doneButton.click();
  assert.equal(env.panel.isOpen, false, "Done collapses the editor to rest and sends nothing");
  assert.equal(env.panel.elements.panelEl.hidden, true, "at rest the panel itself is hidden");
  assert.equal(env.panel.elements.editorView.hidden, true, "at rest the editor is hidden too");
  assert.equal(env.sent.length, 0, "Done never sends");
  assert.equal(sheetTrayItems(env).length, 1, "the finished sheet is a thumbnail in the shared tray");

  // «+ → Блокнот» всегда новый лист, даже когда документы уже есть.
  env.openButton.click();
  assert.equal(env.ink.getStrokes().length, 0, "a new sheet is always blank, never a copy of the previous one");
  env.ink.addStroke();
  env.ink.addStroke();
  env.panel.elements.doneButton.click();
  assert.deepEqual(docsOf(env).map((d) => d.strokes.length), [1, 2]);

  // И ещё раз: вход «+» не открывает существующий лист, а создаёт новый;
  // Cancel такой новый документ не оставляет.
  env.openButton.click();
  assert.equal(env.ink.getStrokes().length, 0, "plus always starts a brand-new blank sheet");
  assert.equal(env.panel.isOpen, true);
  env.panel.elements.cancelButton.click();
  assert.equal(env.panel.isOpen, false, "Cancel collapses the editor back to rest");
  assert.deepEqual(docsOf(env).map((d) => d.strokes.length), [1, 2], "cancelled new sheet leaves nothing behind");

  // Покой: две независимые миниатюры в штатном лотке, у каждой карандаш
  // слева и крестик справа — в том же порядке, что у обычных картинок.
  assert.equal(env.tray.hidden, false, "the shared tray is visible with sheets in it");
  assert.equal(sheetTrayItems(env).length, 2);
  for (const item of sheetTrayItems(env)) {
    const [edit, img, remove] = item.childNodes;
    assert.ok(edit.classList.contains("attachment__edit"), "pencil first (left)");
    assert.ok(img.classList.contains("attachment__img"), "thumbnail second");
    assert.ok(remove.classList.contains("attachment__remove"), "cross last (right)");
  }

  // Повторная правка первой карандашом её миниатюры не трогает вторую.
  clickSheetEdit(env, 0);
  assert.equal(env.ink.getStrokes().length, 1);
  env.ink.addStroke();
  env.panel.elements.doneButton.click();
  assert.deepEqual(docsOf(env).map((d) => d.strokes.length), [2, 2]);

  // Удаление второй крестиком её миниатюры не трогает первую.
  clickSheetRemove(env, 1);
  assert.equal(docsOf(env).length, 1);
  assert.equal(docsOf(env)[0].strokes.length, 2);
  await tick();
  assert.equal(env.draftFactory.get("u1", "c1")?.documents.length, 1, "removal persists to the draft");
});

test("tray attachment edit: safe local copy, original-eye, colour and zoom, Done takes the tray image, send ships the marked copy", async () => {
  const env = makeEnv();
  await tick();
  const takeCalls = [];
  env.composer.takeImage = (id, src) => { takeCalls.push([id, src]); return true; };
  env.panel.hooks.editAttachment({ id: "att1", src: "https://cdn.example.com/photo.png" });
  await tick();

  // Внешний URL декодирован в собственную копию: ни стор, ни payload чужой URL не видят.
  assert.deepEqual(env.decodeCalls, ["https://cdn.example.com/photo.png"]);
  const docs = docsOf(env);
  assert.equal(docs.length, 1);
  assert.equal(docs[0].source, "data:image/jpeg;base64,SAFE");
  assert.equal(docs[0].includeOriginal, false, "with-original option is explicitly off by default");
  assert.equal(env.panel.elements.editorView.hidden, false, "editor opens on the attachment");
  assert.equal(env.ink.backgrounds.at(-1)?.decodedFrom, "https://cdn.example.com/photo.png");
  // Исходник виден при первом открытии ДО любого штриха (штрихов ещё нет).
  assert.equal(env.ink.getStrokes().length, 0);
  assert.equal(env.ink.showOriginalCalls.at(-1), true, "original shown on first open");
  assert.equal(env.panel.elements.eyeButton.getAttribute("aria-pressed"), "true");

  // Глаз — переключатель показа: прячет и возвращает оригинал в просмотре.
  assert.equal(env.panel.elements.eyeButton.disabled, false);
  env.panel.elements.eyeButton.click();
  assert.equal(env.ink.showOriginalCalls.at(-1), false);
  assert.equal(env.panel.elements.eyeButton.getAttribute("aria-pressed"), "false");
  env.panel.elements.eyeButton.click();
  assert.equal(env.ink.showOriginalCalls.at(-1), true);
  assert.equal(env.panel.elements.eyeButton.getAttribute("aria-pressed"), "true");

  // Цвет пера и масштаб доходят до движка и подписи.
  env.panel.elements.colorButtons[1].click();
  assert.equal(env.ink.colors.at(-1), "#d92d20");
  env.panel.elements.zoomInButton.click();
  assert.equal(env.ink.zoom, 1.5);
  assert.equal(env.panel.elements.zoomValue.textContent, "150%");

  env.ink.addStroke();
  env.panel.elements.doneButton.click();
  assert.deepEqual(takeCalls, [["att1", "https://cdn.example.com/photo.png"]], "Done takes the tray image exactly once");

  // Отправка: только разметка на фоне оригинала — необработанный оригинал вместо правки не уходит.
  assert.equal(env.panel.hooks.beforeSubmit(), true);
  env.sendButton.click();
  assert.equal(env.sent.length, 1);
  const [, images, , ack] = env.sent[0];
  assert.equal(images.length, 1);
  assert.match(images[0], /^data:image\/jpeg;base64,MARKED1B/, "marked copy composited on the original");
  ack.onAccepted({ contextId: "c1" });
  assert.equal(docsOf(env).length, 0, "accepted sheet is removed");
});

test("image sheet reopen: original shown again before any new stroke, marks and send-by-default untouched", async () => {
  const env = makeEnv();
  await tick();
  env.panel.hooks.editAttachment({ id: "att1", src: "data:image/png;base64,ORIG" });
  await tick();

  // Первое открытие: фон уже стоит и показ включён, штрихов ещё нет.
  assert.equal(env.ink.getStrokes().length, 0, "no strokes yet on first open");
  assert.equal(env.ink.backgrounds.at(-1)?.decodedFrom, "data:image/png;base64,ORIG");
  assert.equal(env.ink.showOriginalCalls.at(-1), true, "original shown on first open");
  assert.equal(env.ink.backgroundPendingCalls.at(-1), false, "decoded background: drawing is not held");

  env.ink.addStroke();
  env.panel.elements.doneButton.click();
  assert.equal(docsOf(env).length, 1);
  assert.equal(docsOf(env)[0].includeOriginal, false, "with-original send default unchanged by viewing");

  // Повторное открытие миниатюры: тот же фон, показ снова включён ДО новых
  // штрихов, старая пометка на месте.
  clickSheetEdit(env, 0);
  assert.equal(env.ink.backgrounds.at(-1)?.decodedFrom, "data:image/png;base64,ORIG");
  assert.equal(env.ink.showOriginalCalls.at(-1), true, "original shown again on reopen");
  assert.equal(env.panel.elements.eyeButton.getAttribute("aria-pressed"), "true");
  assert.equal(env.ink.getStrokes().length, 1, "existing marks survive reopen");

  // Глаз выключили и закрыли панель; открытие карандашом миниатюры в лотке
  // снова показывает оригинал до первого штриха, пометки на месте.
  env.panel.elements.eyeButton.click();
  assert.equal(env.ink.showOriginalCalls.at(-1), false);
  env.panel.close();
  clickSheetEdit(env, 0);
  assert.equal(env.ink.showOriginalCalls.at(-1), true, "original shown again after close and reopen from the tray");
  assert.equal(env.ink.getStrokes().length, 1, "marks survive close/reopen too");

  // Отправка по умолчанию не изменилась: одна разметка без пары-оригинала.
  env.panel.elements.doneButton.click();
  env.sendButton.click();
  assert.equal(env.sent.length, 1);
  const [, images, , ack] = env.sent[0];
  assert.equal(images.length, 1, "only the marked copy ships by default");
  assert.match(images[0], /^data:image\/jpeg;base64,MARKED1B/);
  ack.onAccepted({ contextId: "c1" });
});

test("image sheet opened before its decode lands: the original appears in the open editor", async () => {
  let releaseDecode;
  const gate = new Promise((resolve) => { releaseDecode = resolve; });
  const decodeImage = async (src) => {
    await gate;
    return { image: { decodedFrom: src }, dataUrl: src };
  };
  const db = new Map([["u1|c1", {
    text: "",
    documents: [{ id: "doc-late", strokes: [{ points: [{ x: 1, y: 2, w: 3 }] }], source: "data:image/png;base64,LATE", includeOriginal: false }],
  }]]);
  const env = makeEnv({ db, decodeImage });
  await tick();

  // Открыли карандашом миниатюры в лотке до конца декода: фона ещё нет, но
  // показ уже включён, пометка цела.
  clickSheetEdit(env, 0);
  assert.equal(env.ink.backgrounds.at(-1), null, "decode has not landed yet");
  assert.equal(env.ink.showOriginalCalls.at(-1), true);
  assert.equal(env.ink.backgroundPendingCalls.at(-1), true, "pen held until the background lands");
  assert.equal(env.ink.getStrokes().length, 1);

  releaseDecode();
  await tick();
  assert.equal(env.ink.backgrounds.at(-1)?.decodedFrom, "data:image/png;base64,LATE");
  assert.equal(env.ink.showOriginalCalls.at(-1), true, "late decode turns the original on in the open editor");
  assert.equal(env.ink.backgroundPendingCalls.at(-1), false, "held pen released when the background lands");
  assert.equal(env.ink.getStrokes().length, 1, "marks untouched by the late decode");
});

test("decode origin: data/blob and same-origin workspace URLs skip CORS, a foreign origin gets anonymous", () => {
  const origin = "https://grid.example.com";
  assert.equal(imageCrossOriginFor("data:image/png;base64,AAA", origin), null);
  assert.equal(imageCrossOriginFor("blob:https://grid.example.com/9b1c", origin), null);
  assert.equal(imageCrossOriginFor("/api/workspace/files/pic.png?context=c1", origin), null);
  assert.equal(imageCrossOriginFor("https://grid.example.com/api/workspace/files/pic.png?context=c1", origin), null);
  assert.equal(imageCrossOriginFor("https://cdn.example.com/pic.png", origin), "anonymous");
  assert.equal(imageCrossOriginFor("//cdn.example.com/pic.png", origin), "anonymous");
});

test("with-original: only the editor option pairs a sheet, and the ordinary composer send ships it", async () => {
  const env = makeEnv();
  await tick();
  const annotate = async (src) => {
    env.fireAnnotate(src);
    await tick();
    env.ink.addStroke();
    env.panel.elements.doneButton.click();
  };
  await annotate("data:image/png;base64,ONE");
  await annotate("data:image/png;base64,TWO");
  assert.equal(docsOf(env).length, 2);

  clickSheetEdit(env, 0);
  const checkbox = env.panel.elements.withOriginalInput;
  assert.equal(checkbox.checked, false, "option starts explicitly off");
  assert.equal(env.panel.elements.editorView.find("notebook__withOriginalInput"), checkbox, "the option lives only inside the editor");
  checkbox.checked = true;
  fireEl(checkbox, "change");
  env.panel.elements.doneButton.click();
  assert.deepEqual(docsOf(env).map((d) => d.includeOriginal), [true, false]);

  const kind = (u) => (u.includes("ONE") ? "orig1" : u.includes("TWO") ? "orig2" : "marked");
  // У панели своей отправки нет: ни кнопок Send/Send both, ни сводки.
  assert.equal(env.panel.elements.sendButton, undefined, "panel has no send button of its own");
  assert.equal(env.panel.elements.sendBothButton, undefined, "Send both is gone with the overview");
  assert.equal(env.root.find("notebook__send"), null);
  assert.equal(env.root.find("notebook__sendBoth"), null);
  assert.equal(env.root.find("notebook__sendSummary"), null, "no counters/summary panel at rest");

  // Штатная отправка композера: пара только у листа с включённой опцией.
  env.sendButton.click();
  assert.equal(env.sent.length, 1);
  assert.deepEqual(env.sent[0][1].map(kind), ["orig1", "marked", "marked"], "pair only where the option is on");
  env.sent[0][3].onRefused({ contextId: "c1", reason: "unconfirmed" });

  // Повторная обычная отправка ничего не «досылает оба»: опция второго
  // листа по-прежнему выключена, пока её не включат в его редакторе.
  env.sendButton.click();
  assert.equal(env.sent.length, 2);
  assert.deepEqual(env.sent[1][1].map(kind), ["orig1", "marked", "marked"], "no one-off pairing exists outside the editor option");
  assert.deepEqual(docsOf(env).map((d) => d.includeOriginal), [true, false], "plain resend does not rewrite the per-sheet option");
  env.sent[1][3].onRefused({ contextId: "c1", reason: "unconfirmed" });

  // Включаем опцию второму листу в его редакторе — и обе пары уходят
  // той же единственной штатной отправкой.
  clickSheetEdit(env, 1);
  assert.equal(checkbox.checked, false, "second sheet option also starts off");
  checkbox.checked = true;
  fireEl(checkbox, "change");
  env.panel.elements.doneButton.click();
  assert.deepEqual(docsOf(env).map((d) => d.includeOriginal), [true, true]);
  env.sendButton.click();
  assert.equal(env.sent.length, 3);
  assert.deepEqual(env.sent[2][1].map(kind), ["orig1", "marked", "orig2", "marked"], "both pairs only after each editor opted in");
  env.sent[2][3].onRefused({ contextId: "c1", reason: "unconfirmed" });
});

test("history annotate creates a sheet without touching the message; empty Done and Cancels leave no trace", async () => {
  const env = makeEnv();
  await tick();
  const takeCalls = [];
  env.composer.takeImage = (...args) => { takeCalls.push(args); return true; };

  env.fireAnnotate("data:image/png;base64,HIST");
  await tick();
  assert.equal(env.panel.elements.editorView.hidden, false, "annotate opens the editor on a new sheet");
  env.panel.elements.doneButton.click();
  assert.equal(docsOf(env).length, 0, "Done with no marks leaves no sheet behind");

  env.panel.hooks.editAttachment({ id: "att9", src: "data:image/png;base64,TRAY" });
  await tick();
  env.ink.addStroke();
  env.panel.elements.cancelButton.click();
  assert.equal(docsOf(env).length, 0, "Cancel drops the brand-new sheet");
  assert.deepEqual(takeCalls, [], "Cancel never takes the tray image — the original stays in the tray");
});

test("Cancel rolls an existing sheet back to the strokes it had when editing started", async () => {
  const env = makeEnv();
  await tick();
  env.panel.open();
  env.ink.addStroke();
  env.panel.elements.doneButton.click();

  clickSheetEdit(env, 0);
  env.ink.addStroke();
  env.ink.addStroke();
  assert.equal(env.ink.getStrokes().length, 3);
  env.panel.elements.cancelButton.click();
  assert.equal(docsOf(env)[0].strokes.length, 1, "rolled back to the baseline");
  assert.equal(env.panel.isOpen, false, "Cancel collapses the editor to rest, no overview");
  assert.equal(env.panel.elements.editorView.hidden, true);

  clickSheetEdit(env, 0);
  assert.equal(env.ink.getStrokes().length, 1, "reopening shows the rolled-back sheet");
  env.panel.elements.doneButton.click();
});

test("open editor blocks the send; a broken marked export refuses everything, nothing partial", async () => {
  const env = makeEnv();
  await tick();
  env.panel.open();
  env.ink.addStroke();
  assert.equal(env.panel.hooks.beforeSubmit(), false, "unfinished editing blocks submit as a whole");
  env.sendButton.click();
  assert.equal(env.sent.length, 0, "nothing is sent while editing is unfinished");
  env.panel.elements.doneButton.click();
  assert.equal(env.panel.hooks.beforeSubmit(), true);

  env.ink.failExports = true;
  assert.throws(() => env.panel.hooks.sheetImages(), "broken export throws out of sheetImages");
  env.sendButton.click();
  assert.equal(env.sent.length, 0, "export failure sends nothing at all");
  env.ink.failExports = false;
  assert.equal(docsOf(env).length, 1, "sheets survive the failed send");
});

test("documents roundtrip a reload with stable ids; legacy migrates; a late edit after submit survives acceptance", async () => {
  const first = makeEnv();
  await tick();
  first.fireAnnotate("data:image/png;base64,PERSIST");
  await tick();
  first.ink.addStroke();
  const checkbox = first.panel.elements.withOriginalInput;
  checkbox.checked = true;
  fireEl(checkbox, "change");
  first.panel.elements.doneButton.click();
  first.openButton.click();
  first.ink.addStroke();
  first.ink.addStroke();
  first.panel.elements.doneButton.click();
  await tick();
  const before = docsOf(first);
  assert.equal(before.length, 2);
  const db = first.draftFactory.db;

  const reloaded = makeEnv({ db });
  await tick();
  assert.deepEqual(docsOf(reloaded), before, "same documents with the same ids after a reload");

  const legacyDb = new Map([["u1|c1", { text: "old", strokes: [{ points: [{ x: 1, y: 1, w: 2 }] }] }]]);
  const legacy = makeEnv({ db: legacyDb });
  await tick();
  assert.equal(docsOf(legacy).length, 1, "legacy strokes become one document");
  assert.equal(docsOf(legacy)[0].source, null);
  assert.equal(docsOf(legacy)[0].strokes.length, 1);

  // Отправляем обе страницы; вторую успеваем поправить до принятия.
  reloaded.sendButton.click();
  assert.equal(reloaded.sent.length, 1);
  assert.equal(reloaded.sent[0][1].length, 3, "original + marked for the first, marked for the second");
  const ack = reloaded.sent[0][3];
  clickSheetEdit(reloaded, 1);
  reloaded.ink.addStroke();
  ack.onAccepted({ contextId: "c1" });
  const left = docsOf(reloaded);
  assert.equal(left.length, 1, "unchanged sheet removed, late-edited one survives");
  assert.equal(left[0].id, before[1].id);
  assert.equal(left[0].strokes.length, 3, "the late stroke is not lost");
  reloaded.panel.elements.doneButton.click();
});

test("a broken source image creates no sheet, shows an error and keeps existing sheets", async () => {
  const env = makeEnv();
  await tick();
  env.panel.open();
  env.ink.addStroke();
  env.panel.elements.doneButton.click();
  const before = docsOf(env);

  env.panel.hooks.editAttachment({ id: "bad", src: "https://example.com/broken.png" });
  await tick();
  assert.deepEqual(docsOf(env), before, "existing sheets are untouched");
  assert.equal(env.panel.elements.errorEl.hidden, false);
  assert.match(env.panel.elements.errorEl.textContent, /could not be loaded/i);
});

test("multi-sheet styling: only the editor view remains; sheet thumbs use the shared tray styles", () => {
  const css = readFileSync(new URL("../apps/web_chat/styles/notebook.css", import.meta.url), "utf8");
  assert.ok(css.includes(".notebook__editorView[hidden]"), "only one view is visible at a time");
  assert.ok(!css.includes(".notebook__overviewView"), "the overview view is gone");
  assert.ok(!css.includes(".notebook__sendSummary"), "no send counters/summary styling remains");
  assert.ok(!css.includes(".notebook__docThumb"), "per-sheet thumbnails no longer live in the panel stylesheet");
  assert.ok(!css.includes(".notebook__thumbRemove"), "sheet removal is the tray cross, not a panel button");
  assert.ok(!css.includes(".notebook__title"), "no persistent NOTEBOOK title bar remains");
  const trayCss = readFileSync(new URL("../apps/web_chat/styles/chat.css", import.meta.url), "utf8");
  assert.ok(trayCss.includes(".attachment__edit"), "tray pencil (left) is styled once, shared by sheets and images");
  assert.ok(trayCss.includes(".attachment__remove"), "tray cross (right) is styled once, shared by sheets and images");
  assert.ok(css.includes(".notebook__color[aria-pressed=\"true\"]"), "active pen colour is marked");
  assert.ok(css.includes(".notebook__withOriginalInput"), "with-original option is styled");
  assert.ok(css.includes(".notebook__panel--fullscreen .notebook__editorView"), "editor stretches inside fullscreen");
});
