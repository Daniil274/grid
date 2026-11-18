/**
 * Tell the user, in the page and through the browser, when an agent needs
 * them or has finished - in a chat that may not be the one on screen, in a tab
 * that may be in the background.
 *
 * Two moments matter:
 * - a call the action policy holds (core/action_policy.py) waits for the
 *   user's Allow/Decline. Its buttons sit in a step of the agents' work, often
 *   deep inside a sub-agent's block. Nothing waits forever: an unanswered
 *   request expires and the call is refused. The conversation list
 *   (GET /api/chat/conversations) names the calls each chat holds
 *   (`awaiting_approval`).
 * - a turn ends with an answer. Here the page knows it at once
 *   (`grid:turn-settled` from chat.js, with the answer's text); a chat another
 *   tab runs is seen only through the same poll, as `active` turning false.
 *
 * Each of them is announced twice over:
 * - in the page: a toast. An approval's toast stays until it is answered. An
 *   answer's toast appears only for a chat that is not the one on screen - the
 *   answer on screen needs no announcement - and offers "Open chat".
 * - by the browser: a system notification when the page is not what the user
 *   is looking at (the tab is hidden or unfocused) or the request/answer is in
 *   another chat.
 * - the tab title carries what is waiting: the approvals still to answer and,
 *   while the page is away, a mark for the answers that arrived. It clears
 *   when the user looks at the page.
 * An answered or expired request takes its toast and notification away.
 *
 * A phone is the reason this is not just `new Notification`. Chrome on Android
 * has the constructor and refuses to build anything with it ("Illegal
 * constructor"), and an iPhone shows web notifications only for Grid added to
 * the Home Screen - both go through a service worker (`web_chat/sw.js`) that
 * this module registers and shows the notification through. A browser grants
 * notifications only on a click, so the first toast with somewhere to ask
 * carries "Notify me"; a moment missed while the page was away (where a phone
 * cannot ask) leaves the question for the next time the page is looked at.
 */

import { toast as showToast } from "./toast.js";

/** The approval's row in the open chat: the reasoning panel opens it on its own. */
function revealRequest(doc) {
  const row = doc.querySelector?.(".step__approval:not([hidden])");
  row?.scrollIntoView?.({ block: "center", behavior: "smooth" });
  row?.querySelector?.("button")?.focus?.({ preventScroll: true });
}

/** The first line of an answer, short enough for a notification's body. */
export function answerPreview(text, limit = 160) {
  const line = String(text ?? "").replace(/\s+/g, " ").trim();
  return line.length > limit ? `${line.slice(0, limit - 1).trimEnd()}…` : line;
}

/**
 * Why this browser or this address cannot show a system notification, or null
 * when it can. The honest reason goes to the user: silence is what made a
 * phone look broken.
 */
export function notificationProblem({ Notifier = globalThis.Notification, secure = globalThis.isSecureContext, agent = globalThis.navigator?.userAgent ?? "" } = {}) {
  if (secure === false) {
    return "System notifications need a secure address: over http:// a phone blocks them, and only the tab can notify.";
  }
  if (!Notifier) {
    return /iPad|iPhone|iPod/.test(agent)
      ? "An iPhone shows web notifications only for Grid added to the Home Screen (Share → Add to Home Screen)."
      : "This browser has no system notifications; the tab can still notify.";
  }
  if (Notifier.permission === "denied") {
    return "This browser blocks notifications for Grid; allow them in the site settings, then reload the page.";
  }
  return null;
}

/** The service worker that a phone shows notifications through. */
export function registerWorker() {
  const container = globalThis.navigator?.serviceWorker;
  if (!container?.register) return Promise.resolve(null);
  return container.register("/sw.js", { scope: "/" }).catch(() => null);
}

/** Take every shown notification with this tag away. */
function closeTag(registration, tag) {
  registration?.getNotifications?.({ tag })
    .then((shown) => shown.forEach((notice) => notice.close?.()))
    .catch(() => {});
}

