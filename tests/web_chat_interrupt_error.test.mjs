/**
 * The final failure's cause outside the folded trace: beside "Stopped on an
 * error" and Continue, in the live stream and after a reload.
 *
 * The words come from the recorder's final step - kind "error", title
 * "Execution failed", status "error", body the redacted provider sentence
 * (web_chat/session.py recorder.fail, web_chat/trace.py) - or, live, the
 * error frame carrying the same sentence. An intermediate failed attempt
 * (warn/done, truncated earlier) is not the cause and must never be shown
 * as it. The API and the websocket are fakes: this is the UI's behaviour,
 * not the server's. The DOM is the shared fake (tests/fake_dom.mjs).
 */

import { test } from "node:test";
import assert from "node:assert/strict";

import { installFakeDom } from "./fake_dom.mjs";

installFakeDom();
document.addEventListener ??= () => {};
document.removeEventListener ??= () => {};
document.dispatchEvent ??= () => true;

const docListeners = new Map();
document.addEventListener = (type, fn) => {
  if (!docListeners.has(type)) docListeners.set(type, []);
  docListeners.get(type).push(fn);
};
const pageListeners = new Map();
globalThis.window = {
  addEventListener: (type, fn) => {
    if (!pageListeners.has(type)) pageListeners.set(type, []);
    pageListeners.get(type).push(fn);
  },
  removeEventListener: () => {},
};

// -- the socket (only the live case needs one) --------------------------------
class FakeSocket {
  static CONNECTING = 0;

  static OPEN = 1;

  static CLOSING = 2;

  static CLOSED = 3;

  static instances = [];

  constructor(url) {
    this.url = url;
    this.readyState = FakeSocket.CONNECTING;
    this.sent = [];
    this.listeners = new Map();
    FakeSocket.instances.push(this);
    queueMicrotask(() => {
      if (this.readyState !== FakeSocket.CONNECTING) return;
      this.readyState = FakeSocket.OPEN;
      this.emit("open", {});
    });
  }

  addEventListener(type, fn) {
    if (!this.listeners.has(type)) this.listeners.set(type, []);
    this.listeners.get(type).push(fn);
  }

  emit(type, event = {}) {
    for (const fn of this.listeners.get(type) ?? []) fn({ type, ...event });
  }

  send(raw) {
    this.sent.push(JSON.parse(raw));
  }

  close() {
    if (this.readyState === FakeSocket.CLOSED) return;
    this.readyState = FakeSocket.CLOSED;
    this.emit("close", {});
  }

  deliver(payload) {
    this.emit("message", { data: JSON.stringify(payload) });
  }
}

globalThis.WebSocket = FakeSocket;
globalThis.location = { protocol: "http:", host: "chat.test" };
globalThis.requestAnimationFrame = (fn) => {
  const handle = setTimeout(() => fn(Date.now()), 1);
  handle.unref?.();
  return handle;
};
globalThis.cancelAnimationFrame = (handle) => clearTimeout(handle);

const { createMessage } = await import("../apps/web_chat/js/ui/message.js");
const { createTranscript } = await import("../apps/web_chat/js/ui/transcript.js");
const { ChatController } = await import("../apps/web_chat/js/chat.js");
const { createStore } = await import("../apps/web_chat/js/lib/store.js");
const { api } = await import("../apps/web_chat/js/net/api.js");

const SUBSCRIPTION =
  "The ChatGPT user has reached their Subscription Sharing usage limit. " +
  "Ask the user to try again after their usage limit resets or use an API key instead.";
const FINAL_STEP = {
  id: "s9",
  kind: "error",
  title: "Execution failed",
  status: "error",
  subtitle: "",
  body: SUBSCRIPTION,
  detail: "",
  refs: [],
  at_ms: 10,
  duration_ms: 5,
  tone: "neutral",
};

const occurrences = (root, text) => root.textContent.split(text).length - 1;
const interruptError = (handle) => handle.el.find("msg__interruptError");

function transcript(hooks = {}) {
  const container = document.createElement("div");
  const emptyState = document.createElement("div");
  const jumpButton = document.createElement("button");
  return {
    container,
    t: createTranscript({ container, emptyState, jumpButton, onContinue: () => {}, ...hooks }),
  };
}

// -- the bubble alone -----------------------------------------------------------

