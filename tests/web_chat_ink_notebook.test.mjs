// Изолированные тесты блокнота: фейковые canvas/context/scrollArea без DOM.
import test from "node:test";
import assert from "node:assert/strict";
import {
  createInkNotebook,
  inkWidthForPressure,
  normalizeStrokes,
  PEN_DEFAULT_WIDTH,
} from "../apps/web_chat/js/ui/ink-notebook.js";

/** Контекст, который записывает сегменты, дуги, заливки и вызовы transform. */
class FakeContext {
  constructor() {
    this.segments = [];
    this.arcsDrawn = [];
    this.imagesDrawn = [];
    this.fillRects = [];
    this.clearRects = [];
    this.transforms = [];
    this.path = [];
    this.pendingArc = null;
    this.currentTransform = null;
    this.lineWidth = 1;
    this.strokeStyle = "";
    this.fillStyle = "";
    this.lineCap = "";
    this.lineJoin = "";
  }
  setTransform(a, b, c, d, e, f) {
    this.currentTransform = [a, b, c, d, e, f];
    this.transforms.push(this.currentTransform);
  }
  clearRect(x, y, width, height) { this.clearRects.push({ x, y, width, height }); }
  fillRect(x, y, width, height) {
    this.fillRects.push({ x, y, width, height, fillStyle: this.fillStyle, transform: this.currentTransform });
  }
  drawImage(image, x, y, width, height) {
    this.imagesDrawn.push({ image, x, y, width, height });
  }
  beginPath() { this.path = []; this.pendingArc = null; }
  moveTo(x, y) { this.path = [{ x, y }]; }
  lineTo(x, y) { this.path.push({ x, y }); }
  stroke() {
    for (let i = 1; this.path.length - i > 0; i += 1) {
      const a = this.path[i - 1];
      const b = this.path[i];
      this.segments.push({ x1: a.x, y1: a.y, x2: b.x, y2: b.y, width: this.lineWidth, style: this.strokeStyle });
    }
  }
  arc(x, y, r) { this.pendingArc = { x, y, r }; }
  fill() {
    if (this.pendingArc) this.arcsDrawn.push({ ...this.pendingArc, fillStyle: this.fillStyle });
  }
  closePath() {}
}

/** Холст с прямоугольником, слушателями PointerEvent и захватом указателя. */
class FakeCanvas {
  constructor(ownerDocument = null) {
    this.ownerDocument = ownerDocument;
    this.width = 480;
    this.height = 360;
    this.clientWidth = 400;
    this.clientHeight = 300;
    this.rect = { left: 100, top: 50, width: 400, height: 300 };
    this.style = {};
    this.listeners = new Map();
    this.context = new FakeContext();
    this.captured = new Set();
    this.released = [];
    this.dataUrlCalls = [];
  }
  getContext(type) { this.contextType = type; return this.context; }
  getBoundingClientRect() { return { ...this.rect }; }
  addEventListener(type, fn) {
    if (!this.listeners.has(type)) this.listeners.set(type, new Set());
    this.listeners.get(type).add(fn);
  }
  removeEventListener(type, fn) { this.listeners.get(type)?.delete(fn); }
  dispatch(type, props = {}) {
    const event = {
      type, pointerId: 1, pointerType: "mouse", pressure: 0.5, button: 0,
      isPrimary: true, clientX: 0, clientY: 0, defaultPrevented: false,
      preventDefault() { this.defaultPrevented = true; },
      ...props,
    };
    const set = this.listeners.get(type);
    if (set) for (const fn of [...set]) fn(event);
    return event;
  }
  setPointerCapture(id) { this.captured.add(id); }
  releasePointerCapture(id) { this.released.push(id); this.captured.delete(id); }
  hasPointerCapture(id) { return this.captured.has(id); }
  toDataURL(type, quality) {
    this.dataUrlCalls.push({ type, quality, width: this.width, height: this.height });
    return ["data:", type, ";base64,FAKE-", this.width, "x", this.height].join("");
  }
}

/** Окно-подделка: DPR, resize и ResizeObserver под контролем теста. */
class FakeWindow {
  constructor(dpr = 1) {
    this.devicePixelRatio = dpr;
    this.listeners = new Map();
    this.observers = [];
    const self = this;
    this.ResizeObserver = class FakeResizeObserver {
      constructor(callback) {
        this.callback = callback;
        this.targets = [];
        this.disconnected = false;
        self.observers.push(this);
      }
      observe(target) { this.targets.push(target); }
      disconnect() { this.disconnected = true; }
      trigger() { this.callback([], this); }
    };
  }
  addEventListener(type, fn) {
    if (!this.listeners.has(type)) this.listeners.set(type, new Set());
    this.listeners.get(type).add(fn);
  }
  removeEventListener(type, fn) { this.listeners.get(type)?.delete(fn); }
  fire(type) {
    const set = this.listeners.get(type);
    if (set) for (const fn of [...set]) fn({ type });
  }
}

class FakeDocument {
  constructor(view) { this.defaultView = view; this.created = []; }
  createElement(tag) {
    if (tag !== "canvas") throw new Error("fake document knows only canvas");
    const canvas = new FakeCanvas(this);
    this.created.push(canvas);
    return canvas;
  }
}

function makeEnv(options = {}) {
  const { dpr = 1, width = 400, height = 300, left = 100, top = 50, scrollLeft = 20, scrollTop = 10 } = options;
  const view = new FakeWindow(dpr);
  const doc = new FakeDocument(view);
  const canvas = new FakeCanvas(doc);
  canvas.clientWidth = width;
  canvas.clientHeight = height;
  canvas.rect = { left, top, width, height };
  const scrollArea = { scrollLeft, scrollTop, clientWidth: width, clientHeight: height };
  const changes = [];
  const notebook = createInkNotebook({
    canvas, scrollArea,
    onChange: (strokes, flags) => { changes.push({ strokes, flags }); },
  });
  return { view, doc, canvas, context: canvas.context, scrollArea, changes, notebook };
}

/** Отправить событие в логических координатах холста (масштаб один к одному). */
function send(env, type, x, y, props = {}) {
  return env.canvas.dispatch(type, {
    clientX: env.canvas.rect.left + x,
    clientY: env.canvas.rect.top + y,
    ...props,
  });
}

function drawStroke(env, points, props = {}) {
  const normalized = points.map((point) => (Array.isArray(point) ? { x: point[0], y: point[1] } : point));
  const first = normalized[0];
  const last = normalized[normalized.length - 1];
  send(env, "pointerdown", first.x, first.y, props);
  for (let i = 1; normalized.length - i > 0; i += 1) {
    send(env, "pointermove", normalized[i].x, normalized[i].y, props);
  }
  send(env, "pointerup", last.x, last.y, { ...props, pressure: 0 });
}

function widths(stroke) { return stroke.points.map((point) => point.w); }
test("чистая функция ширины: давление клампится, ноль и NaN означают без вариации", () => {
  assert.equal(inkWidthForPressure(0.5), 4);
  assert.equal(inkWidthForPressure(2), 7);
  assert.equal(inkWidthForPressure(0), PEN_DEFAULT_WIDTH);
  assert.equal(inkWidthForPressure(Number.NaN), PEN_DEFAULT_WIDTH);
  assert.equal(inkWidthForPressure(undefined), PEN_DEFAULT_WIDTH);
});

test("перо: слабый нажим даёт узкую линию, сильный — широкую, контекст это видит", () => {
  const weak = makeEnv();
  const strong = makeEnv();
  drawStroke(weak, [[10, 10], [60, 10]], { pointerType: "pen", pressure: 0.1, pointerId: 7 });
  drawStroke(strong, [[10, 10], [60, 10]], { pointerType: "pen", pressure: 0.9, pointerId: 7 });
  const weakStroke = weak.notebook.getStrokes()[0];
  const strongStroke = strong.notebook.getStrokes()[0];
  assert.deepEqual(widths(weakStroke), [1.6, 1.6]);
  assert.deepEqual(widths(strongStroke), [6.4, 6.4]);
  assert.ok(widths(strongStroke)[0] > widths(weakStroke)[0]);
  const weakSegment = weak.context.segments.at(-1);
  const strongSegment = strong.context.segments.at(-1);
  assert.ok(strongSegment.width > weakSegment.width);
  assert.equal(weakSegment.x1, 10);
  assert.equal(strongSegment.x2, 60);
});

test("перо: нажим меняется внутри штриха, а pointerup с нулём не добавляет кончик", () => {
  const env = makeEnv();
  const pen = { pointerType: "pen", pointerId: 3 };
  send(env, "pointerdown", 10, 10, { ...pen, pressure: 0.2 });
  send(env, "pointermove", 50, 10, { ...pen, pressure: 0.8 });
  assert.equal(env.changes.length, 0);
  assert.equal(env.notebook.getStrokes().length, 0);
  send(env, "pointerup", 90, 10, { ...pen, pressure: 0 });
  const strokes = env.notebook.getStrokes();
  assert.equal(strokes.length, 1);
  assert.equal(strokes[0].points.length, 2);
  assert.deepEqual(strokes[0].points.map((point) => point.x), [10, 50]);
  assert.deepEqual(widths(strokes[0]), [2.2, 5.8]);
  assert.equal(env.changes.length, 1);
  assert.deepEqual(env.changes[0].flags, { canUndo: true, canRedo: false });
});

