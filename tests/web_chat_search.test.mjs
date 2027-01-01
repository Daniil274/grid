/**
 * Интерфейс поиска по чатам (web_chat/js/ui/sidebar.js + api.searchChat):
 * debounce и отмена запросов, защита от устаревших ответов, безопасная
 * подсветка без innerHTML, состояния loading/empty/error/degraded/fallback,
 * клавиатурная навигация и фильтр проектов. API — заглушка: проверяется
 * поведение UI по контракту /api/chat/search.
 */

import test from "node:test";
import assert from "node:assert/strict";

import { installFakeDom } from "./fake_dom.mjs";

installFakeDom();
document.addEventListener ??= () => {};
document.removeEventListener ??= () => {};
document.body.replaceChildren = function replaceChildren(...nodes) {
  for (const child of [...this.childNodes]) child.remove();
  this.append(...nodes);
};
// Без location сайдбар считает серверный поиск недоступным (как в старых тестах).
globalThis.location = { href: "http://chat.test/", origin: "http://chat.test", pathname: "/" };
globalThis.fetch ??= () => Promise.reject(new Error("fetch is not expected in this test"));

const { api } = await import("../apps/web_chat/js/net/api.js");
const { createStore } = await import("../apps/web_chat/js/lib/store.js");
const { createConversationList, SEARCH_DEBOUNCE_MS, SEARCH_MIN_CHARS } = await import("../apps/web_chat/js/ui/sidebar.js");

const el = (tag) => document.createElement(tag);
const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms));
const tick = () => new Promise((resolve) => setImmediate(resolve));

const deferred = () => {
  let resolve;
  let reject;
  const promise = new Promise((res, rej) => { resolve = res; reject = rej; });
  return { promise, resolve, reject };
};

const PROJECTS = [
  { id: "p1", title: "Grid", parent_id: null },
  { id: "p2", title: "Backend", parent_id: "p1" },
];

const CONVERSATIONS = [
  { id: "c1", title: "Chat one", project: "p2", updated_at: "2026-10-09T10:00:00", message_count: 2 },
  { id: "c2", title: "Backend notes", project: "p2", updated_at: "2026-10-08T10:00:00", message_count: 2 },
  { id: "c3", title: "Unfiled", project: null, updated_at: "2026-10-07T10:00:00", message_count: 2 },
];

function baseStore(extra = {}) {
  return createStore({
    conversations: CONVERSATIONS.map((conversation) => ({ ...conversation })),
    contextId: "c3",
    rootId: "c3",
    projects: PROJECTS.map((project) => ({ ...project })),
    activeProject: null,
    ...extra,
  });
}

function mount(store, hooks = {}) {
  const container = el("div");
  const searchInput = el("input");
  const opened = [];
  createConversationList({
    container,
    searchInput,
    store,
    onSelect: (contextId, options) => opened.push([contextId, options]),
    onRename: async () => {},
    onDelete: () => {},
    onMoveToProject: async () => {},
    ...hooks,
  });
  return { container, searchInput, opened };
}

const type = (searchInput, text) => {
  searchInput.value = text;
  for (const handler of searchInput.listeners.input ?? []) handler();
};

const press = (node, key) => {
  let prevented = 0;
  const event = { key, preventDefault: () => { prevented += 1; } };
  for (const handler of node.listeners.keydown ?? []) handler(event);
  return prevented;
};

const clickButton = (node) => {
  for (const handler of node.listeners.click ?? []) handler({ target: node, preventDefault() {}, stopPropagation() {} });
};

const payload = (overrides = {}) => ({
  query: "alpha",
  mode: "hybrid",
  degraded: false,
  degraded_reason: null,
  indexing: false,
  took_ms: 12,
  results: [],
  next_offset: null,
  ...overrides,
});

const resultOf = (overrides = {}) => ({
  context_id: "c1",
  root_id: "c1",
  message_id: "m1",
  role: "assistant",
  title: "Chat one",
  project_id: "p2",
  agent_key: "main",
  updated_at: "2026-10-09T10:00:00Z",
  timestamp: "2026-10-09T10:00:00Z",
  score: 0.9,
  match: "hybrid",
  snippet: { text: "alpha beta gamma", highlights: [[0, 5]] },
  truncated: false,
  ...overrides,
});

