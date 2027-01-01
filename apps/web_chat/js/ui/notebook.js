/**
 * Панель блокнота в композере: рукописные листы (ui/ink-notebook.js) рядом с
 * текстом, независимые миниатюры свёрнутых листов в штатной ленте вложений
 * композера и устойчивый черновик (lib/notebook-drafts.js) по владельцу и чату.
 *
 * Модель данных — список документов черновика:
 *   { id, strokes, source, includeOriginal }
 * `source` — dataURL картинки-основания (null у чистого листа),
 * `includeOriginal` — идти ли оригиналу парой к разметке при отправке
 * (по умолчанию явно выключено). Декодированная картинка живёт только в
 * памяти панели (кэш по id): в стор и в payload уходит dataURL, а
 * `sheetImages()` движка синхронна и не может декодировать сама.
 *
 * Отдельного обзора у панели нет: в покое редактор свёрнут, а листы и
 * размеченные картинки видны только миниатюрами в штатной ленте вложений
 * композера рядом с файлами (хук `traySheets()`; карандаш слева открывает
 * правку документа, крестик справа удаляет именно этот документ). Редактор
 * одного документа (инструменты, цвет, масштаб, глаз для оригинала, опция
 * «Вместе с оригиналом», Cancel и Done) открывается по «+ → Блокнот»
 * (всегда новый лист) и карандашом миниатюры. У документа с
 * картинкой-основанием оригинал виден в редакторе сразу при открытии,
 * до первого штриха; глаз лишь переключает его показ (экспорт не меняет). Done
 * сохраняет правку документа, сворачивает редактор и НЕ отправляет сообщение;
 * отправка одна — штатная кнопка композера.
 *
 * Связи с остальным приложением - только через композер и стор:
 * - листы уходят обычными image payload сообщения (хуки `attachNotebook` у
 *   композера), но композер не очищает текст/вложения/штрихи до принятия;
 * - принятие сообщает контроллер чата (`routed` нового хода или
 *   delivery+queue во время работы, точно по этому сообщению): тогда
 *   снимается ровно отправленное и только если с тех пор не изменилось -
 *   поздние правки текста, листов и вложений переживают отправку;
 * - отказ или неопределённый исход ничего не стирают: всё остаётся для
 *   повторной отправки;
 * - черновик (текст + документы; legacy-поле `strokes` — зеркало активного
 *   листа для старого формата) пишется в IndexedDB по scope = пользователь
 *   и contextId = чат; обычные вложения лотка после перезагрузки не
 *   обещаются и не восстанавливаются.
 *
 * Входы в редактор изображения:
 * - карандаш готовой картинки лотка (композер зовёт `editAttachment`);
 * - карандаш картинки в истории (событие document `grid:annotate-image`,
 *   detail.src — по нему создаётся НОВЫЙ документ, сообщение не трогается).
 * Внешний URL в payload не уходит никогда: картинку сначала декодируем и
 * превращаем в собственный dataURL (для внешних — через canvas, что без
 * CORS честно падает), ошибка загрузки ничего не создаёт и не теряет.
 *
 * Защита поздней загрузки: загрузка черновика привязана к поколению
 * контекста и счётчику правок. Ответ, пришедший после смены чата, смены
 * владельца или новых правок, выбрасывается, а не затирает экран.
 */

import { h, icon } from "../lib/dom.js";
import { createInkNotebook } from "./ink-notebook.js";
import { createNotebookDraftStore } from "../lib/notebook-drafts.js";
import { ICONS } from "./icons.js";

/** Клон штрихов/черновика: это чистый JSON (`{points:[{x,y,w}]}`). */
function clone(value) {
  return value == null ? value : JSON.parse(JSON.stringify(value));
}

/** Владелец черновиков: id пользователя. Без данных аккаунта scope = null:
 * стор работает только в RAM этого экземпляра (контракт notebook-drafts),
 * а не в общем «local», который на общем браузере делили бы чужие аккаунты. */
function scopeOf(user) {
  const id = user?.id;
  return id === null || id === undefined || id === "" ? null : String(id);
}

let docSeq = 0;

/** Устойчивый id документа листа: уникален в сессии, в сторе сохраняется. */
function nextDocId() {
  docSeq += 1;
  return `doc-${docSeq.toString(36)}-${Math.random().toString(36).slice(2, 8)}`;
}

/**
 * Нужен ли картинке CORS-режим `crossOrigin="anonymous"` при декодировании.
 * data:/blob: и same-origin источники (включая относительные авторизованные
 * `/api/workspace/files/…`, которые браузер грузит с куками как обычную
 * картинку) обходятся без него: CORS-режим на своём origin только мешает —
 * без заголовка Access-Control-Allow-Origin такой загрузки может отказать,
 * а canvas same-origin и без того чистый. Чужой origin получает `anonymous`:
 * без CORS тот честно не даст снять собственную dataURL-копию.
 */
export function imageCrossOriginFor(src, pageOrigin = globalThis.location?.origin) {
  if (typeof src !== "string" || !src) return "anonymous";
  if (/^(?:data|blob):/i.test(src)) return null;
  try {
    const url = new URL(src, pageOrigin || "http://localhost");
    if (url.protocol !== "http:" && url.protocol !== "https:") return null;
    if (!pageOrigin) {
      // Origin страницы неизвестен (не браузер): относительный адрес —
      // заведомо свой, абсолютный считаем чужим.
      const relative = !/^[a-z][a-z0-9+.-]*:/i.test(src) && !src.startsWith("//");
      return relative ? null : "anonymous";
    }
    return url.origin === pageOrigin ? null : "anonymous";
  } catch {
    return "anonymous";
  }
}

/**
 * Браузерная загрузка картинки: декодировать и вернуть собственную копию.
 * dataURL возвращается как есть (он уже внутри браузера), внешняя картинка
 * рисуется в canvas и снимается своим dataURL — чужой URL в стор и payload
 * не попадает, а без CORS canvas честно отказывает в toDataURL.
 */
async function defaultDecodeImage(src) {
  const image = new Image();
  const crossOrigin = imageCrossOriginFor(src);
  if (crossOrigin) image.crossOrigin = crossOrigin;
  await new Promise((resolve, reject) => {
    image.onload = resolve;
    image.onerror = () => reject(new Error("Image failed to load"));
    image.src = src;
  });
  if (!image.naturalWidth) throw new Error("Image has no size");
  if (typeof src === "string" && src.startsWith("data:")) return { image, dataUrl: src };
  const canvas = document.createElement("canvas");
  canvas.width = image.naturalWidth;
  canvas.height = image.naturalHeight;
  const context = canvas.getContext("2d");
  if (!context) throw new Error("Canvas is unavailable");
  context.drawImage(image, 0, 0);
  return { image, dataUrl: canvas.toDataURL("image/jpeg", 0.92) };
}

// Цвета пера панели: первый — штатный тёмный цвет движка (#1f242b в
// ink-notebook.js), остальные — ходовая редакционная палитра. Цвет —
// настройка панели, не документа: применяется ко всем новым штрихам.
const PEN_COLORS = [
  { hex: "#1f242b", label: "Default" },
  { hex: "#d92d20", label: "Red" },
  { hex: "#175cd3", label: "Blue" },
  { hex: "#067647", label: "Green" },
  { hex: "#dc6803", label: "Orange" },
];