test("мышь, палец и перо без вариации рисуют постоянной шириной", () => {
  const mouse = makeEnv();
  drawStroke(mouse, [[10, 10], [60, 10]], { pointerType: "mouse", pressure: 0.9, pointerId: 1 });
  assert.deepEqual(widths(mouse.notebook.getStrokes()[0]), [PEN_DEFAULT_WIDTH, PEN_DEFAULT_WIDTH]);

  const touch = makeEnv();
  touch.notebook.setDrawWithTouch(true);
  drawStroke(touch, [[10, 10], [60, 10]], { pointerType: "touch", pressure: 0.9, pointerId: 2 });
  assert.deepEqual(widths(touch.notebook.getStrokes()[0]), [PEN_DEFAULT_WIDTH, PEN_DEFAULT_WIDTH]);

  const penZero = makeEnv();
  drawStroke(penZero, [[10, 10], [60, 10]], { pointerType: "pen", pressure: 0, pointerId: 3 });
  assert.deepEqual(widths(penZero.notebook.getStrokes()[0]), [PEN_DEFAULT_WIDTH, PEN_DEFAULT_WIDTH]);

  const penMissing = makeEnv();
  drawStroke(penMissing, [[10, 10], [60, 10]], { pointerType: "pen", pressure: undefined, pointerId: 3 });
  assert.deepEqual(widths(penMissing.notebook.getStrokes()[0]), [PEN_DEFAULT_WIDTH, PEN_DEFAULT_WIDTH]);
});

test("касание без движения даёт одну точку-штрих и дугу на холсте", () => {
  const env = makeEnv();
  drawStroke(env, [[30, 40]], { pointerType: "pen", pressure: 0.5, pointerId: 9 });
  const strokes = env.notebook.getStrokes();
  assert.equal(strokes[0].points.length, 1);
  assert.equal(env.context.arcsDrawn.at(-1).x, 30);
  assert.equal(env.context.arcsDrawn.at(-1).y, 40);
  assert.equal(env.context.arcsDrawn.at(-1).r, 2);
});
test("координаты: точка считается от rect холста и не плывёт при прокрутке", () => {
  const env = makeEnv();
  const pen = { pointerType: "pen", pressure: 0.5, pointerId: 4 };
  send(env, "pointerdown", 50, 50, pen);
  // Прокрутили область на 100 пикселей: rect уехал, та же точка холста — новые client-координаты.
  env.canvas.rect.left = 0;
  env.canvas.rect.top = -50;
  env.canvas.dispatch("pointermove", { ...pen, clientX: 70, clientY: 0 });
  env.canvas.dispatch("pointerup", { ...pen, pressure: 0, clientX: 70, clientY: 0 });
  const points = env.notebook.getStrokes()[0].points;
  assert.deepEqual(points.map((point) => [point.x, point.y]), [[50, 50], [70, 50]]);
});

test("координаты: CSS-сжатие холста вдвое удваивает логические смещения", () => {
  const env = makeEnv();
  env.canvas.rect.width = 200;
  env.canvas.rect.height = 150;
  const pen = { pointerType: "pen", pressure: 0.5, pointerId: 4 };
  env.canvas.dispatch("pointerdown", { ...pen, clientX: 150, clientY: 100 });
  env.canvas.dispatch("pointermove", { ...pen, clientX: 200, clientY: 100 });
  env.canvas.dispatch("pointerup", { ...pen, pressure: 0, clientX: 200, clientY: 100 });
  assert.deepEqual(env.notebook.getStrokes()[0].points.map((point) => point.x), [100, 200]);
});

test("смежные точки coalesced-движения попадают в штрих по порядку", () => {
  const env = makeEnv();
  const pen = { pointerType: "pen", pressure: 0.5, pointerId: 5 };
  send(env, "pointerdown", 10, 10, pen);
  const left = env.canvas.rect.left;
  const top = env.canvas.rect.top;
  send(env, "pointermove", 50, 10, {
    ...pen,
    getCoalescedEvents: () => [30, 40].map((x) => ({ ...pen, clientX: left + x, clientY: top + 10 })),
  });
  send(env, "pointerup", 50, 10, { ...pen, pressure: 0 });
  assert.deepEqual(env.notebook.getStrokes()[0].points.map((point) => point.x), [10, 30, 40]);
});

test("захват указателя: чужой pointerId игнорируется, ладонь не рисует поверх пера", () => {
  const env = makeEnv();
  env.notebook.setDrawWithTouch(true);
  const pen = { pointerType: "pen", pressure: 0.5, pointerId: 7 };
  send(env, "pointerdown", 10, 10, pen);
  assert.equal(env.canvas.captured.has(7), true);
  send(env, "pointermove", 30, 10, { pointerType: "pen", pressure: 0.5, pointerId: 99 });
  send(env, "pointerdown", 20, 20, { pointerType: "touch", pressure: 0.5, pointerId: 8 });
  send(env, "pointermove", 35, 20, { pointerType: "touch", pressure: 0.5, pointerId: 8 });
  send(env, "pointermove", 60, 10, pen);
  send(env, "pointerup", 60, 10, { ...pen, pressure: 0 });
  assert.equal(env.canvas.captured.has(7), false);
  assert.ok(env.canvas.released.includes(7));
  assert.deepEqual(env.notebook.getStrokes()[0].points.map((point) => [point.x, point.y]), [[10, 10], [60, 10]]);
});

test("перо прерывает активный палец: черновик пальца отбрасывается", () => {
  const env = makeEnv();
  env.notebook.setDrawWithTouch(true);
  const touch = { pointerType: "touch", pressure: 0.5, pointerId: 1 };
  const pen = { pointerType: "pen", pressure: 0.5, pointerId: 2 };
  send(env, "pointerdown", 10, 10, touch);
  send(env, "pointermove", 30, 10, touch);
  send(env, "pointerdown", 50, 50, pen);
  send(env, "pointermove", 35, 10, touch);
  send(env, "pointermove", 70, 50, pen);
  send(env, "pointerup", 35, 10, { ...touch, pressure: 0 });
  send(env, "pointerup", 70, 50, { ...pen, pressure: 0 });
  assert.deepEqual(env.notebook.getStrokes()[0].points.map((point) => [point.x, point.y]), [[50, 50], [70, 50]]);
});
test("палец по умолчанию рисует постоянной шириной, touchAction перекрывает прокрутку", () => {
  const env = makeEnv();
  assert.equal(env.canvas.style.touchAction, "none");
  drawStroke(env, [[10, 10], [60, 10]], { pointerType: "touch", pressure: 0.5, pointerId: 1 });
  assert.equal(env.notebook.getStrokes().length, 1);
  assert.equal(env.changes.length, 1);
  assert.deepEqual(widths(env.notebook.getStrokes()[0]), [PEN_DEFAULT_WIDTH, PEN_DEFAULT_WIDTH]);
  // Совместимость со старой панелью: явный false снова отдаёт жест прокрутке.
  env.notebook.setDrawWithTouch(false);
  assert.equal(env.canvas.style.touchAction, "auto");
  drawStroke(env, [[10, 30], [60, 30]], { pointerType: "touch", pressure: 0.5, pointerId: 1 });
  assert.equal(env.notebook.getStrokes().length, 1);
  env.notebook.setDrawWithTouch(true);
  assert.equal(env.canvas.style.touchAction, "none");
  drawStroke(env, [[10, 30], [60, 30]], { pointerType: "touch", pressure: 0.5, pointerId: 1 });
  assert.equal(env.notebook.getStrokes().length, 2);
});

test("режим руки двигает scrollArea мышью и ничего не рисует", () => {
  const env = makeEnv();
  env.notebook.setTool("hand");
  assert.equal(env.canvas.style.touchAction, "auto");
  assert.equal(env.canvas.style.cursor, "grab");
  const mouse = { pointerType: "mouse", pressure: 0.5, pointerId: 1 };
  send(env, "pointerdown", 100, 100, mouse);
  const moveEvent = send(env, "pointermove", 80, 70, mouse);
  assert.equal(moveEvent.defaultPrevented, true);
  send(env, "pointerup", 80, 70, { ...mouse, pressure: 0 });
  assert.equal(env.scrollArea.scrollLeft, 40);
  assert.equal(env.scrollArea.scrollTop, 40);
  assert.equal(env.notebook.getStrokes().length, 0);
  assert.equal(env.changes.length, 0);
  // Неизвестный инструмент не ломает текущий режим.
  env.notebook.setTool("bogus");
  drawStroke(env, [[10, 10], [60, 10]], mouse);
  assert.equal(env.notebook.getStrokes().length, 0);
});

test("смена инструмента во время штриха отбрасывает черновик", () => {
  const env = makeEnv();
  const pen = { pointerType: "pen", pressure: 0.5, pointerId: 6 };
  send(env, "pointerdown", 10, 10, pen);
  send(env, "pointermove", 40, 10, pen);
  env.notebook.setTool("eraser");
  send(env, "pointermove", 80, 10, pen);
  send(env, "pointerup", 80, 10, { ...pen, pressure: 0 });
  assert.equal(env.notebook.getStrokes().length, 0);
  assert.equal(env.changes.length, 0);
});

test("выключение рисования пальцем во время пальцевого штриха отбрасывает его", () => {
  const env = makeEnv();
  env.notebook.setDrawWithTouch(true);
  const touch = { pointerType: "touch", pressure: 0.5, pointerId: 1 };
  send(env, "pointerdown", 10, 10, touch);
  send(env, "pointermove", 40, 10, touch);
  env.notebook.setDrawWithTouch(false);
  send(env, "pointerup", 40, 10, { ...touch, pressure: 0 });
  assert.equal(env.notebook.getStrokes().length, 0);
  assert.equal(env.changes.length, 0);
});