/**
 * @param {{
 *   store: {get: () => any, watch: (keys: string[], listener: (state: any) => void) => () => void},
 *   onOpen: (contextId: string) => void,
 *   doc?: Document,
 *   Notifier?: typeof Notification,
 *   say?: typeof showToast,
 *   focusWindow?: () => void,
 *   now?: () => number,
 *   worker?: Promise<ServiceWorkerRegistration | null>,
 *   push?: typeof subscribeToPush,
 * }} options
 * @returns {() => void} stop
 */
export function createAlerts({
  store,
  onOpen,
  doc = globalThis.document,
  Notifier = globalThis.Notification,
  say = showToast,
  focusWindow = () => globalThis.focus?.(),
  now = Date.now,
  worker = registerWorker(),
  push = subscribeToPush,
}) {
  const baseTitle = doc.title;
  /** approval_id -> what to take away once it is answered */
  const pending = new Map();
  /** chats whose answer arrived while the user looked away */
  const unread = new Set();
  /** chat -> when its answer was last announced, so a poll does not repeat it */
  const announced = new Map();
  let offered = false;
  /** an offer the page was too far away to make; asked on the next look */
  let pendingOffer = false;
  let explained = false;

  const looking = () => doc.visibilityState !== "hidden" && (doc.hasFocus?.() ?? true);
  const granted = () => Notifier?.permission === "granted";

  const renderTitle = () => {
    const marks = [];
    if (pending.size) marks.push(`(${pending.size}) Approval needed`);
    if (unread.size) marks.push("● New answer");
    doc.title = marks.length ? `${marks.join(" · ")} · ${baseTitle}` : baseTitle;
  };

  /** "Notify me" is offered once, on the first toast that has somewhere to ask. */
  const withOffer = (actions) => {
    if (Notifier?.permission !== "default" || offered) return actions;
    offered = true;
    actions.push({ label: "Notify me", run: () => void ask() });
    return actions;
  };

  const explain = () => {
    if (explained) return;
    explained = true;
    const problem = notificationProblem({ Notifier });
    if (problem) say(problem, { tone: "error", timeout: 14000 });
  };

  const ask = async () => {
    try {
      if (await Notifier.requestPermission?.() === "granted") {
        subscribe();
        return;
      }
    } catch {
      // A browser that refuses to even ask (a plain http:// address) falls
      // through to the reason below.
    }
    explain();
  };

  /**
   * The half a page cannot do itself: a phone that has the browser in the
   * background runs nothing, so the server tells it over push (web_chat.push).
   * Asked for whenever the permission is there, since a subscription is the
   * device's, not the visit's.
   */
  const subscribe = () => {
    void Promise.resolve()
      .then(() => push({ worker }))
      .catch(() => {});
  };
  if (granted()) subscribe();
  globalThis.navigator?.serviceWorker?.addEventListener?.("message", (event) => {
    if (event.data?.type === "grid:subscribe-push") subscribe();
  });

  /** Nothing could be shown: ask on the next look, or say why it cannot work. */
  const missedNotification = () => {
    if (granted()) explain();
    else pendingOffer = true;
  };

  /**
   * A system notification, or null where the browser says no: notifications
   * off, or a browser that refuses both a constructor and a service worker.
   *
   * The tag must differ for every notification that has news in it. A browser
   * that already shows a tag replaces that notification - without a banner or
   * a sound unless `renotify` asks for them - so one tag per chat turned every
   * answer after the first into a silent update nobody ever saw arrive.
   * @returns {(() => void) | null} take it away
   */
  const notifySystem = (title, { body, tag, contextId }) => {
    const options = {
      body,
      tag,
      renotify: true,
      requireInteraction: true,
      icon: "/static/apple-touch-icon.png",
      badge: "/static/apple-touch-icon.png",
      silent: false,
      timestamp: now(),
      vibrate: [120, 60, 120],
      data: { contextId, type: "grid:chat" },
    };
    const open = () => {
      focusWindow();
      onOpen(contextId);
    };
    // 1. The page's own constructor, where the browser has one that works
    //    (desktop Chrome, Firefox, Safari on macOS).
    if (granted()) {
      try {
        const notice = new Notifier(title, options);
        notice.onclick = () => {
          open();
          notice.close();
        };
        return () => notice.close?.();
      } catch {
        // Chrome on Android: the constructor exists and builds nothing.
      }
    }
    // 2. The service worker, which is the only way a phone shows one.
    if (!granted()) return null;
    let dismissed = false;
    void worker.then((registration) => {
      if (dismissed || !registration?.showNotification) return;
      registration.showNotification(title, options).catch(() => {});
    });
    return () => {
      dismissed = true;
      void worker.then((registration) => closeTag(registration, tag));
    };
  };

  // -- a call that waits for the user's Allow/Decline ------------------------

  const waiting = (conversations) =>
    (conversations ?? []).flatMap((chat) =>
      (chat.awaiting_approval ?? []).map((request) => ({
        ...request,
        chat: chat.open_id ?? chat.id,
        ids: [chat.id, chat.open_id].filter(Boolean),
        title: chat.title || "New chat",
      })));

  const announceApproval = (request) => {
    const here = request.ids.includes(store.get().contextId);
    const actions = withOffer([
      here
        ? { label: "Show", run: () => revealRequest(doc) }
        : { label: "Open chat", run: () => onOpen(request.chat) },
    ]);
    const dismiss = say(
      here
        ? `The agent waits for your approval: ${request.tool}`
        : `“${request.title}” waits for your approval: ${request.tool}`,
      { tone: "attention", timeout: 0, actions },
    );
    const takeAway = here && looking()
      ? null
      : notifySystem("An agent waits for your approval", {
        body: `${request.title}: ${request.tool}`,
        tag: `approval-${request.approval_id}`,
        contextId: request.chat,
      });
    if (!takeAway && !looking()) missedNotification();
    pending.set(request.approval_id, () => {
      dismiss?.();
      takeAway?.();
    });
    renderTitle();
  };

  // -- a turn that ended with an answer --------------------------------------

  /** chat -> the notification it is showing, and how to take it away */
  const answersShown = new Map();

  /**
   * @param {{chatId: string, title?: string, agent?: string, text?: string}} answer
   */
  const announceAnswer = ({ chatId, title, agent, text }) => {
    const stamp = now();
    if (stamp - (announced.get(chatId) ?? -Infinity) < 5000) return; // the event and the poll both saw it
    announced.set(chatId, stamp);

    const name = title || "New chat";
    const who = agent ? `${name} · ${agent}` : name;
    const line = answerPreview(text);
    const here = chatId === store.get().contextId;

    if (looking() && here) return; // the answer is on screen, no announcement needed

    if (looking()) {
      const actions = withOffer([{ label: "Open chat", run: () => onOpen(chatId) }]);
      say(`“${who}” has answered`, { tone: "success", timeout: 8000, actions });
      return;
    }

    unread.add(chatId);
    renderTitle();
    // The previous notification of this chat goes first: it is not news any
    // more, and a fresh tag is what makes the new one alert at all.
    answersShown.get(chatId)?.takeAway();
    answersShown.delete(chatId);
    const tag = `answer-${chatId}-${stamp}`;
    const takeAway = notifySystem(here ? "The agent has answered" : "An answer is ready", {
      body: line ? `${name}: ${line}` : `${who} finished; open the chat to read it.`,
      tag,
      contextId: chatId,
    });
    if (!takeAway) missedNotification();
    // The mark is read when the page is looked at again; the notification is
    // taken away with it.
    if (takeAway) answersShown.set(chatId, { tag, takeAway });
  };

  /** The turn this page streamed just settled (chat.js). */
  const onSettled = (event) => {
    const detail = event?.detail ?? {};
    if (!detail.answer || !detail.contextId) return;
    const chat = (store.get().conversations ?? []).find(
      (item) => item.id === detail.contextId || item.open_id === detail.contextId,
    );
    announceAnswer({
      chatId: chat?.open_id ?? detail.contextId,
      title: chat?.title,
      agent: chat?.routed_agent,
      text: detail.text,
    });
  };

  // -- what the poll of the conversation list shows --------------------------

  /** chat id -> whether it was working at the last look */
  let working = new Map();

  const update = ({ conversations }) => {
    const requests = waiting(conversations);
    const live = new Set(requests.map((request) => request.approval_id));
    for (const request of requests) if (!pending.has(request.approval_id)) announceApproval(request);
    for (const [id, takeAway] of pending) {
      if (!live.has(id)) {
        takeAway();
        pending.delete(id);
      }
    }

    const next = new Map();
    for (const chat of conversations ?? []) {
      const running = Boolean(chat.active);
      next.set(chat.id, running);
      // The turn of a chat this page streams settles into "answer" above; a
      // chat working elsewhere is only visible as `active` turning false.
      if (working.get(chat.id) === true && !running) {
        announceAnswer({
          chatId: chat.open_id ?? chat.id,
          title: chat.title,
          agent: chat.routed_agent,
        });
      }
    }
    working = next;
    renderTitle();
  };

  // -- looking at the page takes the unread marks away -----------------------

  const sawPage = () => {
    if (!looking()) return;
    if (unread.size) {
      unread.clear();
      for (const { takeAway } of answersShown.values()) takeAway();
      answersShown.clear();
      renderTitle();
    }
    if (!pendingOffer) return;
    pendingOffer = false;
    // A phone cannot ask while the page is away: the question waits here.
    if (Notifier?.permission === "default") {
      if (offered) return; // the offer was already made on a toast
      offered = true;
      say("Get a notification when an agent finishes or waits for your approval.", {
        tone: "info",
        timeout: 0,
        actions: [{ label: "Notify me", run: () => void ask() }],
      });
      return;
    }
    explain();
  };

  const stopWatchingPage = [
    ["visibilitychange", sawPage],
    ["focus", sawPage],
  ].map(([name, listener]) => {
    doc.addEventListener?.(name, listener);
    return () => doc.removeEventListener?.(name, listener);
  });
  doc.addEventListener?.("grid:turn-settled", onSettled);

  const stop = store.watch(["conversations"], update);
  // A phone grants notifications only on a tap, and the tap certain to come is
  // Send: the answer to that turn is exactly what the user wants to be told
  // about, so the question is asked there - once, never again.
  const stopFirstTurn = store.watch(["streaming"], ({ streaming }) => {
    if (!streaming || Notifier?.permission !== "default" || offered) return;
    offered = true;
    say("Get a notification when this answer is ready?", {
      tone: "info",
      timeout: 0,
      actions: [{ label: "Notify me", run: () => void ask() }],
    });
  });
  return () => {
    stop();
    stopFirstTurn();
    doc.removeEventListener?.("grid:turn-settled", onSettled);
    for (const stopListening of stopWatchingPage) stopListening();
    for (const takeAway of pending.values()) takeAway();
    for (const { takeAway } of answersShown.values()) takeAway();
    pending.clear();
    answersShown.clear();
    unread.clear();
    announced.clear();
    doc.title = baseTitle;
  };
}