test("a partial answer keeps its text and gains the cause beside Stopped on an error, once", () => {
  const message = createMessage({ role: "assistant", content: "Partial answer.", onContinue: () => {} });
  // The live order: the error frame landed first (its notice sits in the body)…
  message.setFailed(SUBSCRIPTION);
  message.setInterrupted({ reason: "error", detail: "raw detail must not win" }, { resumable: true, error: SUBSCRIPTION });

  assert.equal(message.text, "Partial answer.", "the partial answer is preserved");
  assert.equal(interruptError(message).textContent, SUBSCRIPTION);
  assert.equal(occurrences(message.el, SUBSCRIPTION), 1, "the cause is shown once, not in the box and the body");
  assert.equal(message.el.find("msg__error"), null, "the body's error notice moved into the interrupt box");
  assert.match(message.el.find("msg__interrupt").textContent, /Stopped on an error/);
  assert.notEqual(message.el.find("msg__continue"), null, "Continue stays beside the cause");
});

test("without a partial answer the cause still shows once and nothing is duplicated", () => {
  const message = createMessage({ role: "assistant", content: "", onContinue: () => {} });
  message.setFailed(SUBSCRIPTION);
  message.setInterrupted({ reason: "error" }, { resumable: true, error: SUBSCRIPTION });

  assert.equal(interruptError(message).textContent, SUBSCRIPTION);
  assert.equal(occurrences(message.el, SUBSCRIPTION), 1);
  assert.equal(message.el.find("msg__error"), null);
});

test("the tracked final step supplies the cause; an intermediate failure does not", () => {
  const message = createMessage({ role: "assistant", content: "Partial.", onContinue: () => {} });
  message.observeStep({
    id: "s3",
    kind: "error",
    title: "1 model failed before this answer",
    status: "done",
    tone: "warn",
    subtitle: "gpt-x",
    body: "- gpt-x: INTERMEDIATE refusal",
    refs: [],
    at_ms: 3,
  });
  message.setInterrupted({ reason: "error", detail: "" }, {});
  assert.equal(interruptError(message), null, "an intermediate attempt is not the final cause");

  message.observeStep(FINAL_STEP);
  message.setInterrupted({ reason: "error", detail: "" }, {});
  assert.equal(interruptError(message).textContent, SUBSCRIPTION);
  assert.equal(occurrences(message.el, SUBSCRIPTION), 1);
});

test("a user Stop is not an error: no cause is drawn for it", () => {
  const message = createMessage({ role: "assistant", content: "Partial.", onContinue: () => {} });
  message.setInterrupted({ reason: "user_stop" }, { resumable: true, error: SUBSCRIPTION });
  assert.equal(interruptError(message), null);
  assert.equal(occurrences(message.el, SUBSCRIPTION), 0, "no false error text on a plain Stop");
  assert.notEqual(message.el.find("msg__continue"), null, "Continue still resumes a stopped turn");
  assert.match(message.el.find("msg__interrupt").textContent, /Stopped/);
});

test("the cause is text, never markup", () => {
  const evil = String.fromCharCode(60) + "img src=x onerror=alert(1)" + String.fromCharCode(62);
  const message = createMessage({ role: "assistant", content: "Partial.", onContinue: () => {} });
  message.setInterrupted({ reason: "error" }, { error: evil });
  assert.equal(interruptError(message).textContent, evil);
  assert.equal(message.el.querySelectorAll("img").length, 0, "provider words never become elements");
  assert.equal(occurrences(message.el, evil), 1);
});

// -- history: a reload paints the stored message ------------------------------

test("history: the stored final step puts its body beside Stopped on an error, partial kept", () => {
  const { t } = transcript();
  t.render([
    {
      id: "m2",
      role: "assistant",
      content: "Partial answer.",
      timestamp: 2,
      interruption: { reason: "error", resumable: true, detail: "Agent execution failed: " + SUBSCRIPTION },
      trace: [FINAL_STEP],
    },
  ]);
  const handle = t.last();
  assert.equal(handle.text, "Partial answer.");
  assert.equal(interruptError(handle).textContent, SUBSCRIPTION);
  assert.equal(occurrences(handle.el, SUBSCRIPTION), 1, "shown once outside the folded trace");
  assert.match(handle.el.find("msg__interrupt").textContent, /Stopped on an error/);
  assert.notEqual(handle.el.find("msg__continue"), null);
});