test("destroy снимает слушатели холста и resize окна, повторный вызов безопасен", () => {
  const env = makeEnv();
  env.notebook.destroy();
  env.notebook.destroy();
  drawStroke(env, [[10, 10], [60, 10]], { pointerType: "pen", pressure: 0.5, pointerId: 1 });
  assert.equal(env.notebook.getStrokes().length, 0);
  assert.equal(env.view.observers[0].disconnected, true);
});
test("pointercancel отбрасывает штрих без фиксации и без уведомления", () => {
  const env = makeEnv();
  const pen = { pointerType: "pen", pressure: 0.5, pointerId: 6 };
  send(env, "pointerdown", 10, 10, pen);
  send(env, "pointermove", 40, 10, pen);
  send(env, "pointercancel", 40, 10, pen);
  assert.equal(env.notebook.getStrokes().length, 0);
  assert.equal(env.changes.length, 0);
  send(env, "pointermove", 80, 10, pen);
  send(env, "pointerup", 80, 10, { ...pen, pressure: 0 });
  assert.equal(env.notebook.getStrokes().length, 0);
  drawStroke(env, [[10, 20], [60, 20]], pen);
  assert.equal(env.notebook.getStrokes().length, 1);
  assert.equal(env.changes.length, 1);
});

test("cancelStroke отбрасывает активный штрих, в простое ничего не делает", () => {
  const env = makeEnv();
  env.notebook.cancelStroke();
  assert.equal(env.changes.length, 0);
  const pen = { pointerType: "pen", pressure: 0.5, pointerId: 6 };
  send(env, "pointerdown", 10, 10, pen);
  send(env, "pointermove", 40, 10, pen);
  env.notebook.cancelStroke();
  send(env, "pointerup", 40, 10, { ...pen, pressure: 0 });
  assert.equal(env.notebook.getStrokes().length, 0);
  assert.equal(env.changes.length, 0);
});

test("отмена ластика восстанавливает временно стёртое", () => {
  const env = makeEnv();
  env.notebook.setStrokes([
    { points: [{ x: 10, y: 10, w: 3 }, { x: 60, y: 10, w: 3 }] },
    { points: [{ x: 10, y: 40, w: 3 }, { x: 60, y: 40, w: 3 }] },
  ]);
  env.notebook.setTool("eraser");
  const mouse = { pointerType: "mouse", pressure: 0.5, pointerId: 1 };
  send(env, "pointerdown", 30, 10, mouse);
  // Частичный ластик временно разрезает первый штрих на два фрагмента.
  assert.equal(env.notebook.getStrokes().length, 3);
  send(env, "pointercancel", 30, 10, mouse);
  assert.equal(env.notebook.getStrokes().length, 2);
  assert.equal(env.changes.length, 0);
  assert.equal(env.notebook.undo(), false);
});
test("undo и redo ходят по истории, новая правка после undo чистит redo", () => {
  const env = makeEnv();
  const pen = { pointerType: "pen", pressure: 0.5, pointerId: 1 };
  const firstYs = () => env.notebook.getStrokes().map((stroke) => stroke.points[0].y);
  drawStroke(env, [[10, 10], [60, 10]], pen);
  drawStroke(env, [[10, 30], [60, 30]], pen);
  assert.equal(env.changes.length, 2);
  assert.deepEqual(env.changes.at(-1).flags, { canUndo: true, canRedo: false });

  assert.equal(env.notebook.undo(), true);
  assert.deepEqual(firstYs(), [10]);
  assert.deepEqual(env.changes.at(-1).flags, { canUndo: true, canRedo: true });
  assert.equal(env.notebook.undo(), true);
  assert.deepEqual(firstYs(), []);
  assert.deepEqual(env.changes.at(-1).flags, { canUndo: false, canRedo: true });
  const afterUndos = env.changes.length;
  assert.equal(env.notebook.undo(), false);
  assert.equal(env.changes.length, afterUndos);

  assert.equal(env.notebook.redo(), true);
  assert.equal(env.notebook.redo(), true);
  assert.deepEqual(firstYs(), [10, 30]);
  assert.equal(env.notebook.redo(), false);

  assert.equal(env.notebook.undo(), true);
  drawStroke(env, [[10, 50], [60, 50]], pen);
  assert.deepEqual(firstYs(), [10, 50]);
  assert.deepEqual(env.changes.at(-1).flags, { canUndo: true, canRedo: false });
});

test("setStrokes не уведомляет, сбрасывает историю и глубоко копирует вход", () => {
  const env = makeEnv();
  drawStroke(env, [[10, 10], [60, 10]], { pointerType: "pen", pressure: 0.5, pointerId: 1 });
  assert.equal(env.changes.length, 1);
  const input = [{ points: [{ x: 5, y: 6, w: 2 }, { x: 50, y: 6 }] }];
  env.notebook.setStrokes(input);
  assert.equal(env.changes.length, 1);
  assert.deepEqual(env.notebook.getStrokes(), [
    { points: [{ x: 5, y: 6, w: 2 }, { x: 50, y: 6, w: PEN_DEFAULT_WIDTH }] },
  ]);
  assert.equal(env.notebook.undo(), false);
  assert.equal(env.notebook.redo(), false);
  input[0].points[0].x = 999;
  assert.equal(env.notebook.getStrokes()[0].points[0].x, 5);
  const copy = env.notebook.getStrokes();
  copy[0].points[0].x = 888;
  copy.push({ points: [{ x: 1, y: 1, w: 1 }] });
  assert.equal(env.notebook.getStrokes().length, 1);
  assert.equal(env.notebook.getStrokes()[0].points[0].x, 5);
  env.changes[0].strokes[0].points[0].x = 777;
  assert.equal(env.notebook.getStrokes()[0].points[0].x, 5);
  env.notebook.setStrokes(null);
  assert.deepEqual(env.notebook.getStrokes(), []);
  env.notebook.setStrokes("not strokes");
  assert.deepEqual(env.notebook.getStrokes(), []);
});

test("normalizeStrokes терпим к внешним формам и отбрасывает мусор", () => {
  const normalized = normalizeStrokes([
    { points: [{ x: 1, y: 2, pressure: 0.5 }] },
    [{ x: 3, y: 4, width: 9 }],
    { pts: [{ x: 5, y: 6 }] },
    { x: [7, 8], y: [9, 10], w: [2, 2] },
    [[12, 13, 5]],
    { points: [{ x: "bad", y: 1 }, { x: 1, y: 1 }] },
    null,
    { points: [] },
    "junk",
  ]);
  assert.deepEqual(normalized, [
    { points: [{ x: 1, y: 2, w: 4 }] },
    { points: [{ x: 3, y: 4, w: 9 }] },
    { points: [{ x: 5, y: 6, w: PEN_DEFAULT_WIDTH }] },
    { points: [{ x: 7, y: 9, w: 2 }, { x: 8, y: 10, w: 2 }] },
    { points: [{ x: 12, y: 13, w: 5 }] },
    { points: [{ x: 1, y: 1, w: PEN_DEFAULT_WIDTH }] },
  ]);
});
test("ластик штрихов стирает штрих целиком по касанию сегмента и это одна запись истории", () => {
  const env = makeEnv();
  env.notebook.setStrokes([
    { points: [{ x: 10, y: 10, w: 3 }, { x: 60, y: 10, w: 3 }] },
    { points: [{ x: 10, y: 40, w: 3 }, { x: 60, y: 40, w: 3 }] },
  ]);
  env.notebook.setTool("strokeEraser");
  const mouse = { pointerType: "mouse", pressure: 0.5, pointerId: 1 };
  send(env, "pointerdown", 35, 10, mouse);
  send(env, "pointermove", 45, 10, mouse);
  assert.equal(env.changes.length, 0);
  send(env, "pointerup", 45, 10, { ...mouse, pressure: 0 });
  assert.equal(env.notebook.getStrokes().length, 1);
  assert.equal(env.notebook.getStrokes()[0].points[0].y, 40);
  assert.equal(env.changes.length, 1);
  assert.deepEqual(env.changes[0].flags, { canUndo: true, canRedo: false });
  assert.equal(env.notebook.undo(), true);
  assert.equal(env.notebook.getStrokes().length, 2);
});

test("ластик мимо всех штрихов ничего не меняет и не уведомляет", () => {
  const env = makeEnv();
  env.notebook.setStrokes([
    { points: [{ x: 10, y: 10, w: 3 }, { x: 60, y: 10, w: 3 }] },
  ]);
  env.notebook.setTool("eraser");
  const mouse = { pointerType: "mouse", pressure: 0.5, pointerId: 1 };
  send(env, "pointerdown", 30, 90, mouse);
  send(env, "pointermove", 40, 90, mouse);
  send(env, "pointerup", 40, 90, { ...mouse, pressure: 0 });
  assert.equal(env.notebook.getStrokes().length, 1);
  assert.equal(env.changes.length, 0);
  assert.equal(env.notebook.undo(), false);
});

test("одно движение ластика штрихов по двум штрихам фиксируется одним undo", () => {
  const env = makeEnv();
  env.notebook.setStrokes([10, 30, 50].map((y) => ({
    points: [{ x: 10, y, w: 3 }, { x: 60, y, w: 3 }],
  })));
  env.notebook.setTool("strokeEraser");
  const mouse = { pointerType: "mouse", pressure: 0.5, pointerId: 1 };
  send(env, "pointerdown", 30, 10, mouse);
  send(env, "pointermove", 30, 20, mouse);
  send(env, "pointerup", 30, 20, { ...mouse, pressure: 0 });
  assert.deepEqual(env.notebook.getStrokes().map((stroke) => stroke.points[0].y), [50]);
  assert.equal(env.changes.length, 1);
  assert.equal(env.notebook.undo(), true);
  assert.deepEqual(env.notebook.getStrokes().map((stroke) => stroke.points[0].y), [10, 30, 50]);
});

