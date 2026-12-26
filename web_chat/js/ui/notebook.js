/**
 * Панель блокнота в композере: рукописный лист (ui/ink-notebook.js) рядом с
 * текстом, миниатюра свёрнутого листа и устойчивый черновик
 * (lib/notebook-drafts.js) по владельцу и чату.
 *
 * Связи с остальным приложением - только через композер и стор:
 * - лист уходит обычным image payload сообщения (хуки `attachNotebook` у
 *   композера), но композер не очищает текст/вложения/штрихи до принятия;
 * - принятие сообщает контроллер чата (`routed` нового хода или
 *   delivery+queue во время работы, точно по этому сообщению): тогда
 *   снимается ровно отправленное и только если с тех пор не изменилось -
 *   поздние правки текста, штрихов и вложений переживают отправку;
 * - отказ или неопределённый исход ничего не стирают: всё остаётся для
 *   повторной отправки;
 * - черновик (текст + штрихи) пишется в IndexedDB по scope = пользователь и
 *   contextId = чат; обычные вложения лотка после перезагрузки не
 *   обещаются и не восстанавливаются.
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

export function createNotebookPanel({
  container,
  openButton = null,
  store,
  composer,
  createInk = createInkNotebook,
  createDraftStore = createNotebookDraftStore,
  debounceMs = 250,
}) {
  // -- DOM: миниатюра свёрнутого листа и раскрытая панель -------------------
  const thumbImg = h("img.notebook__thumbImg", { alt: "Notebook sheet" });
  const thumbButton = h(
    "button.notebook__thumb",
    { type: "button", title: "Open notebook", "aria-label": "Open notebook" },
    thumbImg,
    h("span.notebook__thumbLabel", { text: "Notebook" }),
  );
  const removeButton = h(
    "button.iconBtn.notebook__remove",
    { type: "button", title: "Remove notebook sheet", "aria-label": "Remove notebook sheet" },
    icon(ICONS.close, { size: 14 }),
  );
  const sheetRow = h("div.notebook__sheet", { hidden: true }, thumbButton, removeButton);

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
  // Кнопка полноэкранного режима: одна на вход и выход, в активном режиме
  // показывает уголки внутрь и "Exit fullscreen notebook" (см. syncFullscreenButton).
  const fullscreenButton = h(
    "button.iconBtn.notebook__fullscreen",
    { type: "button", title: "Fullscreen notebook", "aria-label": "Fullscreen notebook", "aria-pressed": "false" },
    icon(ICONS.fullscreen, { size: 18 }),
  );
  const doneButton = h("button.btn.btn--primary.btn--xs.notebook__done", { type: "button" }, "Done");
  const toolbar = h(
    "div.notebook__toolbar",
    { role: "toolbar", "aria-label": "Notebook tools" },
    toolButton("pen", "Pen", "pen"),
    toolButton("eraser", "Eraser (part of a stroke)", "eraser"),
    toolButton("strokeEraser", "Eraser (whole stroke)", "strokeEraser"),
    toolButton("hand", "Hand (scroll the sheet)", "hand"),
    widthControl,
    undoButton,
    redoButton,
    fullscreenButton,
    h("span.notebook__spacer", {}),
    doneButton,
  );
  const panelEl = h("section.notebook__panel", { hidden: true, "aria-label": "Notebook" }, toolbar, scrollArea);
  container.replaceChildren(sheetRow, panelEl);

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

  // -- Миниатюра и кнопки истории ---------------------------------------------
  function syncHistoryButtons() {
    undoButton.disabled = !canUndo;
    redoButton.disabled = !canRedo;
  }

  function updateThumb() {
    sheetRow.hidden = !(strokeCount > 0) || openState;
    if (strokeCount > 0 && ink) {
      const url = ink.toImage({ maxSide: 256 });
      if (url) {
        thumbImg.src = url;
        thumbImg.setAttribute("src", url);
      }
    }
  }

  // -- Черновик: снимок, сохранение, загрузка ----------------------------------
  const snapshot = () => ({ text: composer.value ?? "", strokes: ink ? ink.getStrokes() : [] });
  const isEmpty = (snap) => !snap.text.trim() && snap.strokes.length === 0;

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
    known.set(ctx, clone({ text: snap.text, strokes: snap.strokes }));
    void store0.save(ctx, clone({ text: snap.text, strokes: snap.strokes }));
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

  function clearPanel() {
    applying = true;
    try {
      ink?.setStrokes([]);
      if (composer.clearValue) composer.clearValue();
      else composer.setValue?.("");
    } finally {
      applying = false;
    }
    strokeCount = 0;
    canUndo = false;
    canRedo = false;
    syncHistoryButtons();
    updateThumb();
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
        if (keepCurrent) scheduleSave();
        return;
      }
      applying = true;
      try {
        ink?.setStrokes(draft.strokes ?? []);
        if (composer.replaceValue) composer.replaceValue(draft.text ?? "");
        else composer.setValue?.(draft.text ?? "");
      } finally {
        applying = false;
      }
      strokeCount = ink ? ink.getStrokes().length : (draft.strokes?.length ?? 0);
      canUndo = false;
      canRedo = false;
      syncHistoryButtons();
      known.set(ctx, clone({ text: draft.text ?? "", strokes: draft.strokes ?? [] }));
      updateThumb();
      composer.refresh?.();
    }).catch((error) => console.warn("Notebook draft load failed", error));
  }

  // Переходы контекста/владельца: сначала сохранить уходящий снимок в его
  // контекст и scope, только потом менять экран.
  function onScopeOrContext() {
    // Смена чата или владельца: полноэкранный режим не переживает переход,
    // панель остаётся обычной (черновик уходящего контекста пишется ниже).
    leaveFullscreen();
    const state = store.get();
    const newScope = scopeOf(state.user);
    const newCtx = state.contextId ?? null;
    if (newScope !== scope) {
      const snap = snapshot();
      // Только из безымянного RAM-only режима (scope ещё не узнали): экран
      // уже названного владельца новому владельцу ни в коем случае не отдаём.
      const sameCtx = scope === null && Boolean(currentCtx) && currentCtx === newCtx;
      if (currentCtx) persist(currentCtx, drafts, snap);
      if (saveTimer) { clearTimeout(saveTimer); saveTimer = null; }
      scope = newScope;
      drafts = makeDrafts(scope);
      known.clear();
      loadSeq += 1;
      currentCtx = newCtx;
      // Тот же чат, а экран не пуст (scope узнали уже после ввода, стор был
      // RAM-only): снимок уже записан в старый стор - сразу пишем его в новый
      // и экран не трогаем, иначе правки до загрузки аккаунта потерялись бы.
      if (sameCtx && !isEmpty(snap)) {
        known.set(newCtx, clone({ text: snap.text, strokes: snap.strokes }));
        void drafts.save(newCtx, clone({ text: snap.text, strokes: snap.strokes }));
        if (pendingSend && pendingSend.drafts !== drafts) pendingSend.drafts = drafts;
        return;
      }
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

  // -- Отправка: хук композера --------------------------------------------------
  function acceptPending(info) {
    const pending = pendingSend;
    pendingSend = null;
    if (!pending) return;
    const ctx = info?.contextId ?? pending.contextId;
    // Контекст так и не появился: исход неопределён, ничего не стираем.
    if (!ctx) return;
    const sameStrokes = (a, b) => JSON.stringify(a) === JSON.stringify(b);
    if (ctx === currentCtx) {
      const now = snapshot();
      const strokesSame = sameStrokes(now.strokes, pending.strokes);
      // Текст снимается, только если поле всё ещё ровно отправленное; попытка
      // очищает его первой, чтобы scheduleSave ниже не вернул старое.
      const textCleared = composer.clearTextIfMatches ? composer.clearTextIfMatches(pending.text) : false;
      composer.removeAttachments?.(pending.attachmentIds);
      if (strokesSame) {
        ink?.setStrokes([]);
        strokeCount = 0;
        canUndo = false;
        canRedo = false;
        syncHistoryButtons();
      }
      updateThumb();
      if (strokesSame && textCleared) {
        known.delete(ctx);
        void pending.drafts?.clear(ctx);
      } else {
        // Поздние правки во время отправки: это уже другой черновик.
        scheduleSave();
      }
    } else {
      // Контекст уже ушёл с экрана: сверяемся с его последним снимком.
      // Совпал - хранилище можно очистить; нет - там лежит более новый.
      const saved = known.get(ctx);
      if (saved && saved.text === pending.text && sameStrokes(saved.strokes, pending.strokes)) {
        known.delete(ctx);
        void pending.drafts?.clear(ctx);
      }
    }
    composer.refresh?.();
  }

  /**
   * Отказ или неопределённый исход отправки. Для листа и вложений всё уже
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
      && (pending.text.trim() || pending.strokes.length > 0)) {
      applying = true;
      try {
        ink?.setStrokes(clone(pending.strokes));
        if (composer.replaceValue) composer.replaceValue(pending.text);
        else composer.setValue?.(pending.text);
      } finally {
        applying = false;
      }
      strokeCount = ink ? ink.getStrokes().length : pending.strokes.length;
      canUndo = false;
      canRedo = false;
      syncHistoryButtons();
      updateThumb();
      known.set(ctx, clone({ text: pending.text, strokes: pending.strokes }));
      scheduleSave();
    }
    composer.refresh?.();
  }

  const hooks = {
    /** Есть ли лист (штрихи): композер тогда показывает Send и добавляет картинку. */
    hasSheet: () => strokeCount > 0,
    /** Лист штатным JPEG data URL целиком для отправки, или null, если пусто. */
    sheetImage: () => (ink ? ink.toImage() : null),
    /**
     * Зафиксировать отправку: вернуть колбэки принятия контроллеру чата.
     * Снапшот штрихов и экземпляр стора берутся здесь, чтобы принятие чистило
     * именно отправленное и именно в том scope, где оно было сохранено.
     */
    beginSend(snap = {}) {
      pendingSend = {
        contextId: store.get().contextId ?? null,
        drafts,
        text: snap.text ?? composer.value ?? "",
        strokes: clone(ink ? ink.getStrokes() : []),
        attachmentIds: [...(snap.attachmentIds ?? [])],
        immediateClear: Boolean(snap.immediateClear),
      };
      return {
        onAccepted: (info) => acceptPending(info),
        onRefused: (info) => refusePending(info),
      };
    },
  };

  // -- Инструменты, панель, слушатели -------------------------------------------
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

  // Покинуть полноэкранный режим любым путём: кнопка, Done (closePanel),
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

  function openPanel() {
    if (openState) return;
    openState = true;
    panelEl.hidden = false;
    updateThumb();
    ink?.refresh?.();
    toolButtons.get(tool)?.focus?.();
  }

  function closePanel() {
    if (!openState) return;
    // Сначала выйти из fullscreen, потом прятать панель: скрытый
    // fullscreen-элемент браузер всё равно выбросит из режима, но запрос
    // выхода должен уйти, пока элемент ещё виден.
    leaveFullscreen();
    openState = false;
    panelEl.hidden = true;
    updateThumb();
    composer.focus?.();
  }

  // input — движение ползунка, change — его отпускание в части браузеров;
  // обработчик один и идемпотентный, двойной вызов ничего не меняет.
  widthSlider.addEventListener("input", onWidthInput);
  widthSlider.addEventListener("change", onWidthInput);
  undoButton.addEventListener("click", () => ink?.undo());
  redoButton.addEventListener("click", () => ink?.redo());
  // Клик — пользовательский жест, из него вход в Fullscreen API разрешён.
  fullscreenButton.addEventListener("click", toggleFullscreen);
  doneButton.addEventListener("click", closePanel);
  thumbButton.addEventListener("click", openPanel);
  removeButton.addEventListener("click", () => {
    ink?.setStrokes([]);
    strokeCount = 0;
    canUndo = false;
    canRedo = false;
    syncHistoryButtons();
    updateThumb();
    noteEdit();
    composer.refresh?.();
  });
  panelEl.addEventListener("keydown", (event) => {
    if (event.key !== "Escape") return;
    // В CSS-полноэкранном режиме Escape сначала выходит из режима, панель
    // остаётся открытой, как после системного выхода из API-режима. В
    // API-режиме клавишу поглощает браузер и отвечает fullscreenchange;
    // если же событие дошло до нас, closePanel сам выйдет из режима.
    if (fsMode === "css") leaveFullscreen();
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
        updateThumb();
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
  // чтобы движок знал её ещё до первого переключения на ластик.
  ink?.setEraserWidth?.(eraserWidth);
  syncHistoryButtons();

  composer.onTextChange?.(() => noteEdit());
  store.watch(["contextId", "user"], onScopeOrContext);
  // Уход со страницы: успеть записать накопленный (дебаунсированный) снимок.
  if (typeof globalThis.addEventListener === "function") {
    globalThis.addEventListener("pagehide", () => {
      if (saveTimer) { clearTimeout(saveTimer); saveTimer = null; }
      if (currentCtx) persist(currentCtx, drafts, snapshot());
    });
  }
  // Системные входы/выходы Fullscreen API (Escape, браузерный UI, жест):
  // без этого слушателя кнопка показывала бы устаревшее состояние.
  if (typeof document !== "undefined" && typeof document.addEventListener === "function") {
    document.addEventListener("fullscreenchange", onFullscreenChange);
  }

  composer.attachNotebook?.(hooks);

  return {
    hooks,
    open: openPanel,
    close: closePanel,
    get isOpen() { return openState; },
    snapshot,
    elements: { panelEl, sheetRow, thumbImg, canvas, scrollArea, toolbar, widthControl, widthSlider, widthValue, fullscreenButton },
  };
}
