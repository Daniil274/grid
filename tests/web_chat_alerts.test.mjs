import { test } from "node:test";
import assert from "node:assert/strict";
import { createStore } from "../apps/web_chat/js/lib/store.js";
import { answerPreview, applicationServerKey, createAlerts, notificationProblem, subscribeToPush } from "../apps/web_chat/js/ui/alerts.js";

function setup({ permission = "default", contextId = "chat-a", visible = true, focused = true, clock = { at: 0 }, Notifier: Supplied, worker = null, push = null } = {}) {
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
    store, doc, Notifier: Supplied ?? Notifier, say,
    worker: Promise.resolve(worker),
    push: push ?? (() => Promise.resolve(null)),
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
const settle = () => new Promise((resolve) => setTimeout(resolve, 0));

test("an answer's preview is one short line", () => {
  assert.equal(answerPreview("Done.\n\n  Three   files moved.  "), "Done. Three files moved.");
  assert.equal(answerPreview("", 10), "");
  assert.equal(answerPreview("x".repeat(200), 10), "xxxxxxxxx…");
});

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
    worker: Promise.resolve(null),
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
  const { dispatch, doc, notices, toasts, opened, focusedWindow, look } = setup({
    permission: "granted", visible: false, focused: false,
  });
  dispatch("grid:turn-settled", { detail: { contextId: "chat-a", answer: true, text: "All three files moved.  Anything else?" } });

  assert.equal(toasts.length, 0);
  assert.equal(notices.length, 1);
  const [notice] = notices;
  assert.equal(notice.title, "The agent has answered");
  assert.equal(notice.options.body, "New chat: All three files moved. Anything else?");
  // A tag of its own: a browser that already shows a tag replaces that
  // notification silently, so a fixed tag would alert only the first time.
  assert.match(notice.options.tag, /^answer-chat-a-\d+$/);
  assert.equal(notice.options.renotify, true);
  assert.equal(doc.title, "● New answer · Grid Chat");

  notice.onclick();
  assert.equal(focusedWindow(), 1);
  assert.deepEqual(opened, ["chat-a"]);

  // Coming back to the page takes the mark and the notification away.
  look({ visible: true });
  assert.equal(doc.title, "Grid Chat");
  assert.equal(notice.closed, true);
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
  const { store, dispatch, toasts, Notifier } = setup();
  store.set({ conversations: [chat("chat-a"), chat("chat-b", [], { routed_agent: "Coder" })] });
  dispatch("grid:turn-settled", { detail: { contextId: "chat-b", answer: true, text: "Built it." } });
  assert.deepEqual(toasts[0].options.actions.map((action) => action.label), ["Open chat", "Notify me"]);
  toasts[0].options.actions[1].run();
  assert.equal(Notifier.requested, 1);

  store.set({ conversations: [chat("chat-a"), chat("chat-c", [], { routed_agent: "Coder" })] });
  dispatch("grid:turn-settled", { detail: { contextId: "chat-c", answer: true, text: "And it runs." } });
  assert.deepEqual(toasts[1].options.actions.map((action) => action.label), ["Open chat"]);
});

test("a phone without a constructor shows the notification through the service worker", async () => {
  const shown = [];
  const registration = {
    showNotification: async (title, options) => { shown.push({ title, options }); },
    getNotifications: async ({ tag }) => shown.filter((item) => item.options.tag === tag).map((item) => ({
      close: () => { item.closed = true; },
    })),
  };
  class PhoneNotifier {
    static permission = "granted";
    constructor() { throw new TypeError("Illegal constructor"); }
  }
  const { dispatch, doc, notices, look } = setup({
    visible: false, focused: false, Notifier: PhoneNotifier, worker: registration,
  });

  dispatch("grid:turn-settled", { detail: { contextId: "chat-a", answer: true, text: "Built it." } });
  await settle();

  assert.equal(notices.length, 0);
  assert.equal(shown.length, 1);
  assert.equal(shown[0].title, "The agent has answered");
  assert.equal(shown[0].options.data.contextId, "chat-a");
  assert.equal(doc.title, "● New answer · Grid Chat");

  // Coming back closes what the worker shows, by tag.
  look({ visible: true });
  await settle();
  assert.equal(shown[0].closed, true);
});

test("a moment missed while away asks for notifications on the next look", () => {
  const { store, toasts, look, Notifier } = setup({ visible: false, focused: false });
  store.set({ conversations: [chat("chat-a")] });
  store.set({ conversations: [chat("chat-a", [], { active: false })] });
  assert.equal(toasts.length, 0);

  look({ visible: true });
  assert.equal(toasts.length, 1);
  assert.deepEqual(toasts[0].options.actions.map((action) => action.label), ["Notify me"]);
  assert.equal(toasts[0].options.timeout, 0);
  toasts[0].options.actions[0].run();
  assert.equal(Notifier.requested, 1);
});

test("a browser that blocks notifications says why, once", () => {
  const { store, toasts, look } = setup({ permission: "denied", visible: false, focused: false });
  store.set({ conversations: [chat("chat-a")] });
  store.set({ conversations: [chat("chat-a", [], { active: false })] });
  assert.equal(toasts.length, 0);

  look({ visible: true });
  assert.equal(toasts.length, 1);
  assert.match(toasts[0].message, /blocks notifications/);

  // Said once: the next look is not another lecture.
  look({ visible: false });
  look({ visible: true });
  assert.equal(toasts.length, 1);
});