test("ластик-торец пера (button 5) частично режет штрих даже в режиме пера, а точку тоже стирает", () => {
  const env = makeEnv();
  env.notebook.setStrokes([
    { points: [{ x: 10, y: 10, w: 3 }, { x: 60, y: 10, w: 3 }] },
    { points: [{ x: 100, y: 100, w: 4 }] },
  ]);
  const barrel = { pointerType: "pen", pressure: 0, button: 5, pointerId: 2 };
  send(env, "pointerdown", 30, 10, barrel);
  send(env, "pointerup", 30, 10, barrel);
  const afterBarrel = env.notebook.getStrokes();
  assert.deepEqual(afterBarrel.map((stroke) => stroke.points[0].y), [10, 10, 100]);
  assert.deepEqual(afterBarrel[0].points.map((point) => point.x), [10, 14.5]);
  assert.deepEqual(afterBarrel[1].points.map((point) => point.x), [45.5, 60]);
  env.notebook.setTool("eraser");
  const mouse = { pointerType: "mouse", pressure: 0.5, pointerId: 1 };
  send(env, "pointerdown", 100, 100, mouse);
  send(env, "pointerup", 100, 100, { ...mouse, pressure: 0 });
  assert.equal(env.notebook.getStrokes().length, 2);
});
test("касание по умолчанию рисует и стирает обоими ластиками, а в hand жест уходит прокрутке", () => {
  const env = makeEnv();
  const touch = { pointerType: "touch", pressure: 0.5, pointerId: 1 };
  assert.equal(env.canvas.style.touchAction, "none");
  assert.equal(env.canvas.style.cursor, "crosshair");
  drawStroke(env, [[10, 10], [60, 10]], touch);
  assert.deepEqual(widths(env.notebook.getStrokes()[0]), [PEN_DEFAULT_WIDTH, PEN_DEFAULT_WIDTH]);
  env.notebook.setTool("eraser");
  assert.equal(env.canvas.style.touchAction, "none");
  assert.equal(env.canvas.style.cursor, "cell");
  send(env, "pointerdown", 35, 10, touch);
  send(env, "pointerup", 35, 10, { ...touch, pressure: 0 });
  assert.deepEqual(env.notebook.getStrokes(), [
    { points: [{ x: 10, y: 10, w: 3 }, { x: 19.5, y: 10, w: 3 }] },
    { points: [{ x: 50.5, y: 10, w: 3 }, { x: 60, y: 10, w: 3 }] },
  ]);
  env.notebook.setTool("strokeEraser");
  assert.equal(env.canvas.style.touchAction, "none");
  assert.equal(env.canvas.style.cursor, "cell");
  assert.equal(env.changes.length, 2);
  env.notebook.setTool("hand");
  assert.equal(env.canvas.style.touchAction, "auto");
  assert.equal(env.canvas.style.cursor, "grab");
  drawStroke(env, [[10, 30], [60, 30]], touch);
  assert.equal(env.notebook.getStrokes().length, 2);
  assert.equal(env.changes.length, 2);
  env.notebook.setTool("pen");
  assert.equal(env.canvas.style.touchAction, "none");
});

test("частичный ластик режет середину длинного отрезка одним undo и не закрашивает белым", () => {
  const env = makeEnv();
  const original = [{ points: [{ x: 10, y: 20, w: 3 }, { x: 210, y: 20, w: 3 }] }];
  env.notebook.setStrokes(original);
  const segmentsBefore = env.context.segments.length;
  env.notebook.setTool("eraser");
  const mouse = { pointerType: "mouse", pressure: 0.5, pointerId: 1 };
  send(env, "pointerdown", 110, 20, mouse);
  send(env, "pointerup", 110, 20, { ...mouse, pressure: 0 });
  const expected = [
    { points: [{ x: 10, y: 20, w: 3 }, { x: 94.5, y: 20, w: 3 }] },
    { points: [{ x: 125.5, y: 20, w: 3 }, { x: 210, y: 20, w: 3 }] },
  ];
  assert.deepEqual(env.notebook.getStrokes(), expected);
  assert.equal(env.changes.length, 1);
  const redrawn = env.context.segments.slice(segmentsBefore).slice(-2);
  assert.deepEqual(redrawn.map((s) => [s.x1, s.y1, s.x2, s.y2, s.width]), [
    [10, 20, 94.5, 20, 3],
    [125.5, 20, 210, 20, 3],
  ]);
  assert.ok(redrawn.every((s) => 94.5 >= s.x2 || s.x1 >= 125.5));
  assert.equal(env.context.fillRects.length, 0);
  const url = env.notebook.toImage();
  assert.equal(typeof url, "string");
  const exportSegments = env.doc.created.at(-1).context.segments;
  assert.ok(exportSegments.every((s) => 94.5 >= s.x2 || s.x1 >= 125.5));
  assert.equal(env.notebook.undo(), true);
  assert.deepEqual(env.notebook.getStrokes(), original);
  assert.equal(env.notebook.redo(), true);
  assert.deepEqual(env.notebook.getStrokes(), expected);
});

test("ластики идут по траектории между редкими событиями, а не только по точкам событий", () => {
  const longStroke = [{ points: [{ x: 10, y: 20, w: 3 }, { x: 210, y: 20, w: 3 }] }];
  const mouse = { pointerType: "mouse", pressure: 0.5, pointerId: 1 };

  // Одно редкое движение сверху вниз через середину: событий на штрихе нет.
  const crossing = makeEnv();
  crossing.notebook.setStrokes(longStroke);
  crossing.notebook.setTool("eraser");
  send(crossing, "pointerdown", 110, -10, mouse);
  send(crossing, "pointermove", 110, 50, mouse);
  send(crossing, "pointerup", 110, 50, { ...mouse, pressure: 0 });
  assert.deepEqual(crossing.notebook.getStrokes(), [
    { points: [{ x: 10, y: 20, w: 3 }, { x: 94.5, y: 20, w: 3 }] },
    { points: [{ x: 125.5, y: 20, w: 3 }, { x: 210, y: 20, w: 3 }] },
  ]);

  // Быстрый взмах вдоль штриха от одного редкого события к другому.
  const along = makeEnv();
  along.notebook.setStrokes(longStroke);
  along.notebook.setTool("eraser");
  send(along, "pointerdown", 0, 20, mouse);
  send(along, "pointermove", 220, 20, mouse);
  send(along, "pointerup", 220, 20, { ...mouse, pressure: 0 });
  assert.deepEqual(along.notebook.getStrokes(), []);
  assert.equal(along.changes.length, 1);
  assert.equal(along.notebook.undo(), true);
  assert.deepEqual(along.notebook.getStrokes(), longStroke);

  // Коалесцированные промежуточные точки тоже складываются в траекторию.
  const coalesced = makeEnv();
  coalesced.notebook.setStrokes(longStroke);
  coalesced.notebook.setTool("eraser");
  const penLike = { pointerType: "mouse", pressure: 0.5, pointerId: 1 };
  send(coalesced, "pointerdown", 110, 0, penLike);
  const left = coalesced.canvas.rect.left;
  const top = coalesced.canvas.rect.top;
  send(coalesced, "pointermove", 110, 40, {
    ...penLike,
    getCoalescedEvents: () => [10, 20, 30].map((y) => ({ ...penLike, clientX: left + 110, clientY: top + y })),
  });
  send(coalesced, "pointerup", 110, 30, { ...penLike, pressure: 0 });
  assert.equal(coalesced.notebook.getStrokes().length, 2);
  assert.deepEqual(coalesced.notebook.getStrokes()[0].points.map((p) => p.x), [10, 94.5]);
  assert.deepEqual(coalesced.notebook.getStrokes()[1].points.map((p) => p.x), [125.5, 210]);

  // Ластик штрихов тем же редким движением через середину удаляет штрих целиком.
  const whole = makeEnv();
  whole.notebook.setStrokes([
    ...longStroke,
    { points: [{ x: 10, y: 80, w: 3 }, { x: 210, y: 80, w: 3 }] },
  ]);
  whole.notebook.setTool("strokeEraser");
  send(whole, "pointerdown", 110, -20, mouse);
  send(whole, "pointermove", 110, 60, mouse);
  send(whole, "pointerup", 110, 60, { ...mouse, pressure: 0 });
  assert.deepEqual(whole.notebook.getStrokes().map((s) => s.points[0].y), [80]);
  assert.equal(whole.notebook.undo(), true);
  assert.equal(whole.notebook.getStrokes().length, 2);
});

test("частичный ластик у конца отрезка и на точке-штрихе не оставляет висящих концов", () => {
  const env = makeEnv();
  env.notebook.setStrokes([
    { points: [{ x: 10, y: 20, w: 3 }, { x: 210, y: 20, w: 3 }] },
    { points: [{ x: 100, y: 100, w: 4 }] },
    { points: [{ x: 200, y: 100, w: 4 }] },
  ]);
  env.notebook.setTool("eraser");
  const mouse = { pointerType: "mouse", pressure: 0.5, pointerId: 1 };
  send(env, "pointerdown", 10, 20, mouse);
  send(env, "pointerup", 10, 20, { ...mouse, pressure: 0 });
  assert.equal(env.notebook.getStrokes().length, 3);
  assert.deepEqual(env.notebook.getStrokes()[0].points, [
    { x: 25.5, y: 20, w: 3 },
    { x: 210, y: 20, w: 3 },
  ]);
  send(env, "pointerdown", 100, 100, mouse);
  send(env, "pointerup", 100, 100, { ...mouse, pressure: 0 });
  assert.deepEqual(env.notebook.getStrokes().map((s) => s.points[0].x), [25.5, 200]);
  assert.equal(env.changes.length, 2);
  assert.equal(env.notebook.undo(), true);
  assert.equal(env.notebook.getStrokes().length, 3);
});