test("debounce, AbortController и защита от устаревшего ответа", async () => {
  const original = api.searchChat;
  const calls = [];
  api.searchChat = (params, options) => {
    const pending = deferred();
    calls.push({ params, options, ...pending });
    return pending.promise;
  };
  try {
    const { container, searchInput } = mount(baseStore());
    assert.ok(SEARCH_MIN_CHARS <= 2);
    type(searchInput, "alpha");
    // До debounce запрос ещё не ушёл, но состояние загрузки уже видно.
    assert.equal(calls.length, 0);
    assert.equal(container.getAttribute("aria-busy"), "true");
    assert.ok(container.find("chatSearch__status"));
    await sleep(SEARCH_DEBOUNCE_MS + 30);
    assert.equal(calls.length, 1);
    assert.equal(calls[0].params.q, "alpha");
    assert.equal(calls[0].params.limit, 20);
    assert.equal(calls[0].params.offset, 0);
    assert.ok(calls[0].options.signal instanceof AbortSignal);

    // Новый ввод отменяет предыдущий запрос и запускает свой.
    type(searchInput, "beta");
    assert.equal(calls[0].options.signal.aborted, true, "старый запрос прерывается");
    await sleep(SEARCH_DEBOUNCE_MS + 30);
    assert.equal(calls.length, 2);
    assert.equal(calls[1].params.q, "beta");

    // Свежий ответ рисуется, а опоздавший старый — нет.
    calls[1].resolve(payload({
      query: "beta",
      results: [resultOf({ message_id: "m-beta", title: "Beta chat", snippet: { text: "beta match", highlights: [[0, 4]] } })],
    }));
    await tick();
    assert.equal(container.find("chatSearch__result")?.dataset.messageId, "m-beta");

    calls[0].resolve(payload({
      query: "alpha",
      results: [resultOf({ message_id: "m-alpha", title: "Alpha chat", snippet: { text: "alpha match", highlights: [[0, 5]] } })],
    }));
    await tick();
    const results = container.findAll("chatSearch__result");
    assert.equal(results.length, 1);
    assert.equal(results[0].dataset.messageId, "m-beta", "устаревший ответ не перерисовал выдачу");
  } finally {
    api.searchChat = original;
  }
});

test("сниппет строится текстовыми узлами и mark, без HTML/XSS; клик открывает ветку и сообщение", async () => {
  const original = api.searchChat;
  api.searchChat = async () => payload({
    query: "alpha",
    results: [resultOf({
      title: "Chat <b>One</b>",
      message_id: "m1",
      snippet: {
        text: "<img src=x onerror=alert(1)> alpha <script>x</script>",
        // Второй диапазон выходит за текст и должен обрезаться, битые — отброшены.
        highlights: [[0, 4], ["x", 10], [5, 9999]],
      },
    })],
  });
  try {
    const { container, searchInput, opened } = mount(baseStore());
    type(searchInput, "alpha");
    await sleep(SEARCH_DEBOUNCE_MS + 30);
    await tick();

    const button = container.find("chatSearch__result");
    assert.ok(button);
    // Никаких созданных элементов из текста сниппета/заголовка.
    assert.equal(container.findAll("img").length, 0);
    assert.equal(container.findAll("script").length, 0);
    assert.equal(container.findAll("b").length, 0);
    assert.equal(container.find("chatSearch__chatTitle").textContent, "Chat <b>One</b>");
    const snippet = button.find("chatSearch__snippet");
    assert.equal(
      snippet.textContent,
      "<img src=x onerror=alert(1)> alpha <script>x</script>",
    );
    const marks = button.findAll("chatSearch__hit");
    assert.deepEqual(marks.map((mark) => mark.textContent), [
      "<img",
      "src=x onerror=alert(1)> alpha <script>x</script>",
    ]);

    clickButton(button);
    assert.deepEqual(opened, [["c1", { messageId: "m1" }]]);
    assert.equal(searchInput.value, "");
    // После выбора поиск сброшен, дерево проектов вернулось.
    assert.ok(container.find("railSection"));
  } finally {
    api.searchChat = original;
  }
});

