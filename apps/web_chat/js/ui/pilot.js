/**
 * Пилот: знакомство с интерфейсом и быстрые оценки ответов.
 *
 * Пять слайдов с SVG-иллюстрациями открываются один раз (после
 * `window` события `grid:profile-ready`), повтор — из меню More. Оценки
 * «+»/«−» уходят в /api/pilot/rating без отчётов; админу доступна сводка
 * /api/pilot/summary. Стили подключаются динамически, index.html не правится.
 */

import { h, icon } from "../lib/dom.js";
import { ICONS } from "./icons.js";

const CSS_HREF = "/static/styles/pilot.css";
const SEEN_EVENT = "grid:profile-ready";

/** Пять тем знакомства; id совпадают с web_chat.pilot.SLIDES. */
const SLIDES = [
  {
    id: "projects",
    title: "Проекты и инструкции",
    summary: "Проект собирает чаты, файлы и своё пространство. Инструкции проекта — общий контекст для всех его чатов.",
    art: `
      <svg viewBox="0 0 560 260" role="img" aria-label="Проекты и инструкции">
        <defs>
          <linearGradient id="plg1" x1="0" y1="0" x2="1" y2="1">
            <stop offset="0" stop-color="#8b8cff"/><stop offset="1" stop-color="#c084fc"/>
          </linearGradient>
        </defs>
        <rect x="18" y="18" width="524" height="224" rx="18" fill="var(--bg-2)" stroke="var(--line)"/>
        <rect x="44" y="42" width="150" height="176" rx="12" fill="var(--bg-1)" stroke="var(--line)"/>
        <rect x="58" y="58" width="56" height="8" rx="4" fill="url(#plg1)"/>
        <rect x="58" y="82" width="104" height="10" rx="5" fill="var(--bg-3)"/>
        <rect x="58" y="104" width="88" height="10" rx="5" fill="var(--bg-3)"/>
        <rect x="58" y="126" width="96" height="10" rx="5" fill="var(--bg-3)"/>
        <rect x="58" y="164" width="72" height="26" rx="8" fill="var(--accent-soft)" stroke="var(--accent-line)"/>
        <rect x="218" y="42" width="300" height="82" rx="12" fill="var(--bg-1)" stroke="var(--line)"/>
        <circle cx="244" cy="70" r="11" fill="var(--accent-soft)" stroke="var(--accent-line)"/>
        <rect x="268" y="60" width="120" height="9" rx="4" fill="var(--text-2)" opacity=".5"/>
        <rect x="268" y="80" width="212" height="8" rx="4" fill="var(--bg-3)"/>
        <rect x="268" y="98" width="170" height="8" rx="4" fill="var(--bg-3)"/>
        <rect x="218" y="140" width="142" height="78" rx="12" fill="var(--bg-1)" stroke="var(--line)"/>
        <rect x="236" y="160" width="80" height="8" rx="4" fill="var(--bg-3)"/>
        <rect x="236" y="180" width="104" height="8" rx="4" fill="var(--bg-3)"/>
        <rect x="376" y="140" width="142" height="78" rx="12" fill="var(--bg-1)" stroke="var(--accent-line)"/>
        <path d="M396 178l12 12 24-26" fill="none" stroke="var(--ok)" stroke-width="5" stroke-linecap="round" stroke-linejoin="round"/>
        <rect x="446" y="164" width="52" height="8" rx="4" fill="var(--bg-3)"/>
        <rect x="446" y="182" width="38" height="8" rx="4" fill="var(--bg-3)"/>
      </svg>`,
  },
  {
    id: "systems",
    title: "Системы и субагенты",
    summary: "Системы задают набор инструментов и агентов. Субагенты получают отдельную роль и возвращают результат в текущий чат.",
    art: `
      <svg viewBox="0 0 560 260" role="img" aria-label="Системы и субагенты">
        <defs>
          <linearGradient id="plg2" x1="0" y1="0" x2="1" y2="1">
            <stop offset="0" stop-color="#35c3d6"/><stop offset="1" stop-color="#8b8cff"/>
          </linearGradient>
        </defs>
        <rect x="18" y="18" width="524" height="224" rx="18" fill="var(--bg-2)" stroke="var(--line)"/>
        <rect x="40" y="96" width="128" height="68" rx="14" fill="var(--bg-1)" stroke="url(#plg2)" stroke-width="2"/>
        <circle cx="70" cy="130" r="12" fill="var(--accent-soft)" stroke="var(--accent-line)"/>
        <rect x="92" y="120" width="58" height="8" rx="4" fill="var(--text-2)" opacity=".55"/>
        <rect x="92" y="138" width="42" height="7" rx="3.5" fill="var(--bg-3)"/>
        <path d="M168 130h54" fill="none" stroke="var(--accent-line)" stroke-width="3" stroke-dasharray="6 6"/>
        <path d="M222 130l-8-7v14z" fill="var(--accent)"/>
        <rect x="232" y="38" width="136" height="54" rx="12" fill="var(--bg-1)" stroke="var(--line)"/>
        <circle cx="258" cy="65" r="9" fill="var(--tool-agent)"/>
        <rect x="278" y="55" width="72" height="7" rx="3.5" fill="var(--bg-3)"/>
        <rect x="278" y="70" width="52" height="7" rx="3.5" fill="var(--bg-3)"/>
        <rect x="232" y="108" width="136" height="54" rx="12" fill="var(--bg-1)" stroke="var(--line)"/>
        <circle cx="258" cy="135" r="9" fill="var(--tool-search)"/>
        <rect x="278" y="125" width="72" height="7" rx="3.5" fill="var(--bg-3)"/>
        <rect x="278" y="140" width="46" height="7" rx="3.5" fill="var(--bg-3)"/>
        <rect x="232" y="178" width="136" height="54" rx="12" fill="var(--bg-1)" stroke="var(--line)"/>
        <circle cx="258" cy="205" r="9" fill="var(--tool-shell)"/>
        <rect x="278" y="195" width="72" height="7" rx="3.5" fill="var(--bg-3)"/>
        <rect x="278" y="210" width="60" height="7" rx="3.5" fill="var(--bg-3)"/>
        <path d="M368 65h34v140h-34M368 135h22" fill="none" stroke="var(--accent-line)" stroke-width="3"/>
        <rect x="418" y="94" width="104" height="82" rx="14" fill="var(--bg-1)" stroke="var(--ok)"/>
        <path d="M444 132l12 12 24-26" fill="none" stroke="var(--ok)" stroke-width="5" stroke-linecap="round" stroke-linejoin="round"/>
        <rect x="434" y="160" width="72" height="7" rx="3.5" fill="var(--bg-3)"/>
      </svg>`,
  },
  {
    id: "paths",
    title: "/workspace · /user · /project",
    summary: "Рабочая папка чата — /workspace. Ваши файлы — /user, файлы проекта — /project; агент видит их как папки.",
    art: `
      <svg viewBox="0 0 560 260" role="img" aria-label="Папки workspace, user и project">
        <defs>
          <linearGradient id="plg3" x1="0" y1="0" x2="1" y2="1">
            <stop offset="0" stop-color="#f0b13d"/><stop offset="1" stop-color="#ff7d7d"/>
          </linearGradient>
        </defs>
        <rect x="18" y="18" width="524" height="224" rx="18" fill="var(--bg-2)" stroke="var(--line)"/>
        <path d="M70 70a10 10 0 0 1 10-10h34l14 16h48a10 10 0 0 1 10 10v84a10 10 0 0 1-10 10H80a10 10 0 0 1-10-10z" fill="var(--bg-1)" stroke="url(#plg3)" stroke-width="2"/>
        <rect x="92" y="112" width="84" height="9" rx="4.5" fill="var(--text-2)" opacity=".6"/>
        <rect x="92" y="132" width="64" height="8" rx="4" fill="var(--bg-3)"/>
        <text x="92" y="172" fill="var(--text-2)" font-size="14" font-family="monospace">/workspace</text>
        <path d="M214 130h44m0 0l-10-9m10 9l-10 9" fill="none" stroke="var(--accent-line)" stroke-width="3" stroke-linecap="round"/>
        <path d="M280 42a10 10 0 0 1 10-10h38l12 14h82a10 10 0 0 1 10 10v66a10 10 0 0 1-10 10H290a10 10 0 0 1-10-10z" fill="var(--bg-1)" stroke="var(--line)"/>
        <text x="304" y="104" fill="var(--text-2)" font-size="14" font-family="monospace">/user</text>
        <rect x="420" y="68" width="58" height="8" rx="4" fill="var(--bg-3)"/>
        <path d="M280 154a10 10 0 0 1 10-10h38l12 14h82a10 10 0 0 1 10 10v40a10 10 0 0 1-10 10H290a10 10 0 0 1-10-10z" fill="var(--bg-1)" stroke="var(--accent-line)"/>
        <text x="304" y="198" fill="var(--text-2)" font-size="14" font-family="monospace">/project</text>
        <rect x="444" y="176" width="34" height="8" rx="4" fill="var(--bg-3)"/>
      </svg>`,
  },
  {
    id: "nodes",
    title: "Ноды",
    summary: "Ноды — это браузеры и компьютеры, на которых агент может работать. Подключённые устройства видны в разделе Devices.",
    art: `
      <svg viewBox="0 0 560 260" role="img" aria-label="Ноды и устройства">
        <defs>
          <linearGradient id="plg4" x1="0" y1="0" x2="1" y2="1">
            <stop offset="0" stop-color="#43cf95"/><stop offset="1" stop-color="#35c3d6"/>
          </linearGradient>
        </defs>
        <rect x="18" y="18" width="524" height="224" rx="18" fill="var(--bg-2)" stroke="var(--line)"/>
        <circle cx="280" cy="130" r="46" fill="var(--bg-1)" stroke="url(#plg4)" stroke-width="2.5"/>
        <circle cx="280" cy="130" r="17" fill="var(--accent-soft)" stroke="var(--accent-line)"/>
        <path d="M280 130L160 76M280 130l120-54M280 130L150 190M280 130l130 60" fill="none" stroke="var(--accent-line)" stroke-width="2.5" stroke-dasharray="5 7"/>
        <rect x="74" y="44" width="116" height="68" rx="12" fill="var(--bg-1)" stroke="var(--line)"/>
        <rect x="90" y="60" width="84" height="36" rx="6" fill="var(--bg-3)"/>
        <circle cx="104" cy="98" r="3" fill="var(--ok)"/>
        <rect x="112" y="94" width="46" height="7" rx="3.5" fill="var(--bg-3)"/>
        <rect x="370" y="44" width="116" height="68" rx="12" fill="var(--bg-1)" stroke="var(--line)"/>
        <rect x="386" y="60" width="84" height="36" rx="6" fill="var(--bg-3)"/>
        <circle cx="400" cy="98" r="3" fill="var(--ok)"/>
        <rect x="408" y="94" width="46" height="7" rx="3.5" fill="var(--bg-3)"/>
        <rect x="64" y="160" width="116" height="66" rx="12" fill="var(--bg-1)" stroke="var(--line)"/>
        <rect x="80" y="176" width="84" height="32" rx="6" fill="var(--bg-3)"/>
        <circle cx="94" cy="212" r="3" fill="var(--accent)"/>
        <rect x="102" y="208" width="46" height="7" rx="3.5" fill="var(--bg-3)"/>
        <rect x="380" y="160" width="116" height="66" rx="12" fill="var(--bg-1)" stroke="var(--line)"/>
        <rect x="396" y="176" width="84" height="32" rx="6" fill="var(--bg-3)"/>
        <circle cx="410" cy="212" r="3" fill="var(--ok)"/>
        <rect x="418" y="208" width="46" height="7" rx="3.5" fill="var(--bg-3)"/>
      </svg>`,
  },
  {
    id: "models",
    title: "Модели и размышления",
    summary: "Модель и уровень размышлений выбираются прямо в композере. Длинные рассуждения сворачиваются, ответ остаётся на виду.",
    art: `
      <svg viewBox="0 0 560 260" role="img" aria-label="Модели и размышления в композере">
        <defs>
          <linearGradient id="plg5" x1="0" y1="0" x2="1" y2="1">
            <stop offset="0" stop-color="#c084fc"/><stop offset="1" stop-color="#8b8cff"/>
          </linearGradient>
        </defs>
        <rect x="18" y="18" width="524" height="224" rx="18" fill="var(--bg-2)" stroke="var(--line)"/>
        <rect x="44" y="44" width="472" height="86" rx="14" fill="var(--bg-1)" stroke="var(--line)"/>
        <path d="M68 68l10 12-10 12" fill="none" stroke="var(--accent)" stroke-width="3" stroke-linecap="round" stroke-linejoin="round"/>
        <rect x="96" y="62" width="180" height="8" rx="4" fill="var(--text-2)" opacity=".55"/>
        <rect x="96" y="82" width="330" height="7" rx="3.5" fill="var(--bg-3)"/>
        <rect x="96" y="100" width="260" height="7" rx="3.5" fill="var(--bg-3)"/>
        <rect x="44" y="150" width="472" height="66" rx="14" fill="var(--bg-1)" stroke="url(#plg5)" stroke-width="1.5"/>
        <rect x="64" y="168" width="122" height="30" rx="9" fill="var(--accent-soft)" stroke="var(--accent-line)"/>
        <circle cx="82" cy="183" r="5" fill="var(--accent)"/>
        <rect x="94" y="178" width="72" height="8" rx="4" fill="var(--text-2)" opacity=".6"/>
        <rect x="198" y="168" width="96" height="30" rx="9" fill="var(--bg-3)" stroke="var(--line)"/>
        <path d="M216 180l8 6 8-6M232 186l8 6 8-6" fill="none" stroke="var(--warn)" stroke-width="2.5" stroke-linecap="round"/>
        <rect x="374" y="166" width="122" height="34" rx="10" fill="url(#plg5)"/>
        <path d="M392 183h84M454 176l22 7-22 7" fill="none" stroke="#0a0d1c" stroke-width="3.5" stroke-linecap="round" stroke-linejoin="round"/>
      </svg>`,
  },
];