test("ширина ластика — общий диаметр: тот же размер режет частично и удаляет штрих целиком", () => {
  const env = makeEnv();
  assert.equal(env.notebook.getEraserWidth(), 28);
  env.notebook.setStrokes([
    { points: [{ x: 10, y: 20, w: 3 }, { x: 210, y: 20, w: 3 }] },
    { points: [{ x: 10, y: 60, w: 3 }, { x: 210, y: 60, w: 3 }] },
  ]);
  env.notebook.setEraserWidth(10);
  assert.equal(env.notebook.getEraserWidth(), 10);
  const mouse = { pointerType: "mouse", pressure: 0.5, pointerId: 1 };
  env.notebook.setTool("strokeEraser");
  send(env, "pointerdown", 110, 26, mouse);
  send(env, "pointerup", 110, 26, { ...mouse, pressure: 0 });
  assert.deepEqual(env.notebook.getStrokes().map((s) => s.points[0].y), [60]);
  assert.equal(env.notebook.undo(), true);
  assert.equal(env.notebook.getStrokes().length, 2);
  assert.equal(env.notebook.redo(), true);
  assert.equal(env.notebook.getStrokes().length, 1);
  env.notebook.setTool("eraser");
  send(env, "pointerdown", 110, 60, mouse);
  send(env, "pointerup", 110, 60, { ...mouse, pressure: 0 });
  assert.deepEqual(env.notebook.getStrokes(), [
    { points: [{ x: 10, y: 60, w: 3 }, { x: 103.5, y: 60, w: 3 }] },
    { points: [{ x: 116.5, y: 60, w: 3 }, { x: 210, y: 60, w: 3 }] },
  ]);
});

test("отмена частичного ластика (cancelStroke, pointercancel, смена инструмента) восстанавливает штрихи", () => {
  const env = makeEnv();
  const original = [
    { points: [{ x: 10, y: 20, w: 3 }, { x: 210, y: 20, w: 3 }] },
    { points: [{ x: 10, y: 60, w: 3 }, { x: 210, y: 60, w: 3 }] },
  ];
  env.notebook.setStrokes(original);
  env.notebook.setTool("eraser");
  const mouse = { pointerType: "mouse", pressure: 0.5, pointerId: 1 };
  const startCut = () => {
    send(env, "pointerdown", 110, 20, mouse);
    send(env, "pointermove", 120, 20, mouse);
    assert.equal(env.notebook.getStrokes().length, 3);
  };
  startCut();
  env.notebook.cancelStroke();
  assert.deepEqual(env.notebook.getStrokes(), original);
  assert.equal(env.changes.length, 0);
  assert.equal(env.notebook.undo(), false);
  startCut();
  send(env, "pointercancel", 120, 20, mouse);
  assert.deepEqual(env.notebook.getStrokes(), original);
  assert.equal(env.changes.length, 0);
  startCut();
  env.notebook.setTool("pen");
  assert.deepEqual(env.notebook.getStrokes(), original);
  send(env, "pointermove", 150, 20, mouse);
  send(env, "pointerup", 150, 20, { ...mouse, pressure: 0 });
  assert.deepEqual(env.notebook.getStrokes(), original);
  assert.equal(env.changes.length, 0);
  drawStroke(env, [[10, 100], [60, 100]], { pointerType: "pen", pressure: 0.5, pointerId: 3 });
  assert.equal(env.notebook.getStrokes().length, 3);
  assert.equal(env.changes.length, 1);
});

test("отмена ластика штрихов восстанавливает временно удалённое без истории", () => {
  const env = makeEnv();
  const original = [
    { points: [{ x: 10, y: 10, w: 3 }, { x: 60, y: 10, w: 3 }] },
    { points: [{ x: 10, y: 40, w: 3 }, { x: 60, y: 40, w: 3 }] },
  ];
  env.notebook.setStrokes(original);
  env.notebook.setTool("strokeEraser");
  const mouse = { pointerType: "mouse", pressure: 0.5, pointerId: 1 };
  send(env, "pointerdown", 35, 10, mouse);
  assert.equal(env.notebook.getStrokes().length, 1);
  env.notebook.cancelStroke();
  assert.deepEqual(env.notebook.getStrokes(), original);
  send(env, "pointerdown", 35, 10, mouse);
  send(env, "pointercancel", 35, 10, mouse);
  assert.deepEqual(env.notebook.getStrokes(), original);
  assert.equal(env.changes.length, 0);
  assert.equal(env.notebook.undo(), false);
});

test("перо прерывает активный касательный ластик и отбрасывает его изменения", () => {
  const env = makeEnv();
  const original = [{ points: [{ x: 10, y: 20, w: 3 }, { x: 60, y: 20, w: 3 }] }];
  env.notebook.setStrokes(original);
  env.notebook.setTool("eraser");
  const touch = { pointerType: "touch", pressure: 0.5, pointerId: 1 };
  const pen = { pointerType: "pen", pressure: 0.5, pointerId: 2 };
  send(env, "pointerdown", 35, 20, touch);
  assert.equal(env.notebook.getStrokes().length, 2);
  send(env, "pointerdown", 100, 100, pen);
  assert.deepEqual(env.notebook.getStrokes(), original);
  send(env, "pointermove", 150, 100, pen);
  send(env, "pointermove", 40, 20, touch);
  send(env, "pointerup", 40, 20, { ...touch, pressure: 0 });
  send(env, "pointerup", 150, 100, { ...pen, pressure: 0 });
  // Перо при выбранном ластике само продолжило ластик в пустой точке:
  // касательный разрез отменён (оригинал цел), новой правки пока нет.
  assert.deepEqual(env.notebook.getStrokes(), original);
  assert.equal(env.changes.length, 0);
  env.notebook.setTool("pen");
  drawStroke(env, [[100, 100], [150, 100]], pen);
  assert.equal(env.notebook.getStrokes().length, 2);
  assert.deepEqual(env.notebook.getStrokes()[1].points.map((p) => [p.x, p.y]), [[100, 100], [150, 100]]);
  assert.equal(env.changes.length, 1);
});

test("ширина пера независима от нажима и ластика, старые ширины не пересчитываются", () => {
  const env = makeEnv();
  assert.equal(env.notebook.getPenWidth(), 3);
  assert.equal(env.notebook.getEraserWidth(), 28);
  env.notebook.setStrokes([
    { points: [{ x: 5, y: 6, w: 5 }, { x: 50, y: 6, w: 5 }] },
  ]);
  env.notebook.setPenWidth(8);
  assert.equal(env.notebook.getPenWidth(), 8);
  assert.equal(env.notebook.getEraserWidth(), 28);
  assert.deepEqual(widths(env.notebook.getStrokes()[0]), [5, 5]);
  drawStroke(env, [[10, 20], [60, 20]], { pointerType: "mouse", pressure: 0.9, pointerId: 1 });
  assert.deepEqual(widths(env.notebook.getStrokes()[1]), [8, 8]);
  drawStroke(env, [[10, 40], [60, 40]], { pointerType: "touch", pressure: 0.9, pointerId: 2 });
  assert.deepEqual(widths(env.notebook.getStrokes()[2]), [8, 8]);
  drawStroke(env, [[10, 60], [60, 60]], { pointerType: "pen", pressure: 0, pointerId: 3 });
  assert.deepEqual(widths(env.notebook.getStrokes()[3]), [8, 8]);
  // Настоящий нажим по-прежнему идёт по старой кривой 1..7, а не по настройке 8.
  drawStroke(env, [[10, 80], [60, 80]], { pointerType: "pen", pressure: 0.5, pointerId: 3 });
  assert.deepEqual(widths(env.notebook.getStrokes()[4]), [4, 4]);
  drawStroke(env, [[10, 100], [60, 100]], { pointerType: "pen", pressure: 0.9, pointerId: 3 });
  assert.deepEqual(widths(env.notebook.getStrokes()[5]), [6.4, 6.4]);
  env.notebook.setPenWidth(0);
  assert.equal(env.notebook.getPenWidth(), 1);
  drawStroke(env, [[10, 120], [60, 120]], { pointerType: "mouse", pressure: 0.5, pointerId: 1 });
  assert.equal(widths(env.notebook.getStrokes()[6])[0], 1);
  env.notebook.setPenWidth(100);
  assert.equal(env.notebook.getPenWidth(), 16);
  env.notebook.setPenWidth("junk");
  assert.equal(env.notebook.getPenWidth(), 16);
  env.notebook.setEraserWidth(1);
  assert.equal(env.notebook.getEraserWidth(), 2);
  env.notebook.setEraserWidth(1000);
  assert.equal(env.notebook.getEraserWidth(), 80);
  env.notebook.setEraserWidth(undefined);
  assert.equal(env.notebook.getEraserWidth(), 80);
  assert.equal(env.notebook.getPenWidth(), 16);
  const loaded = makeEnv();
  loaded.notebook.setPenWidth(12);
  loaded.notebook.setStrokes([{ points: [{ x: 1, y: 2 }, { x: 9, y: 2 }] }]);
  assert.deepEqual(widths(loaded.notebook.getStrokes()[0]), [PEN_DEFAULT_WIDTH, PEN_DEFAULT_WIDTH]);
});