test("пустая выдача, degraded_reason и indexing показывают понятные состояния", async () => {
  const original = api.searchChat;
  try {
    const { container, searchInput } = mount(baseStore());
    api.searchChat = async () => payload({ query: "zz", results: [] });
    type(searchInput, "zz");
    await sleep(SEARCH_DEBOUNCE_MS + 30);
    await tick();
    assert.ok(container.find("chatSearch__empty"));
    assert.match(container.find("chatSearch__empty").textContent, /No messages match/);

    api.searchChat = async () => payload({
      query: "alpha",
      degraded: true,
      degraded_reason: "no_model",
      indexing: true,
      results: [resultOf()],
    });
    type(searchInput, "alpha");
    await sleep(SEARCH_DEBOUNCE_MS + 30);
    await tick();
    const notes = container.findAll("chatSearch__notice");
    assert.ok(notes.some((node) => /Semantic search is unavailable/.test(node.textContent)));
    assert.ok(notes.some((node) => /index is still building/.test(node.textContent)));
    assert.equal(container.findAll("chatSearch__result").length, 1);
  } finally {
    api.searchChat = original;
  }
});

test("ошибка API показывает alert и повтор; 404 переключает на локальный fallback", async () => {
  const original = api.searchChat;
  try {
    const { container, searchInput } = mount(baseStore());
    let attempts = 0;
    api.searchChat = async () => {
      attempts += 1;
      if (attempts === 1) {
        const error = new Error("boom");
        error.status = 500;
        throw error;
      }
      return payload({ query: "alpha", results: [resultOf()] });
    };
    type(searchInput, "alpha");
    await sleep(SEARCH_DEBOUNCE_MS + 30);
    await tick();
    const errorBox = container.find("chatSearch__error");
    assert.ok(errorBox);
    assert.equal(errorBox.getAttribute("role"), "alert");
    assert.match(errorBox.textContent, /boom/);
    const retry = container.find("chatSearch__retry");
    assert.ok(retry);
    clickButton(retry);
    await tick();
    assert.equal(attempts, 2);
    assert.equal(container.findAll("chatSearch__result").length, 1);

    // Недоступный маршрут (404): безопасный локальный фильтр и пояснение.
    const notFound = new Error("Not Found");
    notFound.status = 404;
    api.searchChat = async () => { throw notFound; };
    type(searchInput, "backend");
    await sleep(SEARCH_DEBOUNCE_MS + 30);
    await tick();
    assert.ok(container.find("chatSearch__fallback"));
    assert.match(container.find("chatSearch__fallback").textContent, /unavailable/);
    assert.deepEqual(
      container.findAll("railFound__name").map((node) => node.textContent),
      ["Backend"],
    );
    assert.equal(container.findAll("chatSearch__error").length, 0);
  } finally {
    api.searchChat = original;
  }
});

test("фильтр активного проекта передаёт project_id, клавиатура ходит по результатам и Esc сбрасывает", async () => {
  const original = api.searchChat;
  const calls = [];
  api.searchChat = (params) => {
    calls.push(params);
    return Promise.resolve(payload({
      query: params.q,
      results: [
        resultOf({ message_id: "m1", snippet: { text: "first hit", highlights: [[0, 5]] } }),
        resultOf({ message_id: "m2", root_id: "c2", context_id: "c2", title: "Backend notes", snippet: { text: "second hit", highlights: [[0, 6]] } }),
      ],
    }));
  };
  try {
    const store = baseStore({ activeProject: "p1" });
    const { container, searchInput } = mount(store);
    type(searchInput, "hello");
    const scope = container.find("chatSearch__scope");
    assert.ok(scope, "фильтр проекта виден при активном проекте");
    assert.equal(scope.value, "all");
    // Переключение на активный проект сразу перезапрашивает с project_id.
    scope.value = "active";
    for (const handler of scope.listeners.change ?? []) handler({ target: scope });
    await sleep(SEARCH_DEBOUNCE_MS + 30);
    await tick();
    assert.equal(calls.at(-1).project_id, "p1");

    const results = container.findAll("chatSearch__result");
    assert.equal(results.length, 2);
    // Стрелка вниз из поля фокусирует первый результат.
    press(searchInput, "ArrowDown");
    assert.equal(document.activeElement, results[0]);
    press(results[0], "ArrowDown");
    assert.equal(document.activeElement, results[1]);
    press(results[1], "ArrowUp");
    assert.equal(document.activeElement, results[0]);
    // Esc из результата очищает поиск и возвращает фокус в поле.
    press(results[0], "Escape");
    assert.equal(searchInput.value, "");
    assert.equal(document.activeElement, searchInput);
    assert.ok(container.find("railSection"));
  } finally {
    api.searchChat = original;
  }
});
