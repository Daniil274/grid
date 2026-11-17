import { test } from "node:test";
import assert from "node:assert/strict";
import { createStore } from "../web_chat/js/lib/store.js";
import { answerPreview, createAlerts } from "../web_chat/js/ui/alerts.js";

test("an answer's preview is one short line", () => {
  assert.equal(answerPreview("Done.\n\n  Three   files moved.  "), "Done. Three files moved.");
  assert.equal(answerPreview("", 10), "");
  assert.equal(answerPreview("x".repeat(200), 10), "xxxxxxxxx…");
});

function setup({ permission = "default", contextId = "chat-a", visible = true, focused = true, clock = { at: 0 } } = {}) {
  const store = createStore({ contextId, conversations: [] });
  const listeners = new Map();
  const doc = {
    title: "Grid Chat",
    visibilityState: visible ? "visible" : "hidden",
    hasFocus: () => doc.visibilityState !== "hidden" && focused,
    querySelector: () => null,
    addEventListener: (name, listener) => {
      listeners.set(name, [...(listeners.get(name) ?? []), listener]);
    },
    removeEventListener: (name, listener) => {
      listeners.set(name, (listeners.get(name) ?? []).filter((item) => item !== listener));
    },
  };
  const dispatch = (name, event = {}) => {
    for (const listener of listeners.get(name) ?? []) listener(event);
  };
  const notices = [];
  class Notifier {
    static permission = permission;
    static requested = 0;
    static async requestPermission() { Notifier.requested++; return "granted"; }
    constructor(title, options) {
      this.title = title;
      this.options = options;
      this.closed = false;
      notices.push(this);
    }
    close() { this.closed = true; }
  }
  const toasts = [];
  const say = (message, options) => {
    const shown = { message, options, dismissed: false };
    toasts.push(shown);
    return () => { shown.dismissed = true; };
  };
  const opened = [];
  let focusedWindow = 0;
  const stop = createAlerts({
    store, doc, Notifier, say,
    onOpen: (id) => opened.push(id),
    focusWindow: () => focusedWindow++,
    now: () => clock.at,
  });
  return {
    store, doc, Notifier, notices, toasts, opened, stop, dispatch,
    focusedWindow: () => focusedWindow,
    /** Move the fake clock on, as an answer and the poll that follows it would. */
    tick: (ms) => { clock.at += ms; },
    look: (state) => {
      doc.visibilityState = state.visible === false ? "hidden" : "visible";
      focused = state.focused ?? true;
      dispatch("visibilitychange");
      if (focused) dispatch("focus");
    },
  };
}

const chat = (id, awaiting = [], extra = {}) => ({ id, title: `Chat ${id}`, active: true, awaiting_approval: awaiting, ...extra });
const request = (approval_id, tool = "bash_tool") => ({ approval_id, tool, created_at: 1 });

test("a request in another chat is announced once, offers to open it and to notify", () => {
  const { store, doc, toasts, opened, Notifier } = setup();
  store.set({ conversations: [chat("chat-a"), chat("chat-b", [request("r1")], { open_id: "chat-b2" })] });
  store.set({ conversations: [chat("chat-a"), chat("chat-b", [request("r1")], { open_id: "chat-b2" })] });

  assert.equal(toasts.length, 1);
  const [shown] = toasts;
  assert.match(shown.message, /“Chat chat-b” waits for your approval: bash_tool/);
  assert.equal(shown.options.timeout, 0);
  assert.deepEqual(shown.options.actions.map((action) => action.label), ["Open chat", "Notify me"]);
  shown.options.actions[0].run();
  assert.deepEqual(opened, ["chat-b2"]);
  shown.options.actions[1].run();
  assert.equal(Notifier.requested, 1);
  assert.equal(doc.title, "(1) Approval needed · Grid Chat");

  // The offer to turn notifications on is made once.
  store.set({ conversations: [chat("chat-b", [request("r1"), request("r2", "file_write")])] });
  assert.deepEqual(toasts[1].options.actions.map((action) => action.label), ["Open chat"]);
  assert.equal(doc.title, "(2) Approval needed · Grid Chat");
});

test("the system notifies when the page is not what the user looks at", () => {
  const away = setup({ permission: "granted", visible: false });
  away.store.set({ conversations: [chat("chat-a", [request("r1")])] });
  assert.equal(away.notices.length, 1);
  const [notice] = away.notices;
  assert.equal(notice.options.body, "Chat chat-a: bash_tool");
  assert.equal(notice.options.tag, "approval-r1");
  notice.onclick();
  assert.equal(away.focusedWindow(), 1);
  assert.deepEqual(away.opened, ["chat-a"]);
  assert.equal(notice.closed, true);

  // On screen, in this very chat: the toast and the row are enough.
  const here = setup({ permission: "granted" });
  here.store.set({ conversations: [chat("chat-a", [request("r1")])] });
  assert.equal(here.notices.length, 0);
  assert.deepEqual(here.toasts[0].options.actions.map((action) => action.label), ["Show"]);

  // Another chat while the user looks at this one: notified too.
  here.store.set({ conversations: [chat("chat-a", [request("r1")]), chat("chat-b", [request("r2")])] });
  assert.equal(here.notices.length, 1);
});