test("фон contain: координаты в пикселях картинки стабильны при resize, перо вне картинки не рисует", () => {
  const env = makeEnv();
  const img = { width: 800, height: 400 };
  env.notebook.setBackground(img);
  // Вьюпорт 400x300, картинка 800x400: contain scale 0.5, поля по вертикали 50.
  const drawn = env.context.imagesDrawn.at(-1);
  assert.equal(drawn.image, img);
  assert.deepEqual([drawn.x, drawn.y, drawn.width, drawn.height], [0, 50, 400, 200]);
  const pen = { pointerType: "pen", pressure: 0.5, pointerId: 7 };
  drawStroke(env, [[200, 150], [400, 250]], pen);
  assert.deepEqual(env.notebook.getStrokes(), [
    { points: [{ x: 400, y: 200, w: 4 }, { x: 800, y: 400, w: 4 }] },
  ]);
  // Полоса над картинкой: старт запрещён, движение туда пропускается.
  drawStroke(env, [[200, 25], [300, 25]], pen);
  assert.equal(env.notebook.getStrokes().length, 1);
  drawStroke(env, [[200, 150], [200, 20], [300, 150]], pen);
  assert.deepEqual(env.notebook.getStrokes()[1].points, [
    { x: 400, y: 200, w: 4 },
    { x: 600, y: 200, w: 4 },
  ]);
  const saved = env.notebook.getStrokes();
  // Resize/fullscreen туда-обратно: картинка вписывается заново, штрихи те же.
  env.canvas.rect = { left: 0, top: 0, width: 800, height: 600 };
  env.canvas.clientWidth = 800;
  env.canvas.clientHeight = 600;
  env.notebook.refresh();
  assert.deepEqual(env.notebook.getStrokes(), saved);
  const drawnBig = env.context.imagesDrawn.at(-1);
  assert.deepEqual([drawnBig.x, drawnBig.y, drawnBig.width, drawnBig.height], [0, 100, 800, 400]);
  env.canvas.rect = { left: 100, top: 50, width: 400, height: 300 };
  env.canvas.clientWidth = 400;
  env.canvas.clientHeight = 300;
  env.notebook.refresh();
  assert.deepEqual(env.notebook.getStrokes(), saved);
  // Снятие фона: штрихи остаются теми же числами, картинка больше не рисуется.
  const drawnCount = env.context.imagesDrawn.length;
  env.notebook.setBackground(null);
  assert.equal(env.context.imagesDrawn.length, drawnCount);
  assert.deepEqual(env.notebook.getStrokes(), saved);
});

test("zoom 1..5: лист растёт, координаты штрихов те же, Рука прокручивает увеличенный лист", () => {
  const env = makeEnv({ scrollLeft: 0, scrollTop: 0 });
  assert.equal(env.notebook.getZoom(), 1);
  assert.equal(env.notebook.setZoom(2), 2);
  assert.equal(env.notebook.getZoom(), 2);
  assert.equal(env.canvas.style.width, "800px");
  assert.equal(env.canvas.style.height, "600px");
  assert.equal(env.canvas.width, 800);
  drawStroke(env, [[50, 50], [150, 50]], { pointerType: "mouse", pressure: 0.5, pointerId: 1 });
  assert.deepEqual(env.notebook.getStrokes()[0].points.map((p) => [p.x, p.y]), [[50, 50], [150, 50]]);
  assert.equal(env.notebook.setZoom(0.5), 1);
  assert.equal(env.canvas.style.width, undefined);
  assert.equal(env.notebook.setZoom(99), 5);
  assert.equal(env.canvas.width, 2000);
  assert.equal(env.notebook.setZoom("junk"), 5);
  assert.equal(env.notebook.setZoom(2), 2);
  env.scrollArea.scrollWidth = 800;
  env.scrollArea.scrollHeight = 600;
  env.notebook.setTool("hand");
  const mouse = { pointerType: "mouse", pressure: 0.5, pointerId: 1 };
  send(env, "pointerdown", 350, 250, mouse);
  send(env, "pointermove", 50, 50, mouse);
  send(env, "pointerup", 50, 50, { ...mouse, pressure: 0 });
  assert.ok(env.scrollArea.scrollLeft > 0);
  assert.ok(env.scrollArea.scrollTop > 0);
  assert.deepEqual(env.notebook.getStrokes()[0].points.map((p) => [p.x, p.y]), [[50, 50], [150, 50]]);
});

test("пинч двумя пальцами масштабирует и отменяет начатый палец-штрих", () => {
  const env = makeEnv();
  const touch1 = { pointerType: "touch", pressure: 0.5, pointerId: 1 };
  const touch2 = { pointerType: "touch", pressure: 0.5, pointerId: 2, isPrimary: false };
  send(env, "pointerdown", 100, 100, touch1);
  send(env, "pointerdown", 200, 100, touch2);
  assert.equal(env.notebook.getZoom(), 1);
  send(env, "pointermove", 300, 100, touch2);
  assert.equal(env.notebook.getZoom(), 2);
  send(env, "pointermove", 50, 100, touch1);
  assert.equal(env.notebook.getZoom(), 2.5);
  send(env, "pointerup", 300, 100, touch2);
  send(env, "pointerup", 50, 100, touch1);
  assert.deepEqual(env.notebook.getStrokes(), []);
  assert.equal(env.changes.length, 0);
  drawStroke(env, [[10, 10], [60, 10]], touch1);
  assert.deepEqual(env.notebook.getStrokes()[0].points.map((p) => [p.x, p.y]), [[10, 10], [60, 10]]);
  assert.equal(env.changes.length, 1);
});

test("цвет: пишется в штрих, старые штрихи совместимы, фрагменты ластика и нажим с шириной", () => {
  const env = makeEnv();
  env.notebook.setStrokes([
    { points: [{ x: 10, y: 10, w: 3 }, { x: 60, y: 10, w: 3 }] },
    { points: [{ x: 10, y: 40, w: 3 }, { x: 60, y: 40, w: 3 }], color: "#00ff00" },
  ]);
  assert.deepEqual(env.notebook.getStrokes(), [
    { points: [{ x: 10, y: 10, w: 3 }, { x: 60, y: 10, w: 3 }] },
    { points: [{ x: 10, y: 40, w: 3 }, { x: 60, y: 40, w: 3 }], color: "#00ff00" },
  ]);
  assert.deepEqual(env.context.segments.slice(-2).map((s) => s.style), ["#1f242b", "#00ff00"]);
  assert.equal(env.notebook.setColor("#ff0000"), "#ff0000");
  assert.equal(env.notebook.getColor(), "#ff0000");
  drawStroke(env, [[10, 80], [60, 80]], { pointerType: "mouse", pressure: 0.5, pointerId: 1 });
  assert.deepEqual(env.notebook.getStrokes()[2], {
    points: [{ x: 10, y: 80, w: 3 }, { x: 60, y: 80, w: 3 }],
    color: "#ff0000",
  });
  assert.equal(env.notebook.setColor("red"), "#ff0000");
  assert.equal(env.notebook.setColor("#12345"), "#ff0000");
  env.notebook.setColor("#1f242b");
  drawStroke(env, [[10, 100], [60, 100]], { pointerType: "mouse", pressure: 0.5, pointerId: 1 });
  assert.deepEqual(env.notebook.getStrokes()[3], {
    points: [{ x: 10, y: 100, w: 3 }, { x: 60, y: 100, w: 3 }],
  });
  // Регулировка ширины не ломает нажимную кривую S Pen.
  env.notebook.setPenWidth(8);
  env.notebook.setColor("#0000ff");
  drawStroke(env, [[10, 120], [60, 120]], { pointerType: "pen", pressure: 0.5, pointerId: 3 });
  assert.deepEqual(widths(env.notebook.getStrokes()[4]), [4, 4]);
  assert.equal(env.notebook.getStrokes()[4].color, "#0000ff");
  // Частичный ластик наследуют оба фрагмента красного штриха.
  env.notebook.setTool("eraser");
  const mouse = { pointerType: "mouse", pressure: 0.5, pointerId: 1 };
  send(env, "pointerdown", 35, 80, mouse);
  send(env, "pointerup", 35, 80, { ...mouse, pressure: 0 });
  const redFragments = env.notebook.getStrokes().filter((s) => s.points[0].y === 80);
  assert.deepEqual(redFragments, [
    { points: [{ x: 10, y: 80, w: 3 }, { x: 19.5, y: 80, w: 3 }], color: "#ff0000" },
    { points: [{ x: 50.5, y: 80, w: 3 }, { x: 60, y: 80, w: 3 }], color: "#ff0000" },
  ]);
  assert.equal(env.notebook.undo(), true);
  assert.equal(env.notebook.getStrokes().filter((s) => s.points[0].y === 80).length, 1);
});

test("экспорт с фоном: полный кадр всегда с оригиналом и пометками, чистый лист — null", () => {
  const env = makeEnv();
  assert.equal(env.notebook.toImage(), null);
  const img = { naturalWidth: 800, naturalHeight: 400 };
  env.notebook.setBackground(img);
  assert.equal(env.notebook.toImage(), null);
  assert.equal(env.notebook.toImageForStrokes([]), null);
  const inactive = env.notebook.toImageForStrokes([{ points: [{ x: 0, y: 0, w: 3 }, { x: 800, y: 400, w: 3 }] }]);
  assert.ok(inactive.endsWith("FAKE-1600x800"));
  const inactiveCanvas = env.doc.created.at(-1);
  assert.deepEqual(inactiveCanvas.context.imagesDrawn.map((d) => [d.x, d.y, d.width, d.height]), [[0, 0, 1600, 800]]);
  assert.deepEqual(inactiveCanvas.context.segments.map((s) => [s.x1, s.y1, s.x2, s.y2]), [[0, 0, 800, 400]]);
  assert.deepEqual(env.notebook.getStrokes(), []);
  env.notebook.setShowOriginal(false);
  assert.equal(env.notebook.getShowOriginal(), false);
  const drawnCount = env.context.imagesDrawn.length;
  drawStroke(env, [[200, 150], [400, 250]], { pointerType: "pen", pressure: 0.5, pointerId: 7 });
  assert.equal(env.context.imagesDrawn.length, drawnCount);
  const url = env.notebook.toImage({ maxSide: 200 });
  assert.ok(url.endsWith("FAKE-200x100"));
  const exportCanvas = env.doc.created.at(-1);
  assert.deepEqual(exportCanvas.context.imagesDrawn.map((d) => [d.x, d.y, d.width, d.height]), [[0, 0, 200, 100]]);
  assert.deepEqual(exportCanvas.context.segments.map((s) => [s.x1, s.y1, s.x2, s.y2]), [[400, 200, 800, 400]]);
  env.notebook.setShowOriginal(true);
  assert.ok(env.context.imagesDrawn.length > drawnCount);
  // Фон только для этого экспорта: активный фон холста не меняется.
  const overrideImg = { width: 100, height: 50 };
  const overrideUrl = env.notebook.toImageForStrokes(
    [{ points: [{ x: 0, y: 0, w: 3 }, { x: 100, y: 50, w: 3 }] }],
    { maxSide: 100, background: overrideImg },
  );
  assert.ok(overrideUrl.endsWith("FAKE-100x50"));
  assert.equal(env.doc.created.at(-1).context.imagesDrawn.at(-1).image, overrideImg);
  env.notebook.refresh();
  assert.equal(env.context.imagesDrawn.at(-1).image, img);
  env.notebook.setBackground(null);
  assert.ok(env.notebook.toImage().endsWith("FAKE-864x464"));
});