/** Найти элемент по id: в браузере и в минимальном DOM тестов. */
function byId(id) {
  if (typeof document === "undefined") return null;
  if (typeof document.getElementById === "function") return document.getElementById(id);
  const walk = (node) => {
    for (const child of node?.childNodes ?? []) {
      if (child?.id === id) return child;
      const found = walk(child);
      if (found) return found;
    }
    return null;
  };
  return walk(document.body);
}

function clickMore() {
  const more = byId("rail-more");
  if (typeof more?.click === "function") more.click();
}

let cssInjected = false;
function injectCss() {
  if (cssInjected || typeof document === "undefined" || !document.head) return;
  cssInjected = true;
  if (document.querySelector?.('link[data-pilot-css="1"]')) return;
  const link = document.createElement("link");
  link.rel = "stylesheet";
  link.href = CSS_HREF;
  link.dataset.pilotCss = "1";
  document.head.append(link);
}

async function requestJson(url, options = {}) {
  const response = await fetch(url, {
    cache: "no-store",
    headers: { Accept: "application/json", ...(options.body ? { "Content-Type": "application/json" } : {}), ...(options.headers || {}) },
    ...options,
  });
  const payload = await response.json().catch(() => null);
  if (!response.ok) {
    const detail = payload?.detail || payload?.reason || `Request failed (${response.status})`;
    const error = new Error(typeof detail === "string" ? detail : JSON.stringify(detail));
    error.status = response.status;
    throw error;
  }
  return payload;
}