/**
 * The key a browser subscribes with: base64url of the server's public point.
 * `applicationServerKey` takes bytes, and refuses a padded string.
 */
export function applicationServerKey(text) {
  const padded = String(text ?? "").replace(/-/g, "+").replace(/_/g, "/");
  const raw = atob(padded.padEnd(Math.ceil(padded.length / 4) * 4, "="));
  return Uint8Array.from(raw, (character) => character.charCodeAt(0));
}

/**
 * Sign this browser up for push, so the server can tell it what the page
 * cannot while a phone holds it in the background (web_chat.push).
 *
 * Called when the permission is granted and on every visit after: the server
 * keys a subscription by its endpoint, so asking again replaces, never doubles.
 * @returns {Promise<PushSubscription | null>} null where this browser cannot
 */
export async function subscribeToPush({ worker = registerWorker(), request = globalThis.fetch } = {}) {
  const registration = await worker;
  if (!registration?.pushManager || typeof request !== "function") return null;
  const answered = await request("/api/push/public-key", { cache: "no-store" });
  if (!answered?.ok) return null;
  const { public_key: key } = await answered.json();
  if (!key) return null;
  const subscription = (await registration.pushManager.getSubscription())
    ?? (await registration.pushManager.subscribe({
      userVisibleOnly: true,
      applicationServerKey: applicationServerKey(key),
    }));
  await request("/api/push/subscribe", {
    method: "POST",
    headers: { "content-type": "application/json" },
    body: JSON.stringify({ subscription: subscription.toJSON() }),
  });
  return subscription;
}