test("the reason a phone cannot notify is named", () => {
  assert.match(notificationProblem({ Notifier: undefined, secure: false }), /secure address/);
  assert.match(
    notificationProblem({ Notifier: undefined, secure: true, agent: "Mozilla/5.0 (iPhone) Safari" }),
    /Home Screen/,
  );
  assert.match(notificationProblem({ Notifier: undefined, secure: true, agent: "Android" }), /no system notifications/);
  assert.match(notificationProblem({ Notifier: { permission: "denied" }, secure: true }), /blocks notifications/);
  assert.equal(notificationProblem({ Notifier: { permission: "granted" }, secure: true }), null);
});

test("every answer alerts: a new tag, and the previous one taken away", () => {
  const { dispatch, notices, tick } = setup({ permission: "granted", visible: false, focused: false });

  dispatch("grid:turn-settled", { detail: { contextId: "chat-a", answer: true, text: "First." } });
  tick(6000);
  dispatch("grid:turn-settled", { detail: { contextId: "chat-a", answer: true, text: "Second." } });

  assert.equal(notices.length, 2);
  assert.notEqual(notices[0].options.tag, notices[1].options.tag);
  assert.equal(notices[0].closed, true); // replaced by the news, not left behind
  assert.equal(notices[1].closed, false);
  assert.match(notices[1].options.body, /Second\./);
});

test("the first turn asks to be allowed to notify", () => {
  const { store, toasts, Notifier } = setup();
  store.set({ streaming: true });
  assert.equal(toasts.length, 1);
  assert.match(toasts[0].message, /notification when this answer is ready/);
  assert.deepEqual(toasts[0].options.actions.map((action) => action.label), ["Notify me"]);

  // Asked once per session, not on every message.
  store.set({ streaming: false });
  store.set({ streaming: true });
  assert.equal(toasts.length, 1);

  toasts[0].options.actions[0].run();
  assert.equal(Notifier.requested, 1);
});

test("a browser that already granted is not asked again", () => {
  const { store, toasts } = setup({ permission: "granted" });
  store.set({ streaming: true });
  assert.equal(toasts.length, 0);
});

// -- what a phone needs besides the page: push from the server -------------

test("a browser that already granted is signed up for push at once", async () => {
  const signed = [];
  const worker = { pushManager: {} };
  setup({ permission: "granted", worker, push: (options) => { signed.push(options); return Promise.resolve(null); } });
  await settle();
  // No tap is needed to repeat a subscription: it is the device's, not the visit's.
  assert.equal(signed.length, 1);
  // The page hands on the registration it already registered, not a promise anew.
  assert.deepEqual(await signed[0].worker, worker);
});

test("a browser that granted on the toast is signed up for push then", async () => {
  const signed = [];
  const { store, toasts } = setup({ permission: "default", push: () => { signed.push(1); return Promise.resolve(null); } });
  store.set({ streaming: true });
  assert.equal(signed.length, 0); // nothing to subscribe before the permission
  toasts[0].options.actions[0].run();
  await settle();
  assert.equal(signed.length, 1);
});

test("subscribing posts this browser's own subscription to the server", async () => {
  const asked = [];
  const subscription = { endpoint: "https://push.example/e1", toJSON: () => ({ endpoint: "https://push.example/e1", keys: { p256dh: "k", auth: "a" } }) };
  const registration = {
    pushManager: {
      getSubscription: async () => null,
      subscribe: async (options) => {
        asked.push(options);
        return subscription;
      },
    },
  };
  const calls = [];
  const request = async (url, options = {}) => {
    calls.push({ url, options });
    if (url === "/api/push/public-key") return { ok: true, json: async () => ({ public_key: "BAAB" }) };
    return { ok: true, json: async () => ({ ok: true }) };
  };
  const made = await subscribeToPush({ worker: Promise.resolve(registration), request });

  assert.equal(made, subscription);
  assert.equal(asked[0].userVisibleOnly, true);
  assert.deepEqual([...asked[0].applicationServerKey], [4, 0, 1]);
  const posted = calls.find((call) => call.url === "/api/push/subscribe");
  assert.equal(posted.options.method, "POST");
  assert.deepEqual(JSON.parse(posted.options.body), { subscription: subscription.toJSON() });
});

test("an existing subscription is kept, not made again", async () => {
  const existing = { endpoint: "https://push.example/e1", toJSON: () => ({ endpoint: "https://push.example/e1" }) };
  let madeAgain = 0;
  const registration = {
    pushManager: { getSubscription: async () => existing, subscribe: async () => { madeAgain++; return null; } },
  };
  const request = async (url) =>
    url === "/api/push/public-key" ? { ok: true, json: async () => ({ public_key: "BAAB" }) } : { ok: true, json: async () => ({}) };
  assert.equal(await subscribeToPush({ worker: Promise.resolve(registration), request }), existing);
  assert.equal(madeAgain, 0);
});

test("a browser without a push service signs up for nothing", async () => {
  assert.equal(await subscribeToPush({ worker: Promise.resolve({}), request: async () => { throw new Error("asked"); } }), null);
  assert.equal(await subscribeToPush({ worker: Promise.resolve(null), request: async () => { throw new Error("asked"); } }), null);
});

test("the subscription key is the server's public point, as bytes", () => {
  assert.deepEqual([...applicationServerKey("BAAB")], [4, 0, 1]);
  assert.deepEqual([...applicationServerKey("-_8")], [251, 255]);
});
