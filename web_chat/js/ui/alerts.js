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
 *   another chat. A browser grants this only on a click, so the first toast
 *   that has nowhere better to ask carries "Notify me".
 * - the tab title carries what is waiting: the approvals still to answer and,
 *   while the page is away, a mark for the answers that arrived. It clears
 *   when the user looks at the page.
 * An answered or expired request takes its toast and notification away.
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
 * @param {{
 *   store: {get: () => any, watch: (keys: string[], listener: (state: any) => void) => () => void},
 *   onOpen: (contextId: string) => void,
 *   doc?: Document,
 *   Notifier?: typeof Notification,
 *   say?: typeof showToast,
 *   focusWindow?: () => void,
 *   now?: () => number,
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
}) {
  const baseTitle = doc.title;
  /** approval_id -> what to take away once it is answered */
  const pending = new Map();
  /** chats whose answer arrived while the user looked away */
  const unread = new Set();
  /** chat -> when its answer was last announced, so a poll does not repeat it */
  const announced = new Map();
  let offered = false;

  const looking = () => doc.visibilityState !== "hidden" && (doc.hasFocus?.() ?? true);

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
    actions.push({ label: "Notify me", run: () => void Notifier.requestPermission?.() });
    return actions;
  };

  /**
   * A system notification, or null where the browser says no: notifications
   * off, or a browser that only notifies from a service worker.
   */
  const notifySystem = (title, { body, tag, onClick }) => {
    if (Notifier?.permission !== "granted") return null;
    try {
      const notice = new Notifier(title, { body, tag, requireInteraction: true });
      notice.onclick = () => {
        focusWindow();
        onClick();
        notice.close();
      };
      return notice;
    } catch {
      return null;
    }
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
    const notice = here && looking()
      ? null
      : notifySystem("An agent waits for your approval", {
        body: `${request.title}: ${request.tool}`,
        tag: `approval-${request.approval_id}`,
        onClick: () => onOpen(request.chat),
      });
    pending.set(request.approval_id, () => {
      dismiss?.();
      notice?.close?.();
    });
    renderTitle();
  };

  // -- a turn that ended with an answer --------------------------------------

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
    notifySystem(here ? "The agent has answered" : "An answer is ready", {
      body: line ? `${name}: ${line}` : `${who} finished; open the chat to read it.`,
      tag: `answer-${chatId}`,
      onClick: () => {
        unread.delete(chatId);
        renderTitle();
        onOpen(chatId);
      },
    });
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
    if (!looking() || !unread.size) return;
    unread.clear();
    renderTitle();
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
  return () => {
    stop();
    doc.removeEventListener?.("grid:turn-settled", onSettled);
    for (const stopListening of stopWatchingPage) stopListening();
    for (const takeAway of pending.values()) takeAway();
    pending.clear();
    unread.clear();
    announced.clear();
    doc.title = baseTitle;
  };
}