test("history: an old record without the final step falls back to its stored detail", () => {
  const { t } = transcript();
  t.render([
    {
      id: "m3",
      role: "assistant",
      content: "Partial answer.",
      timestamp: 3,
      interruption: { reason: "error", resumable: true, detail: "legacy failure words" },
      trace: [],
    },
  ]);
  assert.equal(interruptError(t.last()).textContent, "legacy failure words");
});

test("history: a summary body that already states the cause is not repeated in the box", async () => {
  const { t } = transcript();
  t.render([
    {
      id: "m4",
      role: "assistant",
      content: "The turn did not finish - it stopped on an error: " + SUBSCRIPTION + ".",
      timestamp: 4,
      interruption: { reason: "error", resumable: true, detail: SUBSCRIPTION },
      trace: [FINAL_STEP],
    },
  ]);
  const handle = t.last();
  assert.equal(interruptError(handle), null, "the summary already shows the words");
  // The fake DOM does not parse the markdown body, so the words are counted
  // on the message text itself: exactly the one copy the summary carries.
  assert.equal(handle.text.split(SUBSCRIPTION).length - 1, 1);
  assert.match(handle.el.find("msg__interrupt").textContent, /Stopped on an error/);
});

test("history: an old incomplete summary does not hide the final cause", () => {
  const { t } = transcript();
  const oldDetail = "RateLimitError: request throttled";
  t.render([
    {
      id: "m5",
      role: "assistant",
      // The stored summary states an older, shorter detail - the prefix is
      // there, the final cause is not. The trace's last step carries it.
      content: "The turn did not finish - it stopped on an error: " + oldDetail + ".",
      timestamp: 5,
      interruption: { reason: "error", resumable: true, detail: oldDetail },
      trace: [FINAL_STEP],
    },
  ]);
  const handle = t.last();
  assert.equal(interruptError(handle).textContent, SUBSCRIPTION, "the final cause reaches the box");
  assert.equal(occurrences(handle.el, SUBSCRIPTION), 1, "shown once, in the box");
  assert.match(handle.text, /The turn did not finish/, "the stored summary body is preserved");
  assert.match(handle.el.find("msg__interrupt").textContent, /Stopped on an error/);
  assert.notEqual(handle.el.find("msg__continue"), null, "Continue stays beside the cause");
});

// -- live: the running turn, frame by frame -----------------------------------

const tick = (ms = 0) => new Promise((resolve) => setTimeout(resolve, ms));

async function openRunningChat() {
  FakeSocket.instances.length = 0;
  const store = createStore({ contextId: null, rootId: null, systems: [], conversations: [], queue: [] });
  const { t } = transcript();
  const chat = new ChatController({
    store,
    transcript: t,
    onConversationsChanged: async () => {},
    speech: { stop() {}, speak() {}, isActive: () => false, activeId: null },
  });
  api.getConversation = async (id) => ({
    id,
    root: id,
    messages: [{ id: "m1", role: "user", content: "hi", timestamp: 1 }],
    metadata: {},
    pending: [],
    active_turn: { message: "hi", resumes: false, elapsed_ms: 100 },
  });
  api.conversationPlan = async () => ({ tasks: [] });
  await chat.openConversation("c1");
  return { chat, t, socket: FakeSocket.instances.at(-1) };
}

test("live: step, error and interrupted frames put the cause beside Continue, once", async () => {
  const { chat, t, socket } = await openRunningChat();
  socket.deliver({ type: "token", content: "Partial answer." });
  socket.deliver({ type: "step", step: FINAL_STEP });
  socket.deliver({ type: "error", content: SUBSCRIPTION });
  socket.deliver({
    type: "interrupted",
    content: "Partial answer.",
    interruption: { reason: "error", resumable: true, detail: "Agent execution failed: " + SUBSCRIPTION },
  });
  socket.deliver({ type: "done", duration_ms: 9000, stopped: false });
  await tick(10);

  const answer = t.last();
  assert.equal(chat.isStreaming, false);
  assert.match(answer.text, /Partial answer/, "the partial answer survives the failure");
  assert.equal(interruptError(answer).textContent, SUBSCRIPTION);
  assert.equal(occurrences(answer.el, SUBSCRIPTION), 1, "one visible copy, outside the folded steps");
  assert.equal(answer.el.find("msg__error"), null, "the live body notice moved into the interrupt box");
  assert.match(answer.el.find("msg__interrupt").textContent, /Stopped on an error/);
  assert.notEqual(answer.el.find("msg__continue"), null, "Continue is still offered");
});