/** Состояние знакомства и список слайдов. */
export function loadPilot() {
  return requestJson("/api/pilot");
}

/** Отметить знакомство пройденным. */
export function markPilotSeen() {
  return requestJson("/api/pilot/seen", { method: "POST" });
}

/** Учесть показ знакомства (первый запуск или повтор из More). */
export function markTourOpened() {
  return requestJson("/api/pilot/tour/opened", { method: "POST" });
}

/** Оценки текущего чата: {message_id: 1|-1}. */
export function loadRatings(contextId) {
  if (!contextId) return Promise.resolve({});
  return requestJson(`/api/pilot/ratings?context_id=${encodeURIComponent(contextId)}`).then((body) => body.ratings || {});
}

/** Поставить, переключить или снять оценку ответа (без отчётов). */
export function saveRating(contextId, messageId, value) {
  return requestJson("/api/pilot/rating", {
    method: "POST",
    body: JSON.stringify({ contextId, messageId, value }),
  });
}

/** Админская сводка пилота. */
export function loadPilotSummary(recent = 30) {
  return requestJson(`/api/pilot/summary?recent=${encodeURIComponent(recent)}`);
}

function slideView(slide, index, total) {
  return h("div.pilotSlide", { dataset: { slideId: slide.id } },
    h("div.pilotArt", { html: slide.art || "" }),
    h("span.pilotStep", { text: `${index + 1} / ${total}` }),
    h("h2.pilotTitle", { text: slide.title }),
    h("p.pilotText", { text: slide.summary }),
  );
}

