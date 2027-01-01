/**
 * Переход из поиска к конкретному сообщению: openConversation(id, {messageId}),
 * прокрутка/фокус/подсветка через transcript и понятное уведомление, если
 * сообщения в ветке уже нет (компакт, удаление, другая ветка).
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
globalThis.window ??= { addEventListener: () => {}, removeEventListener: () => {} };
globalThis.requestAnimationFrame = (fn) => {
  const handle = setTimeout(() => fn(Date.now()), 1);
  handle.unref?.();
  return handle;
};
globalThis.cancelAnimationFrame = (handle) => clearTimeout(handle);

const { api } = await import("../apps/web_chat/js/net/api.js");
const { createStore } = await import("../apps/web_chat/js/lib/store.js");
const { ChatController } = await import("../apps/web_chat/js/chat.js");
const { createTranscript } = await import("../apps/web_chat/js/ui/transcript.js");

const el = (tag) => document.createElement(tag);
const tick = () => new Promise((resolve) => setImmediate(resolve));

const payloadFor = (id, messages = []) => ({
  id,
  root: id,
  messages,
  metadata: {},
  pending: [],
  active_turn: null,
});

function fakeTranscript({ found = true } = {}) {
  const state = { rendered: [], focused: [] };
  return {
    state,
    render(messages) { state.rendered.push(messages); },
    setLoading() {},
    clear() { state.rendered.push(null); },
    resumable: () => false,
    byMessageId: (messageId) => (found ? { messageId } : null),
    focusMessage(messageId) {
      state.focused.push(messageId);
      return found;
    },
  };
}

test("openConversation(id, { messageId }) передаёт переход в транскрипт", async () => {
  const originalGet = api.getConversation;
  const originalPlan = api.conversationPlan;
  const originalTarget = api.executionTarget;
  api.getConversation = async (id) => payloadFor(id, [{ id: "m1", role: "user", content: "hi" }]);
  api.conversationPlan = async () => ({ tasks: [] });
  api.executionTarget = async () => ({ target: "cloud", workdir: "", devices: [] });
  try {
    const store = createStore({ contextId: null, systems: [], conversations: [] });
    const transcript = fakeTranscript();
    const chat = new ChatController({ store, transcript, onConversationsChanged: async () => {} });
    await chat.openConversation("c1", { messageId: "m1" });
    assert.equal(store.get().contextId, "c1");
    assert.deepEqual(transcript.state.focused, ["m1"]);
    assert.equal(transcript.state.rendered.length, 1);

    // Старая сигнатура (intent числом + opts) продолжает работать.
    await chat.openConversation("c2", 7, { keepSelection: true });
    assert.equal(store.get().contextId, "c2");
    assert.deepEqual(transcript.state.focused, ["m1"], "без messageId фокуса нет");
  } finally {
    api.getConversation = originalGet;
    api.conversationPlan = originalPlan;
    api.executionTarget = originalTarget;
  }
});

test("отсутствующее сообщение: чат открыт, показано понятное уведомление", async () => {
  const originalGet = api.getConversation;
  const originalPlan = api.conversationPlan;
  const originalTarget = api.executionTarget;
  const originalSetTimeout = globalThis.setTimeout;
  // Тост живёт несколько секунд; в тесте не держим им процесс.
  globalThis.setTimeout = (fn, ms, ...args) => {
    const timer = originalSetTimeout(fn, ms, ...args);
    timer.unref?.();
    return timer;
  };
  api.getConversation = async (id) => payloadFor(id, [{ id: "m1", role: "user", content: "hi" }]);
  api.conversationPlan = async () => ({ tasks: [] });
  api.executionTarget = async () => ({ target: "cloud", workdir: "", devices: [] });
  try {
    document.body.replaceChildren();
    const store = createStore({ contextId: null, systems: [], conversations: [] });
    const transcript = fakeTranscript({ found: false });
    const chat = new ChatController({ store, transcript, onConversationsChanged: async () => {} });
    await chat.openConversation("c1", { messageId: "gone" });
    await tick();
    assert.equal(store.get().contextId, "c1", "чат всё равно открывается");
    assert.equal(transcript.state.rendered.length, 1, "транскрипт не пустой");
    assert.deepEqual(transcript.state.focused, ["gone"]);
    const toast = document.body.find("toast__text");
    assert.ok(toast, "уведомление показано");
    assert.match(toast.textContent, /no longer in this chat/);
  } finally {
    globalThis.setTimeout = originalSetTimeout;
    api.getConversation = originalGet;
    api.conversationPlan = originalPlan;
    api.executionTarget = originalTarget;
  }
});

test("transcript.focusMessage фокусирует и подсвечивает сообщение, отсутствие возвращает false", async () => {
  const container = el("div");
  const emptyState = el("div");
  const jumpButton = el("button");
  const transcript = createTranscript({ container, emptyState, jumpButton });
  transcript.render([
    { id: "m1", role: "user", content: "первое" },
    { id: "m2", role: "assistant", content: "второе" },
  ], { reveal: true });

  const handle = transcript.byMessageId("m2");
  assert.ok(handle);
  assert.equal(transcript.focusMessage("missing"), false);

  const ok = transcript.focusMessage("m2", { flash: true });
  assert.equal(ok, true);
  assert.equal(handle.el.getAttribute("tabindex"), "-1");
  assert.equal(document.activeElement, handle.el, "фокус на найденном сообщении");
  assert.ok(handle.el.classList.contains("is-flash"), "сообщение подсвечено");
  assert.equal(transcript.isFollowing(), false, "автоследование вниз уступает переходу");
});