test("an answered or expired request takes its toast, notification and title mark away", () => {
  const { store, doc, toasts, notices, stop } = setup({ permission: "granted", visible: false });
  store.set({ conversations: [chat("chat-a", [request("r1")]), chat("chat-b", [request("r2")])] });
  store.set({ conversations: [chat("chat-a"), chat("chat-b", [request("r2")])] });
  assert.equal(toasts[0].dismissed, true);
  assert.equal(notices[0].closed, true);
  assert.equal(toasts[1].dismissed, false);
  assert.equal(doc.title, "(1) Approval needed · Grid Chat");
  stop();
  assert.equal(toasts[1].dismissed, true);
  assert.equal(doc.title, "Grid Chat");
});

test("a browser without notifications still gets the toast", () => {
  const store = createStore({ contextId: null, conversations: [] });
  const toasts = [];
  createAlerts({
    store,
    doc: { title: "Grid Chat", visibilityState: "hidden" },
    Notifier: undefined,
    say: (message, options) => { toasts.push(options.actions.map((a) => a.label)); return () => {}; },
    onOpen: () => {},
  });
  store.set({ conversations: [chat("chat-a", [request("r1")])] });
  assert.deepEqual(toasts, [["Open chat"]]);
});

test("the answer of the chat on screen is not announced", () => {
  const { dispatch, toasts, notices } = setup({ permission: "granted" });
  dispatch("grid:turn-settled", { detail: { contextId: "chat-a", answer: true, text: "Done: 3 files" } });
  assert.equal(toasts.length, 0);
  assert.equal(notices.length, 0);
});

test("an answer while the user is away is a system notification, marked in the title", () => {
  const { dispatch, doc, notices, toasts, opened, focusedWindow } = setup({
    permission: "granted", visible: false, focused: false,
  });
  dispatch("grid:turn-settled", { detail: { contextId: "chat-a", answer: true, text: "All three files moved.  Anything else?" } });

  assert.equal(toasts.length, 0);
  assert.equal(notices.length, 1);
  const [notice] = notices;
  assert.equal(notice.title, "The agent has answered");
  assert.equal(notice.options.body, "New chat: All three files moved. Anything else?");
  assert.equal(notice.options.tag, "answer-chat-a");
  assert.equal(doc.title, "● New answer · Grid Chat");

  notice.onclick();
  assert.equal(focusedWindow(), 1);
  assert.deepEqual(opened, ["chat-a"]);
  assert.equal(doc.title, "Grid Chat");
});

test("a failed, stopped or interrupted turn is not an answer", () => {
  const { dispatch, toasts, notices } = setup({ permission: "granted", visible: false });
  dispatch("grid:turn-settled", { detail: { contextId: "chat-a", answer: false, text: "partial" } });
  assert.equal(toasts.length, 0);
  assert.equal(notices.length, 0);
});

test("an answer of another chat is a toast, and the poll does not repeat the event", () => {
  const { store, dispatch, toasts, notices, tick } = setup({ permission: "granted", clock: { at: 1_000 } });
  store.set({ conversations: [chat("chat-a", [], { open_id: "chat-a" }), chat("chat-b", [], { routed_agent: "Coder" })] });

  dispatch("grid:turn-settled", { detail: { contextId: "chat-b", answer: true, text: "Built it." } });
  assert.equal(notices.length, 0);
  assert.match(toasts[0].message, /“Chat chat-b · Coder” has answered/);
  assert.deepEqual(toasts[0].options.actions.map((action) => action.label), ["Open chat"]);

  // The poll sees `chat-b` leaving `active` for the same answer: not a second toast.
  store.set({ conversations: [chat("chat-a"), chat("chat-b", [], { routed_agent: "Coder", active: false })] });
  assert.equal(toasts.length, 1);
});

test("a chat that finishes while the page is away notifies through the browser", () => {
  const { store, notices, toasts, doc, look } = setup({ permission: "granted", visible: false, focused: false });
  store.set({ conversations: [chat("chat-a"), chat("chat-b")] });
  assert.equal(toasts.length, 0);

  store.set({ conversations: [chat("chat-a"), chat("chat-b", [], { active: false })] });
  assert.equal(notices.length, 1);
  assert.equal(notices[0].title, "An answer is ready");
  assert.equal(notices[0].options.body, "Chat chat-b finished; open the chat to read it.");
  assert.equal(doc.title, "● New answer · Grid Chat");

  // Looking at the page takes the mark away.
  look({ visible: true });
  assert.equal(doc.title, "Grid Chat");
});

test("an answer of another chat offers to turn system notifications on, once", () => {
  const { store, dispatch, toasts, Notifier } = setup({ permission: "default" });
  store.set({ conversations: [chat("chat-a"), chat("chat-b", [], { routed_agent: "Coder" })] });
  dispatch("grid:turn-settled", { detail: { contextId: "chat-b", answer: true, text: "Built it." } });
  assert.deepEqual(toasts[0].options.actions.map((action) => action.label), ["Open chat", "Notify me"]);
  toasts[0].options.actions[1].run();
  assert.equal(Notifier.requested, 1);

  store.set({ conversations: [chat("chat-a"), chat("chat-c", [], { routed_agent: "Coder" })] });
  dispatch("grid:turn-settled", { detail: { contextId: "chat-c", answer: true, text: "And it runs." } });
  assert.deepEqual(toasts[1].options.actions.map((action) => action.label), ["Open chat"]);
});