export function createPilot({ getContextId = () => null, getAdmin = () => false, onSeen = null } = {}) {
  injectCss();
  const state = {
    seen: null,
    admin: false,
    slides: SLIDES.map(({ id, title, summary }) => ({ id, title, summary })),
    index: 0,
    overlay: null,
    dialog: null,
    body: null,
    dots: null,
    prev: null,
    next: null,
    done: null,
    summaryButton: null,
    auto: false,
    shown: false,
    ready: false,
    summaryMode: false,
  };

  function ensureOverlay() {
    if (state.overlay || typeof document === "undefined" || !document.body) return state.overlay;
    injectCss();
    const dialog = h("div.pilotDialog", { role: "dialog", "aria-modal": "true", "aria-labelledby": "pilot-title" });
    const overlay = h("div.pilotOverlay", { hidden: true }, dialog);
    overlay.addEventListener("click", (event) => {
      if (event.target === overlay) finish();
    });
    if (typeof document.addEventListener === "function") {
      document.addEventListener("keydown", (event) => {
        if (overlay.hidden) return;
        if (event.key === "Escape") { event.preventDefault(); finish(); }
        else if (!state.summaryMode && event.key === "ArrowRight") { event.preventDefault(); go(1); }
        else if (!state.summaryMode && event.key === "ArrowLeft") { event.preventDefault(); go(-1); }
      });
    }
    document.body.append(overlay);
    state.overlay = overlay;
    state.dialog = dialog;
    return overlay;
  }

  function close() {
    if (state.overlay) state.overlay.hidden = true;
    state.summaryMode = false;
  }

  async function finish() {
    const wasTour = !state.summaryMode;
    close();
    if (wasTour && state.auto) {
      state.seen = true;
      onSeen?.(true);
      try { await markPilotSeen(); } catch { /* останется спросить в следующий раз */ }
    }
  }

  function artFor(slide) {
    return SLIDES.find((item) => item.id === slide.id)?.art || SLIDES[state.index % SLIDES.length].art;
  }

  function renderTour() {
    const overlay = ensureOverlay();
    if (!overlay) return;
    state.summaryMode = false;
    const total = state.slides.length;
    state.index = Math.max(0, Math.min(state.index, total - 1));
    const slide = state.slides[state.index];
    const view = slideView({ ...slide, art: artFor(slide) }, state.index, total);
    state.dots = h("div.pilotDots", { role: "tablist", "aria-label": "Слайды знакомства" },
      ...state.slides.map((item, position) => h("button.pilotDot", {
        type: "button",
        role: "tab",
        "aria-label": `Слайд ${position + 1}: ${item.title}`,
        "aria-selected": String(position === state.index),
        dataset: { active: String(position === state.index) },
        on: { click: () => { state.index = position; renderTour(); } },
      })),
    );
    state.prev = h("button.btn.btn--ghost.pilotPrev", {
      type: "button", text: "Назад", disabled: state.index === 0, on: { click: () => go(-1) },
    });
    state.next = h("button.btn.btn--primary.pilotNext", {
      type: "button", text: state.index === total - 1 ? "Готово" : "Далее", on: { click: () => (state.index === total - 1 ? finish() : go(1)) },
    });
    state.summaryButton = state.admin
      ? h("button.btn.btn--ghost.pilotSummaryBtn", { type: "button", text: "Сводка пилота", on: { click: () => void openSummary() } })
      : null;
    state.dialog.replaceChildren(
      h("header.pilotHead", {},
        h("span.pilotBadge", { text: state.auto ? "Знакомство" : "Знакомство · повтор" }),
        h("button.iconBtn.pilotClose", { type: "button", "aria-label": "Закрыть", text: "×", on: { click: finish } }),
      ),
      state.body = h("div.pilotContent", {}, view),
      state.dots,
      h("footer.pilotFoot", {},
        state.summaryButton,
        h("div.pilotNav", {}, state.prev, state.next),
      ),
    );
  }

  function go(delta) {
    if (state.summaryMode) return;
    const next = state.index + delta;
    if (next < 0 || next >= state.slides.length) return;
    state.index = next;
    renderTour();
  }

  async function openTour({ replay = false, auto = false } = {}) {
    injectCss();
    state.auto = Boolean(auto && !replay);
    state.index = 0;
    state.shown = true;
    // Рисуем сразу локальными слайдами; свежие метаданные с сервера
    // подставляем, когда они придут, не задерживая первый кадр.
    renderTour();
    const overlay = ensureOverlay();
    if (overlay) overlay.hidden = false;
    void loadPilot().then((fresh) => {
      if (Array.isArray(fresh.slides) && fresh.slides.length && state.overlay && !state.overlay.hidden) {
        state.slides = fresh.slides;
        renderTour();
      }
    }).catch(() => { /* локальные слайды */ });
    try { await markTourOpened(); } catch { /* считаем показ */ }
  }

  async function openSummary() {
    injectCss();
    const overlay = ensureOverlay();
    if (!overlay) return;
    state.summaryMode = true;
    state.dots = null;
    state.prev = null;
    state.next = null;
    state.summaryButton = null;
    overlay.hidden = false;
    state.dialog.replaceChildren(
      h("header.pilotHead", {},
        h("span.pilotBadge", { text: "Админская сводка пилота" }),
        h("button.iconBtn.pilotClose", { type: "button", "aria-label": "Закрыть", text: "×", on: { click: close } }),
      ),
      state.body = h("div.pilotContent.pilotSummary", {}, h("p.pilotText", { text: "Загружаю сводку…" })),
    );
    try {
      const summary = await loadPilotSummary();
      const tour = summary.tour || {};
      const ratings = summary.ratings || {};
      const metric = (label, value) => h("div.pilotMetric", {}, h("span", { text: label }), h("strong", { text: String(value ?? 0) }));
      const recent = (summary.recent || []).slice(0, 8).map((row) =>
        h("li", {},
          h("span", { text: row.value === 1 ? "👍 +" : "👎 −" }),
          h("code", { text: row.message_id }),
          h("small", { text: new Date((row.updated_at || 0) * 1000).toLocaleString() }),
        ));
      state.body.replaceChildren(
        h("div.pilotMetrics", {},
          metric("Прошли знакомство", tour.seen_users),
          metric("Открытий знакомства", tour.opens),
          metric("Оценок +", ratings.up),
          metric("Оценок −", ratings.down),
        ),
        h("p.pilotText", { text: `Слайдов: ${summary.slides ?? state.slides.length}. Оценок всего: ${ratings.total ?? 0}, пользователей: ${ratings.users ?? 0}.` }),
        recent.length ? h("ul.pilotRecent", {}, ...recent) : h("p.pilotText", { text: "Оценок пока нет." }),
        h("button.btn.btn--ghost.pilotRefresh", {
          type: "button", text: "Обновить", on: { click: () => void openSummary() },
        }),
      );
    } catch (error) {
      state.body.replaceChildren(h("p.pilotText.pilotError", { text: `Сводка недоступна: ${error.message}` }));
    }
  }

  function syncMenu() {
    if (typeof document === "undefined") return;
    const menu = byId("rail-more-menu");
    if (!menu) return;
    let replay = byId("open-pilot");
    if (!replay) {
      replay = h("button.railPopover__item", {
        id: "open-pilot", type: "button",
        on: { click: () => { clickMore(); void openTour({ replay: true }); } },
      }, icon(ICONS.compose, { size: 15 }), "Знакомство с Grid");
      menu.append(replay);
    }
    let summary = byId("open-pilot-summary");
    if (!summary) {
      summary = h("button.railPopover__item", {
        id: "open-pilot-summary", type: "button",
        on: { click: () => { clickMore(); void openSummary(); } },
      }, icon(ICONS.inspect, { size: 15 }), "Сводка пилота");
      menu.append(summary);
    }
    summary.hidden = !state.admin;
  }

  function maybeAutoShow() {
    // Первый вход: слайды показываются только после того, как профили
    // подключены (событие grid:profile-ready), без таймера-заглушки.
    if (state.shown || state.seen !== false || !state.ready) return;
    state.shown = true;
    void openTour({ auto: true });
  }

  if (typeof window !== "undefined" && window.addEventListener) {
    window.addEventListener(SEEN_EVENT, () => { state.ready = true; maybeAutoShow(); });
  }

  return {
    /** Обновить состояние после bootstrap: пройдено ли и админ ли. */
    update({ seen = null, admin = false } = {}) {
      state.admin = Boolean(admin);
      if (typeof seen === "boolean") state.seen = seen;
      syncMenu();
      maybeAutoShow();
    },
    /** Точное состояние с сервера (на случай, если bootstrap устарел). */
    async refresh() {
      try {
        const fresh = await loadPilot();
        state.seen = Boolean(fresh.seen);
        state.admin = Boolean(fresh.is_admin ?? state.admin);
        if (Array.isArray(fresh.slides) && fresh.slides.length) state.slides = fresh.slides;
        syncMenu();
        maybeAutoShow();
      } catch { /* остаёмся на bootstrap-флагах */ }
    },
    openTour,
    openSummary,
    syncMenu,
  };
}