test("фон при первом открытии и повторной установке того же источника: drawImage до штрихов", () => {
  const env = makeEnv();
  const img = { width: 800, height: 400 };

  // Первое открытие: фон рисуется сразу, штрихов ещё нет.
  env.notebook.setBackground(img);
  assert.deepEqual(env.notebook.getStrokes(), []);
  assert.equal(env.context.imagesDrawn.at(-1).image, img);

  // Повторная установка того же источника (переоткрытие): холст перерисовывается,
  // а не молчит до первого штриха.
  const drawnCount = env.context.imagesDrawn.length;
  env.notebook.setBackground(img);
  assert.ok(env.context.imagesDrawn.length > drawnCount, "same-source setBackground redraws the background");
  assert.equal(env.context.imagesDrawn.at(-1).image, img);
  assert.deepEqual(env.notebook.getStrokes(), []);

  // Последовательность панели при переоткрытии после скрытого показа:
  // setBackground(тот же) + setShowOriginal(true) снова дают drawImage.
  env.notebook.setShowOriginal(false);
  const hiddenCount = env.context.imagesDrawn.length;
  env.notebook.setBackground(img);
  assert.equal(env.context.imagesDrawn.length, hiddenCount, "hidden original stays hidden until shown again");
  env.notebook.setShowOriginal(true);
  assert.ok(env.context.imagesDrawn.length > hiddenCount);
  assert.equal(env.context.imagesDrawn.at(-1).image, img);
});

test("backgroundPending: перо и ластик ждут фон, Рука работает, setBackground снимает блок", () => {
  const env = makeEnv();
  const img = { width: 800, height: 400 };
  const pen = { pointerType: "pen", pressure: 0.5, pointerId: 7 };

  // Декод ещё не приземлился: штрих до фона не начинается.
  assert.equal(env.notebook.setBackgroundPending(true), true);
  assert.equal(env.notebook.getBackgroundPending(), true);
  drawStroke(env, [[200, 150], [400, 250]], pen);
  assert.deepEqual(env.notebook.getStrokes(), []);

  // Ластик тоже ждёт, а Рука по-прежнему прокручивает.
  env.notebook.setTool("eraser");
  drawStroke(env, [[200, 150], [400, 250]], pen);
  assert.deepEqual(env.notebook.getStrokes(), []);
  env.notebook.setTool("hand");
  drawStroke(env, [[200, 150], [100, 150]], pen);
  assert.deepEqual(env.notebook.getStrokes(), []);

  // Фон прибыл: блок снят самим setBackground, координаты — пиксели картинки.
  env.notebook.setTool("pen");
  env.notebook.setBackground(img);
  assert.equal(env.notebook.getBackgroundPending(), false);
  assert.equal(env.context.imagesDrawn.at(-1).image, img);
  drawStroke(env, [[200, 150], [400, 250]], pen);
  assert.deepEqual(env.notebook.getStrokes(), [
    { points: [{ x: 400, y: 200, w: 4 }, { x: 800, y: 400, w: 4 }] },
  ]);
});

test("экспорт неактивного листа не разрушает активные штрихи, undo и текущий жест", () => {
  const env = makeEnv();
  drawStroke(env, [[10, 10], [60, 10]], { pointerType: "mouse", pressure: 0.5, pointerId: 1 });
  const active1 = env.notebook.getStrokes();
  const other = [{ points: [{ x: 0, y: 0, w: 3 }, { x: 100, y: 50, w: 3 }] }];
  const url = env.notebook.toImageForStrokes(other, { maxSide: 1000 });
  assert.ok(url.endsWith("FAKE-264x164"));
  assert.deepEqual(env.notebook.getStrokes(), active1);
  assert.equal(env.changes.length, 1);
  assert.equal(env.notebook.undo(), true);
  assert.deepEqual(env.notebook.getStrokes(), []);
  assert.equal(env.notebook.redo(), true);
  assert.deepEqual(env.notebook.getStrokes(), active1);
  const mouse = { pointerType: "mouse", pressure: 0.5, pointerId: 1 };
  send(env, "pointerdown", 10, 50, mouse);
  assert.equal(typeof env.notebook.toImageForStrokes(other), "string");
  send(env, "pointermove", 60, 50, mouse);
  send(env, "pointerup", 60, 50, { ...mouse, pressure: 0 });
  assert.equal(env.notebook.getStrokes().length, 2);
  assert.deepEqual(env.notebook.getStrokes()[1].points.map((p) => [p.x, p.y]), [[10, 50], [60, 50]]);
  assert.equal(env.notebook.undo(), true);
  assert.deepEqual(env.notebook.getStrokes(), active1);
});

test("ластики действуют на штрихи в координатах картинки, координаты от zoom на фоне не зависят", () => {
  const env = makeEnv();
  env.notebook.setBackground({ width: 800, height: 400 });
  const original = [{ points: [{ x: 100, y: 100, w: 3 }, { x: 700, y: 100, w: 3 }] }];
  env.notebook.setStrokes(original);
  const mouse = { pointerType: "mouse", pressure: 0.5, pointerId: 1 };
  env.notebook.setTool("eraser");
  send(env, "pointerdown", 200, 100, mouse);
  send(env, "pointerup", 200, 100, { ...mouse, pressure: 0 });
  assert.deepEqual(env.notebook.getStrokes(), [
    { points: [{ x: 100, y: 100, w: 3 }, { x: 384.5, y: 100, w: 3 }] },
    { points: [{ x: 415.5, y: 100, w: 3 }, { x: 700, y: 100, w: 3 }] },
  ]);
  assert.equal(env.notebook.undo(), true);
  assert.deepEqual(env.notebook.getStrokes(), original);
  env.notebook.setTool("strokeEraser");
  send(env, "pointerdown", 200, 100, mouse);
  send(env, "pointerup", 200, 100, { ...mouse, pressure: 0 });
  assert.deepEqual(env.notebook.getStrokes(), []);
  assert.equal(env.notebook.undo(), true);
  assert.deepEqual(env.notebook.getStrokes(), original);

  const zoomed = makeEnv();
  zoomed.notebook.setBackground({ width: 800, height: 400 });
  zoomed.notebook.setZoom(2);
  drawStroke(zoomed, [[100, 100], [200, 150]], { pointerType: "pen", pressure: 0.5, pointerId: 7 });
  assert.deepEqual(zoomed.notebook.getStrokes()[0].points.map((p) => [p.x, p.y]), [[200, 100], [400, 200]]);
});

test("refresh при ресайзе меняет backing store, но не координаты штрихов", () => {
  const env = makeEnv({ dpr: 2 });
  assert.equal(env.canvas.width, 800);
  assert.equal(env.canvas.height, 600);
  assert.deepEqual(env.context.transforms.at(-1), [2, 0, 0, 2, 0, 0]);
  drawStroke(env, [[10, 10], [60, 10]], { pointerType: "pen", pressure: 0.5, pointerId: 1 });
  const before = env.context.segments.length;
  env.canvas.rect.width = 200;
  env.canvas.rect.height = 150;
  env.canvas.clientWidth = 200;
  env.canvas.clientHeight = 150;
  env.notebook.refresh();
  assert.equal(env.canvas.width, 400);
  assert.equal(env.canvas.height, 300);
  assert.deepEqual(env.notebook.getStrokes()[0].points.map((point) => [point.x, point.y]), [[10, 10], [60, 10]]);
  const redrawn = env.context.segments.slice(before);
  assert.ok(redrawn.length > 0);
  assert.equal(redrawn[0].x1, 10);
  assert.equal(redrawn[0].x2, 60);
});

test("ResizeObserver и resize окна вызывают refresh сами", () => {
  const env = makeEnv();
  assert.equal(env.canvas.width, 400);
  assert.ok(env.view.observers[0].targets.includes(env.canvas));
  assert.ok(env.view.observers[0].targets.includes(env.scrollArea));
  env.canvas.rect.width = 500;
  env.canvas.rect.height = 400;
  env.canvas.clientWidth = 500;
  env.canvas.clientHeight = 400;
  env.view.observers[0].trigger();
  assert.equal(env.canvas.width, 500);
  assert.equal(env.canvas.height, 400);
  env.canvas.rect.width = 300;
  env.canvas.rect.height = 200;
  env.canvas.clientWidth = 300;
  env.canvas.clientHeight = 200;
  env.view.fire("resize");
  assert.equal(env.canvas.width, 300);
  assert.equal(env.canvas.height, 200);
});