export function createNotebookPanel({
  container,
  openButton = null,
  store,
  composer,
  createInk = createInkNotebook,
  createDraftStore = createNotebookDraftStore,
  decodeImage = defaultDecodeImage,
  debounceMs = 250,
}) {
  // -- DOM: редактор одного документа ----------------------------------------
  // Миниатюр в контейнере панели больше нет: в покое листы рендерит штатный
  // лоток композера (хук traySheets ниже), здесь живёт только редактор.

  const canvas = h("canvas.notebook__canvas", { "aria-label": "Notebook sheet" });
  const scrollArea = h("div.notebook__scroll", {}, canvas);

  // Кнопки инструментов; второй проход в setTool обновит aria-pressed.
  const toolButtons = new Map();
  const toolButton = (name, label, glyph) => {
    const button = h(
      "button.iconBtn.notebook__tool",
      { type: "button", title: label, "aria-label": label, "aria-pressed": "false", dataset: { tool: name } },
      icon(ICONS[glyph], { size: 18 }),
    );
    button.addEventListener("click", () => setTool(name));
    toolButtons.set(name, button);
    return button;
  };
  // Ползунок ширины активного инструмента: у пера и ластиков свои границы и
  // значения (см. widthConfig ниже), output показывает текущее число, а
  // aria-valuetext озвучивает его вместо процентов. Касание пальцем панель
  // больше не переключает: оно всегда включено в движке.
  const widthValue = h("output.notebook__widthValue", { "aria-hidden": "true" }, "3");
  const widthSlider = h(
    "input.notebook__width",
    { type: "range", min: "1", max: "16", step: "1", value: "3", "aria-label": "Pen width", "aria-valuetext": "3" },
  );
  // Свойства важнее атрибутов после создания: браузеру и фейковому DOM нужен
  // именно value/min/max как свойство, атрибут лишь задаёт начальное значение.
  widthSlider.min = "1";
  widthSlider.max = "16";
  widthSlider.step = "1";
  widthSlider.value = "3";
  const widthControl = h("label.notebook__widthControl", {}, widthSlider, widthValue);

  // Палитра пера: свотчи-кружки, активный подсвечен aria-pressed. Класс не
  // notebook__tool — это не инструмент, а настройка пера.
  let penColor = PEN_COLORS[0].hex;
  const colorButtons = PEN_COLORS.map(({ hex, label }) => {
    const button = h(
      "button.notebook__color",
      { type: "button", title: `Pen colour: ${label}`, "aria-label": `Pen colour ${label}`, "aria-pressed": "false", dataset: { color: hex } },
    );
    button.style.background = hex;
    button.addEventListener("click", () => setPenColor(hex));
    return button;
  });
  const colorControl = h("span.notebook__colors", { role: "group", "aria-label": "Pen colour" }, ...colorButtons);

  // Масштаб листа: кнопки и подпись. Щипок двумя пальцами живёт в движке и
  // меняет масштаб сам — подпись синхронизируем при открытии редактора и в
  // onChange штрихов (см. syncZoomLabel).
  const zoomValue = h("output.notebook__zoomValue", { "aria-hidden": "true" }, "100%");
  const zoomOutButton = h(
    "button.iconBtn.notebook__zoomBtn",
    { type: "button", title: "Zoom out", "aria-label": "Zoom out" },
    icon(ICONS.minus, { size: 18 }),
  );
  const zoomInButton = h(
    "button.iconBtn.notebook__zoomBtn",
    { type: "button", title: "Zoom in", "aria-label": "Zoom in" },
    icon(ICONS.plus, { size: 18 }),
  );
  const zoomControl = h("span.notebook__zoom", {}, zoomOutButton, zoomValue, zoomInButton);

  // Глаз: переключатель показа исходной картинки под разметкой (движок
  // setShowOriginal переключает только просмотр, экспорт всегда с пометками).
  // По умолчанию при открытии документа с источником глаз включён.
  const eyeButton = h(
    "button.iconBtn.notebook__eye",
    { type: "button", title: "Show or hide the original", "aria-label": "Show or hide the original", "aria-pressed": "false" },
    icon(ICONS.eye, { size: 18 }),
  );

  // Полноэкранный режим — кнопка тулбара редактора: заголовка с названием
  // панели больше нет, и в покое панель скрыта целиком.
  const fullscreenButton = h(
    "button.iconBtn.notebook__fullscreen",
    { type: "button", title: "Fullscreen notebook", "aria-label": "Fullscreen notebook", "aria-pressed": "false" },
    icon(ICONS.fullscreen, { size: 18 }),
  );

  const undoButton = h(
    "button.iconBtn.notebook__tool",
    { type: "button", title: "Undo", "aria-label": "Undo" },
    icon(ICONS.undo, { size: 18 }),
  );
  const redoButton = h(
    "button.iconBtn.notebook__tool",
    { type: "button", title: "Redo", "aria-label": "Redo" },
    icon(ICONS.redo, { size: 18 }),
  );
  const cancelButton = h("button.btn.btn--xs.notebook__cancel", { type: "button" }, "Cancel");
  const doneButton = h("button.btn.btn--primary.btn--xs.notebook__done", { type: "button" }, "Done");
  const toolbar = h(
    "div.notebook__toolbar",
    { role: "toolbar", "aria-label": "Notebook tools" },
    toolButton("pen", "Pen", "pen"),
    toolButton("eraser", "Eraser (part of a stroke)", "eraser"),
    toolButton("strokeEraser", "Eraser (whole stroke)", "strokeEraser"),
    toolButton("hand", "Hand (scroll the sheet)", "hand"),
    widthControl,
    colorControl,
    zoomControl,
    eyeButton,
    undoButton,
    redoButton,
    h("span.notebook__spacer", {}),
    fullscreenButton,
    cancelButton,
    doneButton,
  );

  // Опция документа «Вместе с оригиналом»: явно выключена по умолчанию.
  // Живёт над листом редактора и действует только на документы с картинкой.
  const withOriginalInput = h("input.notebook__withOriginalInput", { type: "checkbox" });
  const withOriginalRow = h(
    "label.notebook__withOriginalRow",
    {},
    withOriginalInput,
    h("span.notebook__withOriginalLabel", {}, "With original"),
  );

  const editorView = h("div.notebook__editorView", { hidden: true }, toolbar, withOriginalRow, scrollArea);

  // Ошибки пользователю (загрузка картинки, подготовка отправки) — одной
  // строкой над редактором, без всплывающих тостов поверх листа. Строка
  // живёт вне панели: ошибка загрузки должна быть видна и в покое, когда
  // редактор свёрнут и панель скрыта.
  const errorEl = h("div.notebook__error", { hidden: true, role: "alert" }, "");

  const panelEl = h(
    "section.notebook__panel",
    { hidden: true, "aria-label": "Notebook" },
    editorView,
  );
  container.replaceChildren(errorEl, panelEl);

  // -- Состояние -------------------------------------------------------------
  let ink = null;
  let openState = false;
  let tool = "pen";
  // Ширины запоминаются по отдельности при переключениях: у пера своя
  // (1..16, по умолчанию 3), у обоих ластиков одна общая на двоих
  // (2..80, по умолчанию 28) — это диаметр круга стирания в движке.
  let penWidth = 3;
  let eraserWidth = 28;
  let strokeCount = 0;
  let canUndo = false;
  let canRedo = false;

  // Документы текущего контекста и редакторское состояние.
  let documents = []; // {id, strokes, source, includeOriginal}
  let activeId = null; // документ, открытый в редакторе
  let editorIsNew = false; // документ создан ради этой правки (Cancel удаляет)
  let editorAttachment = null; // {id, src} лотка, забрать при Done через takeImage
  let baseline = null; // снимок {strokes, includeOriginal} на момент открытия — для Cancel
  const decodedCache = new Map(); // id -> декодированная картинка (не в стор)
  const decodePending = new Set(); // id -> декод уже идёт (повторный вызов не дублирует)
  // Показ оригинала в редакторе (только просмотр): открытие документа с
  // картинкой включает его до первого штриха, глаз переключает вручную.
  // Поздний декод документа применяет именно это состояние, а не наоборот.
  let originalVisible = false;

  let scope = scopeOf(store.get().user);
  let drafts = null;
  let currentCtx = null;
  let loadSeq = 0;
  let editsVersion = 0;
  let applying = false;
  let saveTimer = null;
  // Последний сохранённый/загруженный снимок по контексту: по нему принятие
  // сверяется с уже ушедшим с экрана чатом (поздние правки там невозможны,
  // но снимок мог обновиться сохранением перед уходом).
  const known = new Map();
  // Ожидание принятия своей отправки (см. beginSend ниже).
  let pendingSend = null;

  const makeDrafts = (ownerScope) => createDraftStore({
    scope: ownerScope,
    onError: (error, details) => {
      // missing-scope при ещё не загруженном аккаунте - ожидаемый переходный
      // режим (только RAM), шумом в консоль не засоряем.
      if (details?.code === "missing-scope") return;
      console.warn("Notebook draft storage failed; keeping the draft in this session only", error, details);
    },
  });
  drafts = makeDrafts(scope);

  // -- Документы: помощники ---------------------------------------------------
  const activeDocument = () => documents.find((doc) => doc.id === activeId) ?? null;

  /** Штрихи документа сейчас: у открытого в редакторе — живьём из движка. */
  function strokesOf(doc) {
    return activeId === doc.id && ink ? ink.getStrokes() : doc.strokes;
  }

  /** Подмешать живые штрихи редактора в запись документа. */
  function syncActiveStrokes() {
    const doc = activeDocument();
    if (doc && ink) doc.strokes = clone(ink.getStrokes());
  }

  /** Сериализуемый вид документа для стора/экспорта (без кэша картинок). */
  function serializableDoc(doc) {
    return {
      id: doc.id,
      strokes: clone(strokesOf(doc)),
      source: typeof doc.source === "string" && doc.source ? doc.source : null,
      includeOriginal: Boolean(doc.includeOriginal),
    };
  }

  /** Документы, имеющие смысл вне редактора: есть пометки или картинка. */
  function visibleDocuments() {
    syncActiveStrokes();
    return documents.filter((doc) => doc.strokes.length > 0 || doc.source);
  }

  /** Legacy-зеркало `strokes`: живой лист активного документа либо первый с пометками. */
  function legacyStrokes() {
    syncActiveStrokes();
    const active = activeDocument();
    if (active) return clone(active.strokes);
    const first = documents.find((doc) => doc.strokes.length > 0);
    return first ? clone(first.strokes) : [];
  }

  function documentsSnapshot() {
    return visibleDocuments().map(serializableDoc);
  }

  /** Документы, которые уйдут в отправку: есть пометки (без пометок — пусто). */
  function exportableDocuments() {
    syncActiveStrokes();
    return documents.filter((doc) => doc.strokes.length > 0);
  }

  function showError(message) {
    errorEl.textContent = message ?? "";
    errorEl.hidden = !message;
  }

  // -- Миниатюры ---------------------------------------------------------------
  function previewFor(doc) {
    try {
      const url = ink?.toImageForStrokes?.(clone(strokesOf(doc)), {
        background: decodedCache.get(doc.id) ?? null,
        maxSide: 256,
      });
      if (url) return url;
    } catch {
      // Превью не обязано работать любой ценой: покажем исходник, если есть.
    }
    return doc.source ?? null;
  }

  /**
   * Миниатюры теперь рисует штатный лоток композера рядом с файлами:
   * панель только просит композер перерисовать лоток (refreshTray), а
   * сами элементы композер строит по хуку traySheets (см. ниже) текущими
   * стилями вложений — карандаш слева, крестик справа. Отдельной ленты
   * миниатюр у панели больше нет, и дублирующей отправки из неё тоже.
   */
  function renderThumbs() {
    if (typeof composer.refreshTray === "function") composer.refreshTray();
    else composer.refresh?.();
  }

  /**
   * Данные миниатюр для лотка композера: каждый видимый документ — свой
   * независимый лист (есть пометки или картинка-основание). Пока редактор
   * открыт, миниатюр в лотке нет: лист и так перед глазами в редакторе.
   * Документ без превью в лоток не попадает (битая картинка хуже, чем нет).
   */
  function sheetTrayItems() {
    if (openState) return [];
    const items = [];
    for (const doc of visibleDocuments()) {
      const src = previewFor(doc);
      if (typeof src === "string" && src) items.push({ id: doc.id, src, name: `Notebook sheet ${items.length + 1}` });
    }
    return items;
  }

  // -- Черновик: снимок, сохранение, загрузка ----------------------------------
  const snapshot = () => ({
    text: composer.value ?? "",
    strokes: legacyStrokes(),
    documents: documentsSnapshot(),
  });
  const isEmpty = (snap) => !snap.text.trim() && (snap.documents?.length ?? 0) === 0;

  function persist(ctx, store0, snap) {
    if (!ctx || !store0) return;
    if (isEmpty(snap)) {
      // Идёт ожидание принятия отправки: пустой экран после обычной текстовой
      // отправки (поле очищено в submit) черновик в хранилище не стирает -
      // сниммет его только onAccepted, а onRefused вернёт текст обратно.
      if (pendingSend) return;
      known.delete(ctx);
      void store0.clear(ctx);
      return;
    }
    known.set(ctx, clone(snap));
    void store0.save(ctx, clone(snap));
  }

  function flushSave() {
    if (saveTimer) { clearTimeout(saveTimer); saveTimer = null; }
    persist(currentCtx, drafts, snapshot());
  }

  function scheduleSave() {
    if (applying || !currentCtx) return;
    if (saveTimer) clearTimeout(saveTimer);
    saveTimer = setTimeout(() => { saveTimer = null; flushSave(); }, debounceMs);
  }

  function noteEdit() {
    if (applying) return;
    editsVersion += 1;
    scheduleSave();
  }

  /** Программные смены движка под applying: onChange не считает их правками. */
  function applyInk(fn) {
    applying = true;
    try {
      fn();
    } finally {
      applying = false;
    }
  }

  /** Нормализация документов из стора: битые элементы отбрасываются мягко. */
  function normalizeDocuments(draft) {
    if (Array.isArray(draft?.documents)) {
      const out = [];
      for (const raw of draft.documents) {
        if (!raw || typeof raw !== "object" || Array.isArray(raw)) continue;
        const id = raw.id === undefined || raw.id === null || raw.id === "" ? nextDocId() : String(raw.id);
        out.push({
          id,
          strokes: Array.isArray(raw.strokes) ? clone(raw.strokes) : [],
          source: typeof raw.source === "string" && raw.source ? raw.source : null,
          includeOriginal: Boolean(raw.includeOriginal),
        });
      }
      return out;
    }
    // Legacy без documents: одиночный лист становится единственным документом.
    if (Array.isArray(draft?.strokes) && draft.strokes.length > 0) {
      return [{ id: nextDocId(), strokes: clone(draft.strokes), source: null, includeOriginal: false }];
    }
    return [];
  }

  /**
   * Догрузить декодированную картинку документа в кэш (фон для экспорта).
   * Идёт один декод на документ: повторные вызовы (загрузка черновика +
   * открытие редактора) ждут тот же промис. Пока декод не приземлился,
   * открытый редактор держит движок в backgroundPending — штрих до фона
   * не ляжет в чужие координаты; ошибка декода блок снимает, чтобы лист
   * не оказался мёртвым навсегда, а экспорт штатно откажет по готовности.
   */
  function ensureDecoded(doc) {
    if (!doc.source || decodedCache.has(doc.id) || decodePending.has(doc.id)) return;
    decodePending.add(doc.id);
    // Синхронный бросок декодера — тот же отказ загрузки, а не падение панели.
    void Promise.resolve()
      .then(() => decodeImage(doc.source))
      .then(({ image }) => {
        if (!documents.some((candidate) => candidate.id === doc.id)) return;
        decodedCache.set(doc.id, image);
        renderThumbs();
        if (activeId === doc.id) {
          // Редактор открыт и картинка только что декодировалась: показать
          // её сразу (состояние глаза на этот момент), не дожидаясь штриха.
          ink?.setBackground?.(image);
          ink?.setBackgroundPending?.(false);
          ink?.setShowOriginal?.(originalVisible);
          ink?.refresh?.();
        }
      })
      .catch(() => {
        // Фон не поднялся: превью покажет штрихи/исходник, а экспорт этого
        // документа штатно откажет целиком, а не уйдёт голым оригиналом.
        if (activeId === doc.id) ink?.setBackgroundPending?.(false);
      })
      // Сеттл в любом исходе: следующий ensureDecoded сможет повторить попытку.
      .finally(() => {
        decodePending.delete(doc.id);
      });
  }

  /** Применить черновик к экрану (под applying). Редактор при этом закрыт. */
  function applyDraft(draft, { keepCurrent = false } = {}) {
    applyInk(() => {
      if (!keepCurrent && composer.replaceValue) composer.replaceValue(draft?.text ?? "");
      else if (!keepCurrent && composer.setValue) composer.setValue(draft?.text ?? "");
      documents = normalizeDocuments(draft);
      activeId = null;
      editorIsNew = false;
      editorAttachment = null;
      baseline = null;
      decodedCache.clear();
      originalVisible = false;
      ink?.setStrokes([]);
      ink?.setBackground?.(null);
      ink?.setBackgroundPending?.(false);
      ink?.setShowOriginal?.(false);
      ink?.setZoom?.(1);
    });
    for (const doc of documents) ensureDecoded(doc);
    strokeCount = 0;
    canUndo = false;
    canRedo = false;
    syncHistoryButtons();
    collapseEditor();
  }

  function clearDocuments() {
    documents = [];
    activeId = null;
    editorIsNew = false;
    editorAttachment = null;
    baseline = null;
    decodedCache.clear();
  }

  function clearPanel() {
    applyInk(() => {
      originalVisible = false;
      ink?.setStrokes([]);
      ink?.setBackground?.(null);
      ink?.setBackgroundPending?.(false);
      ink?.setShowOriginal?.(false);
      ink?.setZoom?.(1);
      if (composer.clearValue) composer.clearValue();
      else composer.setValue?.("");
    });
    clearDocuments();
    strokeCount = 0;
    canUndo = false;
    canRedo = false;
    syncHistoryButtons();
    collapseEditor();
  }

  /**
   * Загрузить черновик контекста. Поздний ответ не применяется: поколение
   * (loadSeq) защищает смену чата/владельца, editsVersion - правки, сделанные
   * пока загрузка шла. Если при переходе была чужая правка вне контекста
   * (префилл ?prompt= из пустого чата), она остаётся и становится черновиком
   * нового контекста, а не затирается найденным черновиком.
   */
  function loadCurrent(ctx, { keepCurrent = false } = {}) {
    if (!ctx || !drafts) return;
    const seq = loadSeq;
    const editsAt = editsVersion;
    const inst = drafts;
    void inst.load(ctx).then((draft) => {
      if (seq !== loadSeq || inst !== drafts || store.get().contextId !== ctx || editsVersion !== editsAt) return;
      if (!draft || keepCurrent) {
        if (keepCurrent) clearDocuments();
        else clearPanel();
        if (draft && keepCurrent) {
          // Текст на экране чужой (префилл): черновик нового контекста
          // пишется целиком на следующем сохранении, документы берём из стора.
          documents = normalizeDocuments(draft);
          for (const doc of documents) ensureDecoded(doc);
          collapseEditor();
        }
        return;
      }
      applyDraft(draft);
    });
  }

  function onScopeOrContext() {
    // Смена чата или владельца: полноэкранный режим не переживает переход,
    // панель остаётся обычной (черновик уходящего контекста пишется ниже).
    leaveFullscreen();
    const state = store.get();
    const newScope = scopeOf(state.user);
    const newCtx = state.contextId ?? null;
    if (newScope !== scope) {
      const oldCtx = currentCtx;
      const oldScope = scope;
      loadSeq += 1;
      if (saveTimer) { clearTimeout(saveTimer); saveTimer = null; }
      if (oldCtx) persist(oldCtx, drafts, { text: composer.value ?? "", strokes: legacyStrokes(), documents: documentsSnapshot() });
      scope = newScope;
      drafts = makeDrafts(scope);
      if (oldScope === null && newCtx !== null && newCtx === oldCtx) {
        // Владелец впервые уточнился (был временный безымянный RAM-scope
        // до загрузки аккаунта): тот же чат, экран не трогаем — ни
        // clearPanel, ни повторной загрузки. Снимок сразу уходит уже в
        // пользовательский scope. Между двумя названными аккаунтами ниже
        // работает обычный путь: чужой экран не переезжает.
        persist(newCtx, drafts, snapshot());
        if (pendingSend && pendingSend.drafts !== drafts) pendingSend.drafts = drafts;
        return;
      }
      currentCtx = newCtx;
      if (pendingSend && pendingSend.drafts !== drafts) pendingSend.drafts = drafts;
      clearPanel();
      loadCurrent(newCtx);
      return;
    }
    if (newCtx === currentCtx) return;
    const oldCtx = currentCtx;
    loadSeq += 1;
    if (saveTimer) { clearTimeout(saveTimer); saveTimer = null; }
    if (oldCtx) persist(oldCtx, drafts, snapshot());
    currentCtx = newCtx;
    // Первая отправка создаёт чат уже после submit: ожидание без контекста
    // принимает контекст, в котором сообщение на самом деле ушло.
    if (pendingSend && !pendingSend.contextId) pendingSend.contextId = newCtx;
    const keepCurrent = oldCtx === null && !isEmpty(snapshot());
    if (oldCtx !== null) clearPanel();
    loadCurrent(newCtx, { keepCurrent });
  }

  // -- Отправка: хуки композера -------------------------------------------------
  /** Разметка одного документа целиком для отправки; null — пусто, throw — отказ. */
  function exportMarked(doc) {
    const strokes = strokesOf(doc);
    if (!strokes.length) return null;
    let url = null;
    if (doc.source) {
      // Документ с основой экспортируется ТОЛЬКО разметкой на фоне оригинала.
      // Нет декодированной картинки — честный отказ всей отправки, а не
      // подмена результата правки голым необработанным оригиналом.
      const background = decodedCache.get(doc.id);
      if (!background) throw new Error("A sheet image is not ready to send yet. Reopen it and try again.");
      url = ink?.toImageForStrokes?.(clone(strokes), { background, maxSide: 2048 });
    } else if (activeId === doc.id) {
      url = ink?.toImage?.({ maxSide: 2048 });
    } else {
      url = ink?.toImageForStrokes?.(clone(strokes), { maxSide: 2048 });
    }
    if (!url) throw new Error("A notebook sheet could not be prepared for sending.");
    return url;
  }

  function acceptPending(info) {
    const pending = pendingSend;
    pendingSend = null;
    if (!pending) return;
    const ctx = info?.contextId ?? pending.contextId;
    // Контекст так и не появился: исход неопределён, ничего не стираем.
    if (!ctx) return;
    const same = (a, b) => JSON.stringify(a) === JSON.stringify(b);
    if (ctx === currentCtx) {
      // Текст снимается, только если поле всё ещё ровно отправленное.
      if (composer.clearTextIfMatches) composer.clearTextIfMatches(pending.text);
      composer.removeAttachments?.(pending.attachmentIds);
      // Снять ровно отправленные документы, неизменённые с момента отправки:
      // поздние правки (в т.ч. пока редактор открыт) переживают принятие.
      const sentById = new Map((pending.documents ?? []).map((doc) => [doc.id, doc]));
      const kept = [];
      for (const doc of documents) {
        const sent = sentById.get(doc.id);
        if (sent && same(serializableDoc(doc), sent)) {
          decodedCache.delete(doc.id);
          continue;
        }
        kept.push(doc);
      }
      documents = kept;
      if (activeId && !documents.some((doc) => doc.id === activeId)) {
        activeId = null;
        editorIsNew = false;
        editorAttachment = null;
        baseline = null;
        collapseEditor();
      }
      // Редактор закрыт — холст движка не источник правды (это список
      // документов; холст перезагрузится при открытии): снятый принятием
      // лист с холста убираем, иначе он выглядел бы неотправленным.
      if (!activeId) {
        applyInk(() => ink?.setStrokes([]));
        strokeCount = 0;
      }
      renderThumbs();
      // Сохранить оставшееся (или очистить стор, если черновик пуст): решает
      // persist по снимку; pendingSend уже сброшен, его защита не мешает.
      scheduleSave();
    } else {
      // Контекст уже ушёл с экрана: сверяемся с его последним снимком.
      // Совпал - хранилище можно очистить; нет - там лежит более новый.
      const saved = known.get(ctx);
      if (saved && saved.text === pending.text && same(saved.documents ?? [], pending.documents ?? [])) {
        known.delete(ctx);
        void pending.drafts?.clear(ctx);
      }
    }
    composer.refresh?.();
  }

  /**
   * Отказ или неопределённый исход отправки. Для листов и вложений всё уже
   * на экране - трогать нечего. Для обычной текстовой отправки поле было
   * очищено сразу в submit: возвращаем отправленное ровно тогда, когда с
   * тех пор ничего не напечатали и контекст остался тем же.
   */
  function refusePending(info) {
    const pending = pendingSend;
    pendingSend = null;
    if (!pending) return;
    const ctx = info?.contextId ?? pending.contextId;
    if (pending.immediateClear && ctx && ctx === currentCtx && isEmpty(snapshot())
      && (pending.text.trim() || (pending.documents?.length ?? 0) > 0)) {
      applyInk(() => {
        documents = clone(pending.documents ?? []);
        activeId = null;
        editorIsNew = false;
        editorAttachment = null;
        baseline = null;
        ink?.setStrokes([]);
        ink?.setBackground?.(null);
        if (composer.replaceValue) composer.replaceValue(pending.text);
        else composer.setValue?.(pending.text);
      });
      for (const doc of documents) ensureDecoded(doc);
      strokeCount = 0;
      canUndo = false;
      canRedo = false;
      syncHistoryButtons();
      collapseEditor();
      known.set(ctx, clone({ text: pending.text, strokes: pending.strokes, documents: pending.documents }));
      scheduleSave();
    }
    composer.refresh?.();
  }

  const hooks = {
    /** Есть ли хоть один лист с пометками: композер показывает Send и добавляет картинки. */
    hasSheet: () => exportableDocuments().length > 0,
    hasInk: () => exportableDocuments().length > 0,
    /** Первый готовый лист штатным data URL целиком для отправки, или null, если пусто. */
    sheetImage: () => {
      const [first] = exportableDocuments();
      if (!first) return null;
      try {
        return exportMarked(first);
      } catch {
        return null;
      }
    },
    /**
     * Все листы для отправки: сначала обычные вложения добавит композер,
     * здесь — только листы; пары «оригинал + разметка» помечены индексами
     * оригиналов только у документов с включённой в редакторе опцией
     * «Вместе с оригиналом». Ошибка подготовки любого листа бросает целиком:
     * композер отказывает до beginSend, частично не уходит ничего.
     */
    sheetImages() {
      const images = [];
      const pairs = [];
      for (const doc of exportableDocuments()) {
        const marked = exportMarked(doc); // бросит при ошибке — и это правильно
        if (doc.source && doc.includeOriginal) {
          pairs.push(images.length);
          images.push(doc.source);
        }
        images.push(marked);
      }
      return { images, pairs };
    },
    /**
     * Миниатюры листов для штатного лотка композера: в покое каждый видимый
     * документ — отдельная миниатюра рядом с файлами, пока редактор открыт —
     * пусто (лист перед глазами). Композер рисует их текущими стилями
     * вложений; отправка от миниатюр не зависит и идёт только sheetImages().
     */
    traySheets: () => sheetTrayItems(),
    /** Карандаш миниатюры листа в лотке: открыть редактор этого документа. */
    editSheet(id) {
      const doc = documents.find((candidate) => candidate.id === id);
      if (!doc) return;
      openState = true;
      panelEl.hidden = false;
      openEditor(doc);
    },
    /** Крестик миниатюры листа в лотке: удалить именно этот документ. */
    removeSheet(id) {
      removeDocument(id);
    },
    /**
     * Незавершённое редактирование запрещает отправку целиком: композер
     * покажет свой тост, а Done/Cancel в редакторе сначала закроют правку.
     * Строгое false сюда возвращаем только при открытом редакторе.
     */
    beforeSubmit: () => !activeId,
    /**
     * Карандаш готовой картинки лотка: оригинал сначала уходит в безопасную
     * локальную копию, правка заменяет её в лотке только по Done (takeImage),
     * а отмена оставляет картинку лотка как была.
     */
    editAttachment({ id, src } = {}) {
      if (typeof src !== "string" || !src) return;
      void addSourceDocument(src, { id, src });
    },
    /**
     * Зафиксировать отправку: вернуть колбэки принятия контроллеру чата.
     * Снапшот документов и экземпляр стора берутся здесь, чтобы принятие
     * чистило именно отправленное и именно в том scope, где оно сохранено.
     */
    beginSend(snap = {}) {
      syncActiveStrokes();
      pendingSend = {
        contextId: store.get().contextId ?? null,
        drafts,
        text: snap.text ?? composer.value ?? "",
        strokes: legacyStrokes(),
        documents: documentsSnapshot(),
        attachmentIds: [...(snap.attachmentIds ?? [])],
        immediateClear: Boolean(snap.immediateClear),
      };
      return {
        onAccepted: (info) => acceptPending(info),
        onRefused: (info) => refusePending(info),
      };
    },
  };

  // -- Редактор документа ---------------------------------------------------------
  function showEditorUI() {
    editorView.hidden = false;
  }

  /**
   * Покой после редактора: панель скрыта целиком (и из fullscreen тоже
   * выходим), редактор свёрнут, а листы видны только миниатюрами штатного
   * лотка композера. Обзора с кнопками и сводкой больше нет.
   */
  function collapseEditor() {
    leaveFullscreen();
    openState = false;
    editorView.hidden = true;
    panelEl.hidden = true;
    renderThumbs();
  }

  function syncHistoryButtons() {
    undoButton.disabled = !canUndo;
    redoButton.disabled = !canRedo;
  }

  function setPenColor(hex) {
    penColor = hex;
    ink?.setColor?.(hex);
    syncColorButtons();
  }

  function syncColorButtons() {
    for (const button of colorButtons) {
      button.setAttribute("aria-pressed", String(button.dataset.color === penColor));
    }
  }

  function syncZoomLabel() {
    const zoom = ink?.getZoom?.();
    zoomValue.textContent = Number.isFinite(zoom) ? `${Math.round(zoom * 100)}%` : "100%";
  }

  function stepZoom(delta) {
    const current = ink?.getZoom?.();
    const base = Number.isFinite(current) ? current : 1;
    const next = Math.min(5, Math.max(1, Math.round((base + delta) * 100) / 100));
    ink?.setZoom?.(next);
    syncZoomLabel();
  }

  /** Глаз доступен только документу с картинкой-основанием. */
  function syncEye() {
    const doc = activeDocument();
    eyeButton.disabled = !doc?.source;
    eyeButton.setAttribute("aria-pressed", String(Boolean(doc?.source) && originalVisible));
  }

  function openEditor(doc, { isNew = false, attachment = null } = {}) {
    if (activeId && activeId !== doc.id) syncActiveStrokes();
    activeId = doc.id;
    editorIsNew = isNew;
    editorAttachment = attachment;
    baseline = { strokes: clone(doc.strokes), includeOriginal: Boolean(doc.includeOriginal) };
    showError(null);
    showEditorUI();
    // Сначала показать панель — только потом мерить холст и ставить фон:
    // скрытый canvas мерится в ноль, и refresh() после открытия обязан
    // перерисовать фон в настоящем размере, до любого штриха.
    openState = true;
    panelEl.hidden = false;
    // Исходник виден сразу при открытии (глаз потом может его спрятать);
    // если картинка ещё не декодировалась, состояние подхватит ensureDecoded.
    originalVisible = Boolean(doc.source);
    // Декод мог ещё не приземлиться (открыли черновик сразу после загрузки
    // или прошлый декод упал): запустить/повторить его и до приземления
    // держать перо на паузе, чтобы первый штрих не лёг раньше оригинала.
    if (doc.source) ensureDecoded(doc);
    applyInk(() => {
      ink?.setStrokes(clone(doc.strokes));
      ink?.setBackground?.(decodedCache.get(doc.id) ?? null);
      ink?.setBackgroundPending?.(Boolean(doc.source) && !decodedCache.has(doc.id));
      ink?.setShowOriginal?.(originalVisible);
      ink?.setZoom?.(1);
      ink?.setColor?.(penColor);
    });
    // Миниатюр в лотке на время редактора нет: лист перед глазами здесь.
    // Перерисовка лотка — только после загрузки штрихов в холст: композер
    // при sync зовёт hasInk(), а тот синхронизирует живые штрихи в активный
    // документ; раньше этого момента холст ещё держит прежний лист и его
    // штрихи попали бы в только что открытый документ.
    renderThumbs();
    withOriginalInput.checked = Boolean(doc.includeOriginal);
    withOriginalInput.disabled = !doc.source;
    strokeCount = doc.strokes.length;
    canUndo = false;
    canRedo = false;
    syncHistoryButtons();
    syncColorButtons();
    syncZoomLabel();
    syncEye();
    ink?.refresh?.();
    toolButtons.get(tool)?.focus?.();
    composer.refresh?.();
  }

  /** Удалить документ из списка без следов (крестик миниатюры, пустая правка). */
  function removeDocument(id) {
    const wasActive = activeId === id;
    if (wasActive) {
      activeId = null;
      editorIsNew = false;
      editorAttachment = null;
      baseline = null;
    }
    documents = documents.filter((doc) => doc.id !== id);
    decodedCache.delete(id);
    if (wasActive) applyInk(() => ink?.setStrokes([]));
    if (wasActive) collapseEditor();
    else renderThumbs();
    noteEdit();
    composer.refresh?.();
  }

  /**
   * Завершить редактор: Done (commit=true) сохраняет штрихи документа, для
   * картинки лотка с пометками забирает оригинал из лотка (takeImage), чтобы
   * он не ушёл второй раз; пустая новая правка документ не оставляет.
   * Cancel (commit=false) откатывает к baseline либо удаляет новый документ;
   * takeImage при отмене не зовётся никогда — картинка лотка остаётся.
   * Оба пути сворачивают редактор в покой: панель скрыта, лист виден только
   * миниатюрой в лотке композера.
   */
  function finishEditor(commit) {
    const doc = activeDocument();
    if (!doc) {
      collapseEditor();
      return;
    }
    if (commit) {
      syncActiveStrokes();
      if (editorIsNew && doc.strokes.length === 0) {
        documents = documents.filter((candidate) => candidate.id !== doc.id);
        decodedCache.delete(doc.id);
      } else if (editorAttachment) {
        composer.takeImage?.(editorAttachment.id, editorAttachment.src);
      }
    } else if (editorIsNew) {
      documents = documents.filter((candidate) => candidate.id !== doc.id);
      decodedCache.delete(doc.id);
    } else {
      doc.strokes = clone(baseline?.strokes ?? doc.strokes);
      doc.includeOriginal = Boolean(baseline?.includeOriginal);
      applyInk(() => ink?.setStrokes(clone(doc.strokes)));
      withOriginalInput.checked = Boolean(doc.includeOriginal);
    }
    activeId = null;
    editorIsNew = false;
    editorAttachment = null;
    baseline = null;
    strokeCount = activeDocument() ? ink?.getStrokes().length ?? 0 : 0;
    collapseEditor();
    composer.focus?.();
    noteEdit();
    composer.refresh?.();
  }

  /** Новый чистый лист: всегда пустой документ, без прошлого содержимого. */
  function newSheet() {
    const doc = { id: nextDocId(), strokes: [], source: null, includeOriginal: false };
    documents.push(doc);
    openState = true;
    panelEl.hidden = false;
    openEditor(doc, { isNew: true });
  }

  /**
   * Создать документ из картинки по источнику: декодировать безопасно, при
   * успехе открыть редактор. Ошибка загрузки или уход контекста во время неё
   * не создают ничего и не теряют существующие листы.
   */
  async function addSourceDocument(src, attachment = null) {
    const ctxAtStart = currentCtx;
    const scopeAtStart = scope;
    let decoded;
    try {
      decoded = await decodeImage(src);
    } catch {
      if (ctxAtStart === currentCtx && scopeAtStart === scope) {
        // Панель ради ошибки не открываем: строка ошибки живёт вне неё и
        // видна в покое, редактор и документы не трогаем.
        showError("The image could not be loaded for editing. The original is untouched.");
      }
      return null;
    }
    if (!decoded || typeof decoded.dataUrl !== "string" || !decoded.dataUrl) {
      showError("The image could not be loaded for editing. The original is untouched.");
      return null;
    }
    // Контекст ушёл, пока грузили: чужую картинку в чужой чат не подмешиваем.
    if (ctxAtStart !== currentCtx || scopeAtStart !== scope) return null;
    const doc = { id: nextDocId(), strokes: [], source: decoded.dataUrl, includeOriginal: false };
    documents.push(doc);
    if (decoded.image) decodedCache.set(doc.id, decoded.image);
    openState = true;
    panelEl.hidden = false;
    openEditor(doc, { isNew: true, attachment });
    noteEdit();
    composer.refresh?.();
    return doc;
  }

  // -- Инструменты ------------------------------------------------------------------
  // Границы и подпись ползунка для активного инструмента; для руки ширины нет.
  function widthConfig() {
    if (tool === "pen") return { min: 1, max: 16, value: penWidth, label: "Pen width" };
    if (tool === "eraser" || tool === "strokeEraser") return { min: 2, max: 80, value: eraserWidth, label: "Eraser width" };
    return null;
  }

  // Показать ползунок активного инструмента с его запомненным значением и
  // отправить ширину в движок. У обоих ластиков значение одно общее, поэтому
  // переход между ними ползунок только переподписывает, а не сбрасывает.
  // Методы ширин вызываются через ?. — движок может ещё не знать их.
  function syncWidthControl() {
    const config = widthConfig();
    widthControl.hidden = !config;
    if (!config) return;
    widthSlider.min = String(config.min);
    widthSlider.max = String(config.max);
    widthSlider.step = "1";
    widthSlider.value = String(config.value);
    widthSlider.setAttribute("min", String(config.min));
    widthSlider.setAttribute("max", String(config.max));
    widthSlider.setAttribute("value", String(config.value));
    widthSlider.setAttribute("aria-label", config.label);
    widthSlider.setAttribute("aria-valuetext", String(config.value));
    widthValue.textContent = String(config.value);
    if (tool === "pen") ink?.setPenWidth?.(config.value);
    else ink?.setEraserWidth?.(config.value);
  }

  // Движение ползунка: запомнить значение именно этого инструмента и сразу
  // отдать движку; ширина другого инструмента при этом не меняется.
  function onWidthInput() {
    const config = widthConfig();
    if (!config) return;
    const raw = Number(widthSlider.value);
    if (!Number.isFinite(raw)) return;
    const value = Math.min(config.max, Math.max(config.min, Math.round(raw)));
    if (tool === "pen") penWidth = value;
    else eraserWidth = value;
    widthSlider.value = String(value);
    widthSlider.setAttribute("aria-valuetext", String(value));
    widthValue.textContent = String(value);
    if (tool === "pen") ink?.setPenWidth?.(value);
    else ink?.setEraserWidth?.(value);
  }

  function setTool(name) {
    tool = name;
    ink?.setTool(name);
    for (const [buttonName, button] of toolButtons) {
      button.setAttribute("aria-pressed", String(buttonName === name));
    }
    syncWidthControl();
  }

  // -- Полноэкранный режим ------------------------------------------------------
  // Входа два: настоящий Fullscreen API (режим "api" — панелью владеет браузер,
  // источник правды document.fullscreenElement, выход по Escape и системным
  // жестам приходит событием fullscreenchange) и запасной полнооконный
  // CSS-режим (класс на панели), когда API нет (iPhone) или браузер отказал в
  // запросе (нет жеста, политика встраивания). Вход — только из клика кнопки:
  // Fullscreen API требует пользовательского жеста. Штрихи, инструмент и
  // ширины при входе/выходе не трогаем; движку лишь сообщаем о смене размера.
  let fsMode = null; // null | "api" | "css"

  const isApiFullscreen = () =>
    typeof document !== "undefined" && document.fullscreenElement === panelEl;

  // После смены размера канваса движку нужно перечитать габариты листа.
  function refreshAfterResize() {
    ink?.refresh?.();
  }

  // Кнопка показывает обратную сторону: в fullscreen она выходит.
  function syncFullscreenButton() {
    const active = fsMode !== null;
    fullscreenButton.setAttribute("aria-pressed", String(active));
    const label = active ? "Exit fullscreen notebook" : "Fullscreen notebook";
    fullscreenButton.setAttribute("title", label);
    fullscreenButton.setAttribute("aria-label", label);
    fullscreenButton.replaceChildren(icon(active ? ICONS.fullscreenExit : ICONS.fullscreen, { size: 18 }));
  }

  function enterCssFullscreen() {
    fsMode = "css";
    panelEl.classList.add("notebook__panel--fullscreen");
    syncFullscreenButton();
    refreshAfterResize();
  }

  function exitApiFullscreen() {
    if (typeof document?.exitFullscreen !== "function") return;
    try {
      const result = document.exitFullscreen();
      // Отказ выходить (или уже вышли сами) не должен шуметь в консоли.
      if (result && typeof result.catch === "function") result.catch(() => {});
    } catch {
      // Режим сбросит событие fullscreenchange либо следующая синхронизация.
    }
  }

  async function enterFullscreen() {
    if (typeof panelEl.requestFullscreen !== "function") {
      enterCssFullscreen();
      return;
    }
    try {
      // Сам вызов идёт синхронно из клика (жест ещё жив); await лишь ждёт
      // исхода уже сделанного запроса.
      const result = panelEl.requestFullscreen();
      if (result && typeof result.then === "function") await result;
    } catch {
      // Браузер отказал (политика, нет жеста) — тот же полнооконный режим
      // средствами CSS, чтобы лист не остался маленьким.
      enterCssFullscreen();
      return;
    }
    // Запрос принят: режим выставит событие fullscreenchange. Если промис
    // ушёл, а элемент полноэкранным так и не стал (старая реализация, событие
    // не пришло), не оставляем пользователя без полноэкранного режима.
    if (!isApiFullscreen() && fsMode !== "api") enterCssFullscreen();
  }

  // Покинуть полноэкранный режим любым путём: кнопка, Close (closePanel),
  // смена чата/владельца. Для "api" лишь просим браузер выйти — fsMode сбросит
  // событие; для CSS снимаем класс сразу.
  function leaveFullscreen() {
    if (fsMode === "css") {
      fsMode = null;
      panelEl.classList.remove("notebook__panel--fullscreen");
      refreshAfterResize();
    }
    if (isApiFullscreen()) exitApiFullscreen();
    else if (fsMode === "api") fsMode = null;
    syncFullscreenButton();
  }

  function toggleFullscreen() {
    if (fsMode === "css") {
      leaveFullscreen();
      return;
    }
    if (fsMode === "api" || isApiFullscreen()) {
      exitApiFullscreen();
      return;
    }
    void enterFullscreen();
  }

  // Вход по API и системный выход (Escape, браузерный UI, жест) приходят
  // сюда: синхронизируем режим и кнопку с тем, что сделал браузер.
  function onFullscreenChange() {
    if (isApiFullscreen()) {
      fsMode = "api";
      // Гонка с CSS-запасом не нужна: API-режим важнее, класс убираем.
      panelEl.classList.remove("notebook__panel--fullscreen");
    } else if (fsMode === "api") {
      fsMode = null;
    }
    syncFullscreenButton();
    refreshAfterResize();
  }

  // -- Панель: открыть/закрыть, слушатели --------------------------------------
  /**
   * «+ → Блокнот» всегда новый чистый лист — существующие документы этим
   * входом не открываются: их правка начинается карандашом миниатюры в
   * штатном лотке композера. Публичный open() панели — тот же вход.
   */
  function openPanel() {
    newSheet();
  }

  function closePanel() {
    if (!openState) return;
    // Сначала выйти из fullscreen, потом прятать панель: скрытый
    // fullscreen-элемент браузер всё равно выбросит из режима, но запрос
    // выхода должен уйти, пока элемент ещё виден. Активный документ при этом
    // не теряется: штрихи синхронизированы, и миниатюра в лотке снова
    // открывает его карандашом.
    syncActiveStrokes();
    leaveFullscreen();
    openState = false;
    panelEl.hidden = true;
    renderThumbs();
    composer.focus?.();
  }

  // input — движение ползунка, change — его отпускание в части браузеров;
  // обработчик один и идемпотентный, двойной вызов ничего не меняет.
  widthSlider.addEventListener("input", onWidthInput);
  widthSlider.addEventListener("change", onWidthInput);
  undoButton.addEventListener("click", () => ink?.undo());
  redoButton.addEventListener("click", () => ink?.redo());
  zoomInButton.addEventListener("click", () => stepZoom(0.5));
  zoomOutButton.addEventListener("click", () => stepZoom(-0.5));
  // Глаз — переключатель показа оригинала: при открытии редактора он включён
  // (см. openEditor), клик прячет/возвращает картинку только в просмотре.
  // Экспорт от этого не зависит: разметка всегда идёт поверх оригинала.
  eyeButton.addEventListener("click", () => {
    if (eyeButton.disabled) return;
    originalVisible = !originalVisible;
    ink?.setShowOriginal?.(originalVisible);
    syncEye();
  });
  withOriginalInput.addEventListener("change", () => {
    const doc = activeDocument();
    if (doc) doc.includeOriginal = Boolean(withOriginalInput.checked);
    noteEdit();
  });
  // Клик — пользовательский жест, из него вход в Fullscreen API разрешён.
  fullscreenButton.addEventListener("click", toggleFullscreen);
  cancelButton.addEventListener("click", () => finishEditor(false));
  doneButton.addEventListener("click", () => finishEditor(true));
  panelEl.addEventListener("keydown", (event) => {
    if (event.key !== "Escape") return;
    // В CSS-полноэкранном режиме Escape сначала выходит из режима, панель
    // остаётся открытой, как после системного выхода из API-режима. В
    // API-режиме клавишу поглощает браузер и отвечает fullscreenchange;
    // если же событие дошло до нас, поведение — как вне режима: редактор
    // откатывает правку и сворачивается, без редактора панель просто закрывается.
    if (fsMode === "css") leaveFullscreen();
    else if (activeId) finishEditor(false);
    else closePanel();
  });
  openButton?.addEventListener("click", openPanel);

  try {
    ink = createInk({
      canvas,
      scrollArea,
      onChange: (strokes, { canUndo: u, canRedo: r } = {}) => {
        strokeCount = strokes.length;
        canUndo = Boolean(u);
        canRedo = Boolean(r);
        syncHistoryButtons();
        syncZoomLabel();
        noteEdit();
        composer.refresh?.();
      },
    });
  } catch (error) {
    console.warn("Notebook canvas unavailable", error);
    ink = null;
    if (openButton) openButton.disabled = true;
  }
  setTool("pen");
  // setTool отправил ширину пера; ширину ластиков по умолчанию отдаём сразу,
  // чтобы движок знал её ещё до первого переключения на ластик. Цвет по
  // умолчанию — тоже сразу, чтобы первый штрих не зависел от открытия палитры.
  ink?.setEraserWidth?.(eraserWidth);
  ink?.setColor?.(penColor);
  syncColorButtons();
  syncHistoryButtons();
  collapseEditor();

  composer.onTextChange?.(() => { noteEdit(); });
  store.watch(["contextId", "user"], onScopeOrContext);
  // Уход со страницы: успеть записать накопленный (дебаунсированный) снимок.
  if (typeof globalThis.addEventListener === "function") {
    globalThis.addEventListener("pagehide", () => {
      if (saveTimer) { clearTimeout(saveTimer); saveTimer = null; }
      if (currentCtx) persist(currentCtx, drafts, snapshot());
    });
  }
  // Системные входы/выходы Fullscreen API (Escape, браузерный UI, жест):
  // без слушателя кнопка показывала бы устаревшее состояние.
  if (typeof document !== "undefined" && typeof document.addEventListener === "function") {
    document.addEventListener("fullscreenchange", onFullscreenChange);
    // Карандаш картинки в истории: создаём новый документ поверх исходной
    // картинки; само сообщение истории не меняется (контракт message.js).
    document.addEventListener("grid:annotate-image", (event) => {
      const src = event?.detail?.src;
      if (typeof src === "string" && src) void addSourceDocument(src);
    });
  }

  composer.attachNotebook?.(hooks);

  return {
    hooks,
    open: openPanel,
    close: closePanel,
    get isOpen() { return openState; },
    snapshot,
    elements: {
      panelEl, canvas, scrollArea, toolbar,
      widthControl, widthSlider, widthValue, fullscreenButton,
      editorView, cancelButton, doneButton, eyeButton, withOriginalInput,
      zoomValue, zoomInButton, zoomOutButton, colorButtons, errorEl,
    },
  };
}