test("выход из полноэкранного холста в обычный: крайние штрихи достижимы Рукой по обеим осям", () => {
  const env = makeEnv({ width: 400, height: 300, scrollLeft: 0, scrollTop: 0 });
  // Полноэкранный холст: большой rect и штрих у правого/нижнего края.
  env.canvas.rect = { left: 0, top: 0, width: 1000, height: 700 };
  env.canvas.clientWidth = 1000;
  env.canvas.clientHeight = 700;
  env.notebook.refresh();
  drawStroke(env, [[900, 600], [980, 650]], { pointerType: "pen", pressure: 0.5, pointerId: 1 });
  const saved = env.notebook.getStrokes();
  assert.equal(saved.length, 1);
  // Выход в обычный режим: панель зовёт refresh() с маленьким rect.
  env.canvas.rect = { left: 100, top: 50, width: 400, height: 300 };
  env.canvas.clientWidth = 400;
  env.canvas.clientHeight = 300;
  env.notebook.refresh();
  assert.deepEqual(env.notebook.getStrokes(), saved);
  // Лист растянут под границы с половиной ширины (w=4) и запасом 16 по обеим осям.
  assert.equal(env.canvas.style.width, "998px");
  assert.equal(env.canvas.style.height, "668px");
  assert.equal(env.canvas.width, 998);
  assert.equal(env.canvas.height, 668);
  // Браузер после inline-размера пересчитает rect и вызовет ResizeObserver:
  // повторные refresh не схлопывают лист обратно и размер не колеблется.
  env.canvas.rect.width = 998;
  env.canvas.rect.height = 668;
  env.canvas.clientWidth = 998;
  env.canvas.clientHeight = 668;
  env.scrollArea.scrollWidth = 998;
  env.scrollArea.scrollHeight = 668;
  env.view.observers[0].trigger();
  env.view.observers[0].trigger();
  assert.equal(env.canvas.width, 998);
  assert.equal(env.canvas.height, 668);
  assert.deepEqual(env.notebook.getStrokes(), saved);
  assert.equal(env.context.segments.at(-1).x2, 980);
  assert.equal(env.context.segments.at(-1).y2, 650);
  // Рука прокручивает лист в обе оси до самого края (браузер клампит scroll
  // в scrollWidth - clientWidth, поэтому проверяем достижимость после клампа).
  env.notebook.setTool("hand");
  const mouse = { pointerType: "mouse", pressure: 0.5, pointerId: 1 };
  send(env, "pointerdown", 350, 250, mouse);
  send(env, "pointermove", -300, -300, mouse);
  send(env, "pointerup", -300, -300, { ...mouse, pressure: 0 });
  assert.ok(env.scrollArea.scrollLeft > 0);
  assert.ok(env.scrollArea.scrollTop > 0);
  const maxLeft = env.scrollArea.scrollWidth - env.scrollArea.clientWidth;
  const maxTop = env.scrollArea.scrollHeight - env.scrollArea.clientHeight;
  const effectiveLeft = Math.min(env.scrollArea.scrollLeft, maxLeft);
  const effectiveTop = Math.min(env.scrollArea.scrollTop, maxTop);
  assert.ok(effectiveLeft + env.scrollArea.clientWidth >= 982);
  assert.ok(effectiveTop + env.scrollArea.clientHeight >= 652);
  assert.deepEqual(env.notebook.getStrokes(), saved);
});

test("загруженные дальние штрихи сразу растягивают лист, а пустой лист не стесняется", () => {
  const env = makeEnv({ scrollLeft: 0, scrollTop: 0 });
  env.notebook.refresh();
  assert.equal(env.canvas.style.width, undefined);
  assert.equal(env.canvas.style.height, undefined);
  assert.equal(env.canvas.width, 400);
  assert.equal(env.canvas.height, 300);
  env.notebook.setStrokes([{ points: [{ x: 900, y: 600, w: 4 }, { x: 980, y: 650, w: 4 }] }]);
  assert.equal(env.canvas.style.width, "998px");
  assert.equal(env.canvas.style.height, "668px");
  assert.equal(env.canvas.width, 998);
  assert.equal(env.canvas.height, 668);
  assert.deepEqual(env.notebook.getStrokes()[0].points.map((p) => [p.x, p.y, p.w]), [[900, 600, 4], [980, 650, 4]]);
  env.notebook.setStrokes([]);
  assert.equal(env.canvas.style.width, undefined);
  assert.equal(env.canvas.style.height, undefined);
  assert.equal(env.canvas.width, 400);
  assert.equal(env.canvas.height, 300);
});

test("backing store огромного холста ограничивается, масштаб отрисовки компенсирует", () => {
  const env = makeEnv({ width: 5000, height: 100 });
  assert.equal(env.canvas.width, 4096);
  assert.equal(env.canvas.height, 100);
  const scaleX = env.context.transforms.at(-1)[0];
  assert.ok(0.001 > Math.abs(scaleX - 4096 / 5000));
});

test("refresh после destroy ничего не меняет", () => {
  const env = makeEnv();
  env.notebook.destroy();
  env.canvas.rect.width = 900;
  env.canvas.clientWidth = 900;
  env.notebook.refresh();
  assert.equal(env.canvas.width, 400);
});
test("экспорт пустого блокнота возвращает null и даже не создаёт холст", () => {
  const env = makeEnv();
  assert.equal(env.notebook.toImage(), null);
  assert.equal(env.doc.created.length, 0);
});

test("экспорт по умолчанию: JPEG на белом, обрезка по штрихам, масштаб до двойного", () => {
  const env = makeEnv();
  env.notebook.setStrokes([
    { points: [{ x: 10, y: 10, w: 3 }, { x: 110, y: 60, w: 3 }] },
  ]);
  const url = env.notebook.toImage();
  assert.equal(url, "data:image/jpeg;base64,FAKE-264x164");
  const exportCanvas = env.doc.created.at(-1);
  assert.deepEqual(exportCanvas.dataUrlCalls, [
    { type: "image/jpeg", quality: 0.9, width: 264, height: 164 },
  ]);
  const exportContext = exportCanvas.context;
  assert.deepEqual(exportContext.fillRects[0], {
    x: 0, y: 0, width: 264, height: 164,
    fillStyle: "#ffffff", transform: [1, 0, 0, 1, 0, 0],
  });
  assert.deepEqual(exportContext.transforms.at(-1), [2, 0, 0, 2, 12, 12]);
  assert.equal(exportContext.segments[0].x1, 10);
  assert.equal(exportContext.segments[0].y2, 60);
  assert.equal(exportContext.segments[0].width, 3);
});

test("экспорт миниатюры: меньшая сторона не делает тонкую линию невидимой", () => {
  const env = makeEnv();
  env.notebook.setStrokes([
    { points: [{ x: 10, y: 10, w: 1 }, { x: 110, y: 60, w: 1 }] },
  ]);
  const url = env.notebook.toImage({ maxSide: 66 });
  assert.equal(url, "data:image/jpeg;base64,FAKE-66x41");
  const exportContext = env.doc.created.at(-1).context;
  assert.deepEqual(exportContext.transforms.at(-1), [0.5, 0, 0, 0.5, 3, 3]);
  // В пользовательских единицах ширина 2 при масштабе 0.5 даёт ровно 1 пиксель результата.
  assert.equal(exportContext.segments[0].width, 2);
  const numeric = env.notebook.toImage(66);
  assert.equal(numeric, url);
});
test("экспорт не длиннее 2048 даже при запросе больше и включает штрихи за пределами холста", () => {
  const env = makeEnv();
  env.notebook.setStrokes([
    { points: [{ x: 0, y: 0, w: 3 }, { x: 1000, y: 0, w: 3 }] },
  ]);
  const url = env.notebook.toImage({ maxSide: 10000 });
  assert.equal(url, "data:image/jpeg;base64,FAKE-2048x64");
  const exportCanvas = env.doc.created.at(-1);
  assert.equal(exportCanvas.width, 2048);
  assert.ok(2048 >= exportCanvas.height);
});

test("экспорт с негодным maxSide откатывается к обычному размеру", () => {
  const env = makeEnv();
  env.notebook.setStrokes([
    { points: [{ x: 10, y: 10, w: 3 }, { x: 110, y: 60, w: 3 }] },
  ]);
  const expected = env.notebook.toImage();
  assert.equal(env.notebook.toImage({ maxSide: 0 }), expected);
  assert.equal(env.notebook.toImage({ maxSide: -5 }), expected);
  assert.equal(env.notebook.toImage({ maxSide: "junk" }), expected);
});

test("экспорт во время рисования уже видит активный штрих, но ничего не фиксирует", () => {
  const env = makeEnv();
  const pen = { pointerType: "pen", pressure: 0.5, pointerId: 8 };
  send(env, "pointerdown", 10, 10, pen);
  send(env, "pointermove", 60, 10, pen);
  const url = env.notebook.toImage({ maxSide: 100 });
  assert.equal(typeof url, "string");
  assert.equal(env.notebook.getStrokes().length, 0);
  assert.equal(env.changes.length, 0);
  send(env, "pointerup", 60, 10, { ...pen, pressure: 0 });
  assert.equal(env.notebook.getStrokes().length, 1);
});

test("экспорт без документа возвращает null вместо исключения", () => {
  const env = makeEnv();
  env.notebook.setStrokes([
    { points: [{ x: 10, y: 10, w: 3 }, { x: 60, y: 10, w: 3 }] },
  ]);
  env.canvas.ownerDocument = null;
  assert.equal(env.notebook.toImage(), null);
});

test("контракт фабрики: без canvas бросает TypeError", () => {
  assert.throws(() => createInkNotebook(), TypeError);
  assert.throws(() => createInkNotebook({}), TypeError);
  assert.throws(() => createInkNotebook({ canvas: {} }), TypeError);
});
