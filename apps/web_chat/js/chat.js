/**
 * Turn orchestration: one user message in, one streamed answer out.
 *
 * Everything time-ordered about a turn lives here - creating the conversation
 * if there isn't one, opening the socket, routing each server event to the
 * message that owns it, and putting the UI back to rest afterwards, including
 * when the turn fails or the socket drops mid-answer.
 */

import { api } from "./net/api.js";
import { ChatConnection } from "./net/chat-socket.js";
import { toast } from "./ui/toast.js";
import { CLOUD, rememberedWorkdir, resolveWorkdir, withWorkdir } from "./lib/execution.js";
import { splitFiles } from "./lib/files.js";

/**
 * How long a burst of "the page is back" events - hidden to visible, the page
 * restored from the back/forward cache, the network returning - waits for its
 * last member before one resync runs. They arrive together; one attach is enough.
 */
const RESUME_DEBOUNCE_MS = 200;
/** How many times a resync retries a conversation it could not read. */
const RESUME_RETRIES = 2;
/** Base delay between those retries; the second waits twice as long. */
const RESUME_RETRY_MS = 300;
/**
 * How many times a resync waits for a turn the server has not accounted for
 * yet. A page that comes back over its own running turn reads a snapshot that
 * can predate it entirely: the turn registers only at its claim
 * (`web_chat/session.py`) and its request is written later still - and a
 * resync that settled for that snapshot would drop the very messages the
 * reader just sent. The server catches up in seconds; the resync reads again.
 */
const RESUME_TAIL_RETRIES = 6;

/**
 * Revision frames carry a machine code (`revision.*`); the text is only for
 * people and is never what the client decides on.
 */
const REVISION_CODE_PREFIX = "revision.";
const isRevisionCode = (code) => typeof code === "string" && code.startsWith(REVISION_CODE_PREFIX);

/** How many compaction markers a stored thread carries (``kind`` "compaction"). */
const countCompactions = (messages) =>
  (Array.isArray(messages) ? messages : []).filter((message) => message?.kind === "compaction").length;

/**
 * The words of a request as the reader sees them. A stored message with
 * attachments closes with the "Attached files:" block that the message view
 * hides (js/lib/files.js); the live request carries only what was typed.
 * Matching one against the other by raw text never succeeds, so every place
 * that identifies a request compares this visible text instead.
 */
const visibleRequestText = (content) =>
  splitFiles(typeof content === "string" ? content : "").text;

export class ChatController {
  /**
   * @param {object} deps
   * @param {import("./lib/store.js").createStore} deps.store
   * @param {ReturnType<import("./ui/transcript.js").createTranscript>} deps.transcript
   * @param {() => Promise<void>} deps.onConversationsChanged
   * @param {import("./ui/speech.js").SpeechPlayer} deps.speech
   * @param {object} [deps.voice] optional VoiceUI bridge
   */
  constructor({ store, transcript, onConversationsChanged, speech, voice }) {
    this._store = store;
    this._transcript = transcript;
    this._refreshConversations = onConversationsChanged;
    this._speech = speech;
    this._voice = voice;
    this._connection = null;
    // A socket this page is opening for a turn it already follows: the send
    // (or the attach) is in flight, and a resync that fires in that window
    // must treat the turn as live rather than orphan it.
    this._connecting = false;
    this._activeTurn = null;
    // Сообщения, отправленные во время работы агента и ещё не принятые
    // сервером (пара кадров delivery+queue, см. `_bind`). Записывается каждое
    // такое сообщение, даже без колбэков: кадры идут по порядку отправки, и
    // чужое сообщение не должно подтверждать лист блокнота.
    this._sendAcks = [];
    // Agents whose tool problems were already announced on this page.
    this._warnedAgents = new Set();
    // The chat being loaded: a newer pick aborts it, and a late answer for a
    // chat no longer on screen is dropped instead of drawn over the new one.
    this._loading = null;
    this._navigationIntent = 0;
    // The resync a burst of wake-up events scheduled (see resumeLive).
    this._resume = null;
    // Which conversation read is the newest one. Reads run concurrently (a
    // reconcile of a finished turn, a resync, a post-processing pass) and the
    // older answer must never be drawn over the newer screen.
    this._syncSeq = 0;
    this._syncAbort = null;
    // The answer bubble of a turn that is no longer followed - dropped for a
    // resync, or settled before its answer was stored. The stored conversation
    // does not have it yet, so the next read must adopt it rather than erase it.
    this._liveAnswer = null;
    // Where the reader was in each chat this page has visited: a chat opens
    // where they left it, not at whatever position the last one was scrolled to.
    this._places = new Map();
    // The chat the transcript on screen really shows. A place belongs to the
    // chat whose messages are on screen, and to no other: an open that is still
    // fetching has already claimed a chat id without having drawn anything.
    this._renderedId = null;
    // How many compaction markers the transcript on screen shows. Markers are
    // only ever appended to a thread and every full render recounts them, so
    // the ones a read brings past this count are new and are inserted in
    // place (see `_insertCompactionMarkers`).
    this._shownCompactions = 0;
    this._listenForLifecycle();
  }

  /**
   * The page can sleep, lose its network or be restored from the back/forward
   * cache without the turn's socket ever saying so. Every way back is one
   * resync; the resync itself is debounced, so a burst of them is one attach.
   */
  _listenForLifecycle() {
    const page = globalThis.window ?? globalThis;
    const onVisible = () => {
      if (globalThis.document?.visibilityState === "visible") void this.resumeLive();
    };
    const wake = () => void this.resumeLive();
    try {
      globalThis.document?.addEventListener?.("visibilitychange", onVisible);
      page?.addEventListener?.("pageshow", wake);
      page?.addEventListener?.("online", wake);
    } catch {
      // A host without page events (a test, a worker) simply never resumes.
    }
  }

  /**
   * The page came back: stop following the turn on screen - without finalising
   * it - and attach to the conversation again. A turn still running on the
   * server is rebuilt from its snapshot; one that finished meanwhile shows what
   * was stored. Debounced: the wake-up events arrive as a burst.
   *
   * The burst belongs to the chat the reader was in when it was scheduled, and
   * to that navigation: waking up is not a reason to read a chat they have
   * already left. A chat switched before the timer fires cancels the burst
   * (`_detach`); one that is somehow still pending is refused by its identity.
   * @returns {Promise<void>} settled once the resync (if any) has run
   */
  resumeLive(delay = RESUME_DEBOUNCE_MS) {
    const { contextId } = this._store.get();
    if (!contextId) return Promise.resolve();
    if (!this._resume) {
      const pending = { timer: null, resolve: null };
      pending.promise = new Promise((resolve) => { pending.resolve = resolve; });
      this._resume = pending;
    }
    const pending = this._resume;
    // What this resync is about: the chat on screen, the navigation that put
    // it there, and the turn it follows. Each of them is checked when the
    // burst fires - the page was asleep, the reader was not. A reused burst is
    // re-bound to what is on screen now: a wake after the turn changed is a
    // reason to reconcile the new turn, not the one the burst was first set for.
    pending.contextId = contextId;
    pending.intent = this._navigationIntent;
    pending.turn = this._activeTurn;
    clearTimeout(pending.timer);
    pending.timer = setTimeout(() => {
      const { resolve } = pending;
      this._resume = null;
      resolve(this._resyncLive(pending));
    }, delay);
    return pending.promise;
  }

  /**
   * Drop the resync a burst scheduled, if any: its chat is no longer the one on
   * screen, so its read, its attach and its drop of a live turn belong to
   * nobody. Whoever awaits the burst is released, not left hanging.
   */
  _cancelResume() {
    const pending = this._resume;
    if (!pending) return;
    this._resume = null;
    clearTimeout(pending.timer);
    pending.resolve?.();
  }

  /**
   * One resync: read the server, and drop only what the snapshot contradicts.
   *
   * The page usually comes back over its own running turn: the request it
   * sent and the answer streaming into it are the freshest state there is,
   * carried by a socket that is still open (or by a send whose socket is
   * still opening). None of that is torn down before the server's snapshot
   * is read: a turn the server still runs goes on streaming over the same
   * socket - no reconnect, no rebuild, no bubbles lost - and only a turn the
   * server no longer has, or has not accounted for yet, is let go and
   * rebuilt from what was stored, with the page's own tail carried over
   * until the snapshot holds it.
   */
  async _resyncLive({ turn = null, contextId = null, intent = null } = {}) {
    // The burst is about one chat, seen under one navigation. A chat opened
    // meanwhile has its own read - and its own turn, which must not be dropped
    // or drawn over by a resync the reader triggered in the one before it.
    if (!this._ownsResync(contextId, intent)) return;
    // A newer turn is on screen: the burst was about the one before it.
    if (this._activeTurn && this._activeTurn !== turn) return;
    // The page woke up over a turn it is still following for this chat: the
    // socket it streams over is open (or a send it made is still opening
    // one). The snapshot decides - and until then, nothing is torn down.
    const live = this._activeTurn?.contextId === contextId
      && !this._activeTurn.done
      && (this._connecting || this._connection?.isOpen);
    if (live) {
      for (let wait = 0; wait <= RESUME_TAIL_RETRIES; wait += 1) {
        if (wait) await new Promise((resolve) => setTimeout(resolve, RESUME_RETRY_MS * Math.min(wait, 4)));
        if (!this._ownsResync(contextId, intent)) return; // the reader moved on
        // Reconciling over a live turn reads without redrawing it: the read
        // refreshes what surrounds the stream and leaves the stream alone.
        const payload = await this._reconcile(contextId);
        if (!payload) continue; // unreadable for now: the stream stays as it is
        // The server runs this very turn: the stream this page already has is
        // the freshest state there is, and it goes on over the same socket.
        if (payload.active_turn && this._followsTurn(payload.active_turn, this._activeTurn)) return;
        // No such turn (yet). A send this page made can still be on its way
        // to the turn registry (window W1): nothing about it has come back,
        // and a socket that still carries frames is not torn down on a guess -
        // read again. A turn the page only attached, or one that already
        // spoke, is one the server has: its absence there means it is over.
        if (!payload.active_turn && this._connection?.isOpen
          && this._activeTurn?.sent && !this._activeTurn.received
          && wait < RESUME_TAIL_RETRIES) continue;
        break; // the server is past this page's turn: let the tail go
      }
      this._dropLiveTurn();
    } else this._dropLiveTurn();
    for (let attempt = 0; attempt <= RESUME_RETRIES + RESUME_TAIL_RETRIES; attempt += 1) {
      if (attempt) await new Promise((resolve) => setTimeout(resolve, RESUME_RETRY_MS * Math.min(attempt, 4)));
      if (!this._ownsResync(contextId, intent)) return; // the reader moved on
      // Reconciling attaches to the server's running turn, or shows what was stored.
      const payload = await this._reconcile(contextId);
      if (!payload) {
        if (attempt >= RESUME_RETRIES) return; // the conversation stays unreadable
        continue;
      }
      // The tail this page still shows is not in the snapshot yet: the server
      // is registering the turn (window W1) or writing its request (W2). It
      // will be in a moment - read again rather than leave the reader's
      // message looking unsent. The keeps of each read hold the tail on
      // screen meanwhile, so this costs reads, not bubbles.
      if (this._liveTailUnaccounted(contextId, payload)
        && attempt < RESUME_RETRIES + RESUME_TAIL_RETRIES) continue;
      return;
    }
  }

  /**
   * Is the turn the server reports running the one this page follows? Its
   * request identifies it: the text this page sent, or that it is a resume.
   * A turn this page never knew the request of is never assumed to be its.
   */
  _followsTurn(activeTurn, turn) {
    if (!turn || !activeTurn) return false;
    if (activeTurn.resumes) return turn.resumes === true;
    if (turn.resumes) return false;
    return turn.request != null && turn.request === (activeTurn.message ?? null);
  }

  /**
   * Is *contextId* - seen under navigation `intent` - still what the screen
   * shows? A null context means the caller did not bind itself to one.
   */
  _ownsResync(contextId, intent) {
    const current = this._store.get();
    if (!current.contextId) return false;
    if (contextId !== null && current.contextId !== contextId) return false;
    return intent === null || intent === this._navigationIntent;
  }

  /**
   * Stop following the turn on screen, keeping everything it drew. Nothing is
   * finalised: the answer, its trace and its status come from the server when
   * the page attaches again.
   */
  _dropLiveTurn() {
    const turn = this._activeTurn;
    this._connection?.close();
    this._connection = null;
    this._activeTurn = null;
    // The bubbles stay on screen: the read that follows keeps them (the
    // stored conversation has neither the request nor the answer yet) and
    // the attach refills the answer from the snapshot. Dropping them here
    // would blank the answer until the round trip - and the request until
    // the server writes it (window W2), which it may not have begun to
    // (window W1).
    if (turn?.message && !turn.message.messageId) {
      this._liveAnswer = {
        contextId: turn.contextId,
        message: turn.message,
        settled: Boolean(turn.done),
        // The request bubble of the same turn, ahead of the answer: while
        // the snapshot holds neither (W1/W2), it is as live as the answer,
        // and a read that carries the answer over carries it too - or the
        // reader's own message disappears from under them.
        request: this._transcript.requestOf(turn.message) ?? null,
      };
    }
    this._store.set({ streaming: false, stopping: false });
    // Whoever waits for this turn to settle (Stop, an edit) must not hang.
    turn?.onSettled?.();
  }

  /** The turn's socket cannot carry a frame any more: resync to the server. */
  _lostTurn() {
    toast("The connection to this turn was lost. Reconnecting…", { tone: "error", timeout: 4000 });
    void this.resumeLive();
  }

  /**
   * Fetch a conversation for *contextId*; null when another load or chat took
   * over meanwhile. A pick aborts the load before it (`supersede`).
   * `signal` ties the read to its caller - a reconcile that a newer one
   * replaced aborts its own request instead of leaving it to answer late.
   */
  async _fetchConversation(contextId, { supersede = false, signal = null } = {}) {
    if (supersede) this._loading?.abort();
    const load = new AbortController();
    const forwardAbort = () => load.abort();
    if (signal) {
      if (signal.aborted) return null;
      signal.addEventListener?.("abort", forwardAbort, { once: true });
    }
    if (supersede) this._loading = load;
    try {
      const payload = await api.getConversation(contextId, load.signal);
      const current = this._store.get().contextId === contextId && (!supersede || this._loading === load);
      return current ? payload : null;
    } catch (error) {
      if (load.signal.aborted && error?.name === "AbortError") return null;
      if (supersede && (this._loading !== load || this._store.get().contextId !== contextId)) return null;
      throw error;
    } finally {
      signal?.removeEventListener?.("abort", forwardAbort);
      if (this._loading === load) this._loading = null;
    }
  }

  get isStreaming() {
    return this._store.get().streaming;
  }

  async reconnectAfterRestart() {
    const contextId = this._store.get().contextId;
    // The settle's own reconcile would race the forced one below for the same
    // conversation: one read and one attach is what a restart needs.
    if (this._activeTurn) this._settle(this._activeTurn, { reconcile: false });
    if (contextId) await this._reconcile(contextId, { force: true });
    await this._refreshConversations();
  }

  /** Text streamed so far for the turn in flight - the voice layer reads it. */
  get currentAnswer() {
    return this._activeTurn?.message.text ?? "";
  }

  /**
   * @param {string} rawText
   * @param {{spoken?: boolean, images?: string[], delivery?: ?string, audio?: ?string,
   *   onAccepted?: Function, onRefused?: Function}} [options] `spoken` marks a
   *   dictated turn, which is the only kind that reads its answer aloud without
   *   being asked to; `images` and `audio` are attachment data URLs.
   *   `onAccepted`/`onRefused` - ожидание принятия именно этого сообщения
   *   (блокнот): accepted - сервер взял сообщение (`routed` нового хода или
   *   delivery+queue во время работы), refused - отказ или неопределённый
   *   исход; черновик вызывающего в этом случае не трогается.
   */
  async send(rawText, { spoken = false, images = [], delivery = null, audio = null, onAccepted = null, onRefused = null } = {}) {
    if (this._store.get().compacting) {
      this._ackCallback(onRefused, { reason: "compacting", contextId: this._store.get().contextId });
      return;
    }
    const text = rawText?.trim() ?? "";
    if (!text && !images.length && !audio) {
      this._ackCallback(onRefused, { reason: "empty", contextId: this._store.get().contextId });
      return;
    }
    if (this.isStreaming) {
      if (audio) {
        toast("Wait for the current turn before sending audio.", { tone: "error" });
        this._ackCallback(onRefused, { reason: "audio-while-streaming", contextId: this._store.get().contextId });
        return;
      }
      // The agent is working: the server delivers the message now, at the
      // agent's next step or after the turn; `delivery` null lets it decide.
      const entry = {
        contextId: this._store.get().contextId,
        // Видимый текст (без блока Attached files): именно его показывает
        // очередь сервера (web_chat/delivery.py), и по нему идёт точное
        // сопоставление при принятии.
        text: visibleRequestText(text),
        imagesCount: images.length,
        deliveryId: null, done: false, accepted: false, onAccepted, onRefused,
      };
      if (!this._connection?.send(text, this._selection(), images, null, delivery, audio)) {
        this._refuseSend(entry, { reason: "not-sent" });
        this._lostTurn();
        return;
      }
      this._sendAcks.push(entry);
      return;
    }
    try {
      await this._begin({ text, spoken, images, audio, onAccepted, onRefused });
    } catch (error) {
      // Ход не создан вовсе (не открылся чат): вызывающему с ожиданием
      // принятия ошибка показывается тостом, черновик остаётся как был.
      if (!onRefused) throw error;
      this._ackCallback(onRefused, { reason: "failed", contextId: this._store.get().contextId, error: error?.message ?? "" });
      toast(error?.message || "The message could not be sent.", { tone: "error" });
    }
  }

  /** Вызвать колбэк принятия так, чтобы его ошибка не ломала ход. */
  _ackCallback(callback, info) {
    if (!callback) return;
    try { callback(info); } catch (error) { console.warn("Message acceptance callback failed", error); }
  }

  /** Принятие записано: ровно один колбэк, ровно один раз. */
  _acceptSend(entry, info = {}) {
    if (!entry || entry.done) return;
    entry.done = true;
    entry.accepted = true;
    this._sendAcks = this._sendAcks.filter((candidate) => candidate !== entry);
    this._ackCallback(entry.onAccepted, { contextId: entry.contextId, ...info });
  }

  /** Отказ или неопределённый исход: черновик вызывающего не трогается. */
  _refuseSend(entry, info = {}) {
    if (!entry || entry.done) return;
    entry.done = true;
    entry.accepted = false;
    this._sendAcks = this._sendAcks.filter((candidate) => candidate !== entry);
    this._ackCallback(entry.onRefused, { contextId: entry.contextId, ...info });
  }

  /** Точно ли позиция очереди - это отправленное сообщение: серверный id (если delivery уже назвал его), видимый текст и число картинок. */
  _sendMatches(entry, item) {
    return Boolean(item)
      && (!entry.deliveryId || entry.deliveryId === item.id)
      && visibleRequestText(item.text) === entry.text
      && (item.images?.length ?? 0) === entry.imagesCount;
  }

  /**
   * Завершить ожидания отправок контекста (конец хода, уход с экрана):
   * принятым считается только то, что точно нашлось в очереди сервера по
   * delivery id; остальное - отказ/неопределённость, черновик цел.
   */
  _finishStreamAcks(contextId, info = {}) {
    const queue = this._store.get().queue ?? [];
    for (const entry of [...this._sendAcks].filter((candidate) => candidate.contextId === contextId)) {
      const item = entry.deliveryId ? queue.find((candidate) => candidate.id === entry.deliveryId) : null;
      if (item && this._sendMatches(entry, item)) this._acceptSend(entry, { ...info, via: "queue" });
      else this._refuseSend(entry, { ...info, reason: info.reason ?? "unconfirmed" });
    }
  }

  /** Send a waiting message right away. */
  async sendQueued(item) {
    if (this._store.get().compacting) return;
    if (this.isStreaming) {
      if (!this._connection?.queued("send_queued", item.id)) this._lostTurn();
      return;
    }
    await this._queuedWhileIdle("unqueue", item.id);
    await this.send(item.text, { images: item.images ?? [] });
  }

  /** Drop a waiting message. */
  async dropQueued(item) {
    if (this.isStreaming) {
      if (!this._connection?.queued("unqueue", item.id)) this._lostTurn();
    }
    else await this._queuedWhileIdle("unqueue", item.id);
  }

  /** Act on the queue when no turn runs: a short connection of its own. */
  async _queuedWhileIdle(action, id) {
    const contextId = this._store.get().contextId;
    if (!contextId) return;
    const connection = await ChatConnection.open(contextId);
    await new Promise((resolve) => {
      connection.on("queue", ({ items }) => {
        this._store.set({ queue: items });
        resolve();
      });
      connection.queued(action, id);
      setTimeout(resolve, 3000);
    });
    connection.close();
  }

  /**
   * Resume the turn the conversation's last message says was interrupted. The
   * server runs it with the agent that stopped, from everything it had done.
   */
  async continueTurn() {
    if (this.isStreaming || this._store.get().compacting || !this._store.get().contextId) return;
    await this._begin({ text: null, spoken: false, images: [] });
  }

  /** Compact the agent session; the visible transcript and draft stay intact. */
  async compactContext() {
    const { contextId, streaming, compacting, restartPending } = this._store.get();
    if (!contextId) throw new Error("Open a conversation first.");
    if (streaming) throw new Error("Stop the running turn before compacting.");
    if (compacting) throw new Error("Context compaction is already in progress.");
    if (restartPending) throw new Error("Wait for the server restart to finish.");
    this._compactingId = contextId;
    this._store.set({ compacting: true });
    let outcome;
    try {
      outcome = await api.compactConversation(contextId);
    } catch (error) {
      // A compact the reader asked for must never fail silently, whoever
      // called it - the button, a spoken command. `notified` tells a caller
      // with its own error surface (the button's catch) not to repeat it.
      toast(error?.message || "Context compaction failed.", { tone: "error" });
      error.notified = true;
      throw error;
    } finally {
      this._compactingId = null;
      // Only the chat being compacted shows it; another one may be open by now.
      if (this._store.get().contextId === contextId) this._store.set({ compacting: false });
    }
    // The marker of what was compacted, drawn from the answer itself: the
    // reconcile below can be dropped - a newer read took the screen
    // (`_claimRead`/`_ownsRead`), or a turn started - and the marker would
    // otherwise stay unseen until the next full read of the chat.
    this._renderCompactionMarker(contextId, outcome);
    // Compaction leaves a display-only marker in the stored thread; pull the
    // conversation back so it shows up right away rather than on the next turn.
    await this._reconcile(contextId, { force: true });
    return outcome;
  }

  /**
   * Draw the marker of a finished manual compaction at once, from the
   * server's own answer - it carries the entry the compaction wrote into the
   * stored thread (``compacted``: the token counts and when it was written).
   */
  _renderCompactionMarker(contextId, outcome) {
    if (!outcome || this._renderedId !== contextId || !this._transcript) return;
    const entry = outcome.compacted ?? outcome;
    this._transcript.add(
      {
        role: "marker",
        kind: "compaction",
        timestamp: entry.timestamp ?? null,
        compaction: { tokens_before: entry.tokens_before, tokens_after: entry.tokens_after },
      },
      { reveal: false },
    );
    this._shownCompactions += 1;
  }

  /**
   * Save an edited user message: the conversation forks before it and the new
   * text becomes the next message of that branch. The original stays one click
   * away in the message's version switcher. A running turn is stopped first.
   * @param {{id: string, text: string, images: string[]}} edited
   */
  async editMessage({ id, text, images = [] }) {
    const intent = ++this._navigationIntent;
    try {
      if (this._store.get().compacting) throw new Error("Wait for context compaction to finish before editing.");
      if (this.isStreaming) await this._stopNow();
      if (intent !== this._navigationIntent) return;
      const branch = await api.createBranch(this._store.get().contextId, id);
      if (intent !== this._navigationIntent) return;
      // The new version runs with the agent picked now, not the one the
      // branch inherited from the original - often the reason for the edit.
      await this.openConversation(branch.id, intent, { keepSelection: true });
      if (intent !== this._navigationIntent) return;
      await this._begin({ text, spoken: false, images, editOf: branch.edit_of });
    } catch (error) {
      if (intent !== this._navigationIntent) return;
      toast(error.message, { tone: "error" });
    }
  }

  /**
   * Repeat a request: the conversation forks before the message that started
   * the turn and the same text is sent into the branch, so the answer is built
   * again from the same point. The request's earlier version stays one click
   * away in its version switcher. An answer repeats the request behind it.
   * @param {{id: string, role: string}} target the user's message, or the
   *   answer whose request is to be repeated
   */
  async retryMessage({ id, role }) {
    const message = this._transcript.byMessageId(id);
    if (!message) return;
    // An answer names the request it answers; a user message is its own.
    const request = role === "user" ? message : this._transcript.requestOf(message);
    if (!request?.messageId) {
      // A Continue or a context seed started the turn: there is no request of
      // the user's to send again, and saying so beats a button that does nothing.
      if (role !== "user") toast("This answer has no request of its own to repeat.");
      return;
    }
    await this.editMessage({ id: request.messageId, text: request.text, images: request.images });
  }

  /**
   * Delete a stored message from the chat and from what the agent remembers.
   * A message the user sent takes its whole turn with it - the answer too.
   * @param {{id: string, role: string}} target
   */
  async deleteMessage({ id, role }) {
    const { contextId, compacting } = this._store.get();
    if (!contextId) return;
    if (this.isStreaming || compacting) {
      toast("Stop the running turn before deleting a message.", { tone: "error" });
      return;
    }
    const question = role === "user"
      ? "Delete this message and the agent's answer to it? The agent forgets that turn too."
      : "Delete this message? The agent forgets it too.";
    if (!window.confirm(question)) return;
    try {
      const result = await api.deleteMessage(contextId, id);
      await this._reconcile(contextId, { force: true });
      void this._refreshConversations();
      toast(
        result.context ? "Deleted from the chat and the agent's context." : "Deleted from the chat; the agent's context had no exact copy of it (summarized or older).",
        { tone: result.context ? "success" : "info", timeout: 4000 },
      );
    } catch (error) {
      toast(error.message, { tone: "error" });
    }
  }

  /**
   * Bring the workspace back to before the turn of a message: every file that
   * turn or a later one changed - by any tool - as it was then.
   * @param {{turn_id: string, files: number}} checkpoint
   */
  async restoreCheckpoint({ turn_id: turnId, files }) {
    const { contextId, compacting } = this._store.get();
    if (!contextId) return;
    if (this.isStreaming || compacting) {
      toast("Stop the running turn before restoring files.", { tone: "error" });
      return;
    }
    const question = `Restore the workspace to before this message? Files changed by this turn (${files}) `
      + "and by the turns after it go back to how they were; files created since are removed. The chat stays as it is.";
    if (!window.confirm(question)) return;
    try {
      const { restored } = await api.restoreCheckpoint(contextId, turnId);
      toast(restored.length ? `Restored ${restored.length} file(s).` : "Nothing to restore: the files are as they were.", {
        tone: "success", timeout: 4000,
      });
    } catch (error) {
      toast(error.message, { tone: "error" });
    }
  }

  /** Open a new chat that is this one up to the end of message *id*'s turn. */
  async forkAt(id) {
    const { contextId, compacting } = this._store.get();
    if (!contextId) return;
    if (this.isStreaming || compacting) {
      toast("Stop the running turn before forking.", { tone: "error" });
      return;
    }
    const intent = ++this._navigationIntent;
    try {
      const fork = await api.forkConversation(contextId, id);
      if (intent !== this._navigationIntent) return;
      await this.openConversation(fork.id, intent, { keepSelection: true });
      if (intent !== this._navigationIntent) return;
      await this._refreshConversations();
      toast("Forked into a new chat.", { tone: "success" });
    } catch (error) {
      if (intent === this._navigationIntent) toast(error.message, { tone: "error" });
    }
  }

  /**
   * Carry this chat's context into a new one and open it: the server seeds the
   * new chat with the plan ("plan") or the tail ("tail") of the chat on screen.
   */
  async continueInNewChat(strategy = "plan") {
    const { contextId, compacting } = this._store.get();
    if (!contextId) return;
    if (this.isStreaming || compacting) {
      toast("Stop the running turn before continuing in a new chat.", { tone: "error" });
      return;
    }
    const intent = ++this._navigationIntent;
    try {
      const next = await api.continueConversation(contextId, strategy);
      if (intent !== this._navigationIntent) return;
      await this.openConversation(next.id, intent, { keepSelection: true });
      if (intent !== this._navigationIntent) return;
      await this._refreshConversations();
      toast("Continued in a new chat.", { tone: "success" });
    } catch (error) {
      if (intent === this._navigationIntent) toast(error.message, { tone: "error" });
    }
  }

  /**
   * Show the plan a chat's turns saved, when it opens again - so the card is
   * not blank until the next turn re-sends a live plan step. Best effort: an
   * older server without the route simply leaves the card as it was.
   */
  async _showStoredPlan(contextId) {
    try {
      const plan = await api.conversationPlan(contextId);
      if (this._store.get().contextId !== contextId) return;
      // A plan an answer on screen already shows needs no second card.
      if (this._transcript.hasPlan()) return;
      this._transcript.lastAnswer()?.reasoning?.applyStoredPlan(plan);
    } catch {
      // The chat's stored plan is a convenience; the live plan still arrives.
    }
  }

  /** What voice control needs to know about the chat (web_chat/voice_turns.py). */
  voiceState() {
    const versions = this._transcript.lastVersions();
    const { resumable, queue, conversations, rootId } = this._store.get();
    return {
      resumable: Boolean(resumable),
      has_previous_version: Boolean(versions && versions.index > 0),
      has_next_version: Boolean(versions && versions.index < versions.total - 1),
      queue_count: queue?.length ?? 0,
      reading_aloud: this._speech.activeId !== null && this._speech.activeId !== undefined,
      chat_title: conversations.find((item) => item.id === rootId)?.title ?? "",
    };
  }

  /**
   * Run a spoken command - the same functions the buttons call. Returns what
   * to show (and say) about it. `argument` comes chosen by the decision model.
   */
  async voiceCommand(action, argument = null, { chooseAgent } = {}) {
    const { contextId, rootId, queue } = this._store.get();
    switch (action) {
      case "stop":
        if (!this.isStreaming) return "Агент сейчас не работает.";
        this.stop();
        return "Останавливаю после текущего шага.";
      case "stop_now":
        if (!this.isStreaming) return "Агент сейчас не работает.";
        this.stop({ now: true });
        return "Останавливаю.";
      case "continue":
        if (!this._store.get().resumable) return "Продолжать нечего.";
        await this.continueTurn();
        return "Продолжаю.";
      case "edit_last": {
        const last = this._transcript.lastUserMessage();
        if (!last || !argument?.text) return "Не нашёл сообщение, которое можно исправить.";
        await this.editMessage({ id: last.messageId, text: argument.text, images: last.images });
        return `Исправил сообщение: ${argument.text}`;
      }
      case "previous_version":
      case "next_version": {
        const versions = this._transcript.lastVersions();
        const target = versions?.targets[versions.index + (action === "next_version" ? 1 : -1)];
        if (!target) return "Другой версии нет.";
        await this.switchVersion(target);
        return action === "next_version" ? "Следующая версия." : "Предыдущая версия.";
      }
      case "new_chat":
        await this.startConversation();
        return "Новый чат.";
      case "open_chat":
        if (!argument?.context_id) return "Не нашёл такой чат.";
        await this.openConversation(argument.context_id);
        return `Открыл чат «${argument.title}».`;
      case "choose_agent":
        if (!argument || !chooseAgent) return "Не понял, какого агента выбрать.";
        await chooseAgent({ systemKey: argument.system_key, agentKey: argument.agent_key });
        return argument.agent_key ? `Выбран ${argument.label}.` : "Агента выбирает маршрутизатор.";
      case "compact": {
        if (!contextId) return "Чат пуст.";
        try {
          const result = await this.compactContext();
          return `Контекст сжат: примерно ${result.tokens_before} → ${result.tokens_after} токенов.`;
        } catch (error) {
          return error.message;
        }
      }
      case "read_aloud": {
        const answer = this._transcript.lastAnswer();
        if (!answer) return "Нечего читать.";
        this._speech.speak(answer.id, answer.text);
        return "Читаю ответ.";
      }
      case "stop_reading":
        this.stopSpeaking();
        return "Молчу.";
      case "rename_chat":
        if (!rootId || !argument?.text) return "Не понял новое название.";
        await this.renameConversation(rootId, argument.text);
        return `Чат переименован: ${argument.text}`;
      case "delete_chat":
        if (!rootId) return "Удалять нечего.";
        await this.deleteConversation(rootId);
        return "Чат удалён.";
      case "send_queued":
        if (!queue?.length) return "Ожидающих сообщений нет.";
        await this.sendQueued(queue[0]);
        return "Отправляю ожидающее сообщение.";
      case "cancel_queued":
        if (!queue?.length) return "Ожидающих сообщений нет.";
        for (const item of queue) await this.dropQueued(item);
        return "Ожидающие сообщения отменены.";
      default:
        return "Не понял команду.";
    }
  }

  /** Open another version of an edited message: its branch becomes the active one. */
  async switchVersion(contextId) {
    if (!contextId || contextId === this._store.get().contextId) return;
    const intent = ++this._navigationIntent;
    try {
      await api.activateBranch(contextId);
      if (intent !== this._navigationIntent) return;
      await this.openConversation(contextId, intent);
      if (intent === this._navigationIntent) void this._refreshConversations();
    } catch (error) {
      if (intent === this._navigationIntent) toast(error.message, { tone: "error" });
    }
  }

  /** Stop the running turn at once and wait until it has settled. */
  _stopNow() {
    const turn = this._activeTurn;
    if (!turn) return Promise.resolve();
    const settled = new Promise((resolve) => { turn.onSettled = resolve; });
    this.stop({ now: true });
    return settled;
  }

  /** Start a turn: `text` null is Continue. */
  async _begin({ text, spoken, images, audio = null, editOf = null, onAccepted = null, onRefused = null }) {
    this.stopSpeaking();

    if (!this._store.get().contextId) await this.startConversation();
    const { contextId, systemKey, agentKey } = this._store.get();

    // Only the newest interruption can be continued, and only until now.
    this._transcript.retireContinue();
    this._store.set({ resumable: false });
    // The earlier answers' plans fold away; this turn's card opens with its plan.
    this._transcript.collapsePlans();
    if (text === null) this._transcript.add({ role: "user", kind: "continuation", timestamp: Date.now() });
    else this._transcript.add({ role: "user", content: text || (audio ? "Голосовое сообщение" : ""), images, audio, timestamp: Date.now() });
    const message = this._transcript.add({
      role: "assistant",
      ...this._initialAuthor(systemKey, agentKey),
      timestamp: Date.now(),
    });
    message.setWaiting(true);
    // The answer is still growing: its read-aloud button unlocks on settle.
    message.setStreaming(true);
    message.reasoning.start();
    message.startTurnTimer?.();
    message.reasoning.setStepSource(this._liveStepSource(contextId, message));
    this._transcript.follow();
    this._store.set({ streaming: true, stopping: false });
    void this._refreshConversations(); // the rail shows this chat as working

    // A dictated turn reads its answer back once the answer is settled. It
    // cannot read the token stream as it arrives: `run_streamed` emits every
    // assistant message of the run, including the narration before each tool
    // call, and only the last one survives into `final_output`. Speaking the
    // stream would read aloud the steps the message itself discards.
    const turn = {
      message, contextId, failed: false, finalText: "", spoken, done: false,
      // What identifies this turn to a snapshot: the request it was sent
      // (null text is a Continue), and that this page initiated it. `sent`
      // and `received` bracket window W1 - the send is on its way to the
      // turn registry until the first frame of the run comes back.
      request: text, resumes: text === null, sent: true, received: false,
      // Принятие отправки с листом блокнота: routed именно этого хода (кадр
      // приходит только на его сокете) - сервер взял сообщение, ход ещё
      // работает. Без колбэков ожидания нет (правка, повтор, Continue).
      ack: (onAccepted || onRefused) ? {
        contextId, text: visibleRequestText(text ?? ""), imagesCount: images?.length ?? 0,
        onAccepted, onRefused, done: false, accepted: false,
      } : null,
    };
    this._activeTurn = turn;
    // A turn that starts now owns the screen: an earlier answer is neither
    // kept nor adopted by the reads this turn will cause.
    this._liveAnswer = null;
    // The chat has a turn now: its working directory stays as it is.
    this._store.set({ workspaceLocked: true });
    try {
      this._connecting = true;
      try {
        this._connection = await ChatConnection.open(contextId);
      } finally {
        this._connecting = false;
      }
      this._bind(this._connection, turn);
      if (text === null) {
        // Continue has no message to carry the switch: it goes first.
        const { policyFilter } = this._store.get();
        if (policyFilter) this._connection.policyFilter(policyFilter);
        this._connection.resume();
      } else if (!this._connection.send(text, this._selection(), images, editOf, null, audio)) {
        throw new Error("Chat connection closed before the message could be sent");
      }
    } catch (error) {
      turn.failed = true;
      message.setFailed(error.message);
      this._settle(turn);
    }
  }

  /**
   * Send a button of a presented interface as the user's next turn.
   *
   * The page sends ids, the values the person chose and the revisions it is
   * looking at; the server re-checks all of them against the stored document
   * and composes the request. A refusal arrives as a typed `error` frame and
   * settles the waiting answer like any other failed turn.
   *
   * @param {{messageId: string, uiId: string, actionId: string, documentRevision: number,
   *   stateRevision: number, values: object, requestId: string}} fields
   * @returns {Promise<boolean>} false when nothing was sent
   */
  async submitUiAction(fields) {
    const { contextId, streaming, systemKey, agentKey } = this._store.get();
    if (!contextId || streaming || this._activeTurn) {
      toast("Wait for the current turn to finish.", { timeout: 4000 });
      return false;
    }
    this.stopSpeaking();
    this._transcript.retireContinue();
    this._transcript.collapsePlans();
    const message = this._transcript.add({
      role: "assistant",
      ...this._initialAuthor(systemKey, agentKey),
      timestamp: Date.now(),
    });
    message.setWaiting(true);
    message.setStreaming(true);
    message.reasoning.start();
    message.startTurnTimer?.();
    message.reasoning.setStepSource(this._liveStepSource(contextId, message));
    this._transcript.follow();
    const turn = {
      message, contextId, failed: false, finalText: "", spoken: false, done: false, submitted: false,
      // The request arrives with the server's own `ui_submitted` frame.
      request: null, resumes: false, sent: true, received: false,
    };
    this._activeTurn = turn;
    this._liveAnswer = null;
    this._store.set({ streaming: true, stopping: false, workspaceLocked: true });
    try {
      this._connecting = true;
      try {
        this._connection = await ChatConnection.open(contextId);
      } finally {
        this._connecting = false;
      }
      this._bind(this._connection, turn);
      if (!this._connection.uiAction(fields)) {
        throw new Error("Chat connection closed before the choice could be sent");
      }
    } catch (error) {
      turn.failed = true;
      message.setFailed(error.message);
      this._settle(turn);
      return false;
    }
    return true;
  }

  /** Where the next message runs, and under which policy filter. */
  _selection() {
    const { systemKey, agentKey, policyFilter, executionTarget, executionWorkdir } = this._store.get();
    // A chat on the server sends nothing: that is what the server does when the
    // metadata says nothing. A chat on a device names it, with its folder, so
    // the very first call of a freshly loaded page runs where the chip says.
    const onDevice = typeof executionTarget === "string" && executionTarget !== "" && executionTarget !== "cloud";
    // A folder the page does not know is left unsaid: an empty string means
    // "the device's own folder" to the server, and sending it would wipe the
    // folder this node was last worked in.
    const folder = typeof executionWorkdir === "string" ? executionWorkdir.trim() : "";
    return {
      system_key: systemKey,
      agent_key: agentKey,
      ...(policyFilter ? { policy_filter: policyFilter } : {}),
      ...(onDevice
        ? { execution_target: executionTarget, ...(folder ? { execution_workdir: folder } : {}) }
        : {}),
    };
  }

  /** The policy switch moved: the next turns, and the one running now, follow it. */
  setPolicyFilter(filter) {
    this._store.set({ policyFilter: filter });
    if (this._connection && !this._connection.policyFilter(filter)) this._lostTurn();
  }

  /**
   * The user pointed the chat at the server or at one of their devices, in a
   * folder (`core/devices/execution.py`). The page shows the choice at once; the
   * server is told over the turn's socket when there is one - so a running turn
   * and its tools follow it from the next call - and over REST otherwise.
   *
   * The two halves of the choice move separately, and that is the whole point:
   * a selection that names no folder (`{target}`) changes *where* the work
   * happens and keeps *which folder* that target was left in, while a selection
   * that names one (`{target, workdir}`) picks the folder on the target the chat
   * is already on. So `node -> Cloud -> node` comes back to the folder the user
   * chose, and the folder of one node never travels to another.
   */
  setExecutionTarget({ target, workdir }) {
    const state = this._store.get();
    const contextId = state.contextId;
    if (!contextId || typeof target !== "string") return;
    const named = typeof workdir === "string";
    // An un-named folder is looked up here, not left empty: the chip has to name
    // the folder the server will restore before the server has said so.
    const folder = named ? workdir : resolveWorkdir(state, target);
    this._store.set({
      executionTarget: target,
      executionWorkdir: folder,
      executionWorkdirs: withWorkdir(state.executionWorkdirs, target, folder),
    });
    if (this._connection?.executionTarget(target, named ? workdir : undefined)) return;
    void this._pushExecutionTarget(contextId, target, named ? workdir : undefined);
  }

  async _pushExecutionTarget(contextId, target, workdir) {
    try {
      const state = await api.setExecutionTarget(contextId, target, workdir);
      if (this._store.get().contextId === contextId) this._applyExecutionTarget(state);
    } catch (error) {
      toast(`Could not switch: ${error.message}`, { tone: "error" });
      // The choice was refused (a device that went away): show what is true.
      await this.refreshExecutionTarget(contextId);
    }
  }

  /** Where the chat on screen works, as the server has it: target, folder, devices. */
  async refreshExecutionTarget(contextId = this._store.get().contextId) {
    if (!contextId) return;
    try {
      const state = await api.executionTarget(contextId);
      if (this._store.get().contextId === contextId) this._applyExecutionTarget(state);
    } catch (error) {
      // An older server, a chat that is not there yet: the chips stay as they are.
      console.warn("Could not read where this chat works", error);
    }
  }

  /**
   * The folders remembered per target: what the page remembers, with a chat's
   * own metadata filling the targets the page has never been on.
   *
   * The page's map is the user's latest word - `setExecutionTarget` writes it
   * when they pick a folder, and it is kept in localStorage - while a chat's
   * metadata is the folder that chat last ran in, which can be much older. The
   * other way round, opening an old chat dragged the map back to that chat's
   * folder and, through the map, the localStorage and every later switch: the
   * user changed the node's folder to `/root`, opened another chat, and found
   * `/root/GridWorkspace/lightllm` back. A chat still fills the gaps, and an
   * empty folder never erases a remembered one.
   */
  _chatWorkdirs(metadata) {
    const workdirs = {};
    const stored = metadata?.execution_workdirs;
    if (stored && typeof stored === "object") {
      for (const [target, value] of Object.entries(stored)) {
        if (typeof value === "string" && value) workdirs[target] = value;
      }
    }
    const target = metadata?.execution_target;
    const folder = metadata?.execution_workdir;
    if (typeof target === "string" && target && typeof folder === "string" && folder) workdirs[target] = folder;
    // The user's own latest choice wins over any chat's older one.
    return { ...workdirs, ...this._store.get().executionWorkdirs };
  }

  /**
   * The server's answer about the target. It is the state afterwards, never an
   * echo of what was asked: a refused switch leaves the page on the truth.
   */
  _applyExecutionTarget(state) {
    if (!state || typeof state.target !== "string") return;
    const target = state.target;
    const fromServer = typeof state.workdir === "string" ? state.workdir : "";
    const workdirs = this._chatWorkdirs({
      execution_target: target,
      execution_workdir: fromServer,
      execution_workdirs: state.workdirs,
    });
    // Read through the memory, not straight off the answer: a node opens where
    // the user left it, not where an older chat's metadata says it was, and
    // whatever the next turn sends (`_selection`) is then the folder on screen.
    const folder = resolveWorkdir(
      { ...this._store.get(), executionTarget: target, executionWorkdirs: workdirs, executionWorkdir: fromServer },
      target,
    );
    this._store.set({
      executionTarget: target,
      executionWorkdir: folder,
      executionWorkdirs: withWorkdir(workdirs, target, folder),
      ...(Array.isArray(state.devices) ? { devices: state.devices } : {}),
    });
  }

  /** Answer a call the policy holds in this chat for the user's permission. */
  answerReview(approvalId, { approve, remember = false }) {
    if (!this._connection) {
      toast("This request is no longer waiting for an answer.", { tone: "error" });
      return;
    }
    if (!this._connection.answerReview(approvalId, { approve, remember })) this._lostTurn();
  }

  /**
   * The Stop button: the first press lets the agent finish its current step,
   * a second press - or `now` - stops it at once. Either way the turn is
   * recorded and Continue resumes it.
   */
  stop({ now = false } = {}) {
    this.stopSpeaking();
    if (this._connection && !this._connection.stop({ now })) this._lostTurn();
  }

  /** Silence whatever is being read aloud, wherever it was started from. */
  stopSpeaking() {
    this._speech.stop();
  }

  /** Toggle reading one message aloud - what the speaker button calls. */
  toggleSpeech(messageId) {
    if (this._speech.isActive(messageId)) {
      this._speech.stop();
      return;
    }
    const message = this._transcript.get(messageId);
    if (message?.text) this._speech.speak(messageId, message.text);
  }

  /** Start a fresh conversation and clear the transcript. */
  async startConversation() {
    // The chat on screen is still empty and in the project asked for: it is
    // the new chat. Another one would only pile up beside it, never written in.
    const { contextId: openId, conversations = [], activeProject: wanted, streaming, workspaceLocked } = this._store.get();
    const open = conversations.find((conversation) => conversation.id === openId);
    if (open && !open.message_count && !open.active && !streaming && !workspaceLocked && (open.project ?? null) === (wanted ?? null)) {
      return;
    }
    const intent = ++this._navigationIntent;
    // A new chat replaces the one on screen: the reader's place in it is kept
    // for the next time they come back.
    const leaving = this._store.get().contextId;
    if (leaving) this._rememberPlace(leaving);
    this._detach();
    this._voice?.cleanup();
    const state = this._store.get();
    const { systemKey, agentKey, activeProject, executionTarget, executionWorkdirs } = state;
    // The folder of the target on screen, from the memory when the chat did not
    // name one: a new chat opens where the user last worked, not at the folder
    // the node booted in.
    const executionWorkdir = resolveWorkdir(state, executionTarget);
    const onDevice = typeof executionTarget === "string" && executionTarget !== "" && executionTarget !== CLOUD;
    const conversation = await api.createConversation({
      system_key: systemKey,
      agent_key: agentKey,
      project_id: activeProject ?? null,
      // "New chat" is not a way back to the server: the choice the user made in
      // the chat on screen travels with the creation, so no first turn of the
      // new chat can run on the server by accident.
      ...(onDevice
        ? {
            execution_target: executionTarget,
            ...(executionWorkdir ? { execution_workdir: executionWorkdir } : {}),
          }
        : {}),
    });
    if (intent !== this._navigationIntent) return;
    this._store.set({
      contextId: conversation.id, rootId: conversation.id, resumable: false, hasAgentContext: false, compacting: false,
      chatWorkspace: conversation.workspace ?? null, workspaceLocked: false, reference: null,
      // A chat that has not run yet works where the user pointed it: the target
      // and the folders of its devices stay as they are (lib/execution.js).
      executionTarget, executionWorkdir, executionWorkdirs,
    });
    // What the server made of the choice: a device that went away during the
    // call leaves the new chat on the server, and the chip must say so.
    if (conversation.execution) this._applyExecutionTarget(conversation.execution);
    this._transcript.clear();
    // An empty transcript is this chat's: nothing to remember yet, and nothing
    // of the one it replaced.
    this._renderedId = conversation.id;
    this._shownCompactions = 0;
    await this._refreshConversations();
  }

  /**
   * Have the chat on screen work in directory `path`. A chat that already has
   * messages keeps its directory: a new chat opens in `path` instead.
   */
  async chooseWorkspace(path) {
    const { contextId, workspaceLocked } = this._store.get();
    if (!contextId || workspaceLocked) await this.startConversation();
    const id = this._store.get().contextId;
    const result = await api.setWorkspace(id, path);
    if (this._store.get().contextId === id) this._store.set({ chatWorkspace: result.workspace });
    await this._refreshConversations();
  }

  /**
   * Load a stored conversation, including its reasoning traces.
   * `keepSelection` keeps the agent picked on screen instead of the chat's own.
   */
  async openConversation(contextId, intent = null, options = {}) {
    // Новый вызов openConversation(id, { messageId }) и старый (id, intent, opts).
    if (intent && typeof intent === "object") {
      options = intent;
      intent = null;
    }
    const { keepSelection = false, messageId = null } = options ?? {};
    if (!contextId) return;
    if (intent === null) intent = ++this._navigationIntent;
    // The place the reader has in this chat, remembered when they left it, is
    // what the chat opens at - a chat is not a fresh page every time.
    const leaving = this._store.get().contextId;
    if (leaving && leaving !== contextId) this._rememberPlace(leaving);
    const place = this._places.get(contextId) ?? null;
    // Leaving a chat mid-turn only stops watching it: the turn runs on the
    // server and is replayed when the chat is opened again.
    this._detach();
    this._voice?.cleanup();
    // The pick shows at once: the row is selected and the transcript says it
    // is loading, rather than the old chat staying on screen meanwhile.
    this._store.set({ contextId, rootId: contextId });
    this._transcript.setLoading(true);
    // An opening is a read like any other: it takes the newest generation.
    // A resync of this same chat that answers first is newer, and this older
    // answer must not draw over the snapshot it put on screen.
    const read = this._claimRead();
    let payload;
    try {
      payload = await this._fetchConversation(contextId, { supersede: true });
    } catch (error) {
      if (intent === this._navigationIntent && this._store.get().contextId === contextId) {
        this._transcript.setLoading(false);
        this._transcript.clear();
        this._renderedId = null;
        this._shownCompactions = 0;
        this._store.set({ resumable: false });
      }
      throw error;
    }
    if (!payload || !this._ownsRead(read)) {
      // Another navigation took over, or a newer read of this chat answered
      // first: the screen is not this answer's to draw. The newer read ends
      // the loading state when it settles the screen (see `_reconcile`).
      return;
    }
    this._transcript.setLoading(false);
    // A conversation remembers what was pinned when it ran, including "nothing".
    const selection = keepSelection
      ? {}
      : { systemKey: payload.metadata?.system_key ?? null, agentKey: payload.metadata?.agent_key ?? null };
    // Where this chat works (core.factory.execution). A chat that names no
    // target - one made before the choice existed, or one that never left the
    // server - does not drag the user back onto the server: the target on
    // screen stays, and the next turn records it with the chat. Its folder is
    // read through the page's memory first, so opening a chat never undoes the
    // folder the user chose a moment ago in another one (lib/execution.js).
    const metadata = payload.metadata ?? {};
    const previous = this._store.get();
    const named = typeof metadata.execution_target === "string" && metadata.execution_target !== "";
    const executionTarget = named ? metadata.execution_target : previous.executionTarget || CLOUD;
    const executionWorkdirs = this._chatWorkdirs(metadata);
    const executionWorkdir = resolveWorkdir(
      {
        ...previous,
        executionTarget,
        executionWorkdirs,
        executionWorkdir: typeof metadata.execution_workdir === "string" ? metadata.execution_workdir : "",
      },
      executionTarget,
    );
    this._store.set({
      contextId: payload.id,
      rootId: payload.root ?? payload.id,
      ...selection,
      hasAgentContext: Boolean(payload.metadata?.routed_agent),
      chatWorkspace: payload.metadata?.workspace ?? null,
      // Where this chat works (core.factory.execution): its own choice, kept
      // with the chat, not the one the previous chat was on - and painted from
      // the metadata this read carried, so the chip names it before any other
      // request answers. A field left out of the metadata whitelist
      // (web_chat/views.py) read as "Cloud" here until the execution endpoint
      // landed, which is how a chat on a node looked like a chat on the server -
      // and a chat with no target of its own keeps the one on screen, so
      // switching chats does not cost the user their node.
      executionTarget,
      executionWorkdir,
      executionWorkdirs,
      // A reference-only target keeps its source link on screen (ui/reference-banner.js).
      reference: payload.metadata?.migration?.action === "context.reference_bootstrap"
        ? payload.metadata.migration
        : null,
      workspaceLocked: payload.messages.length > 0 || Boolean(payload.active_turn),
      compacting: this._compactingId === payload.id,
      queue: payload.pending ?? [],
    });
    // From here on, the places read off the screen belong to this chat.
    this._renderedId = payload.id;
    this._shownCompactions = countCompactions(payload.messages);
    this._transcript.render(payload.messages, { loadStep: this._stepLoader(payload.id), reveal: !place, place });
    // Переход из поиска к конкретному сообщению: прокрутка, фокус и
    // подсветка. Если сообщения в ветке уже нет — чат всё равно открыт,
    // а читатель получает понятное уведомление вместо пустого экрана.
    if (messageId) {
      const found = this._transcript.focusMessage
        ? this._transcript.focusMessage(messageId)
        : Boolean(this._transcript.byMessageId?.(messageId));
      if (!found) {
        toast(
          "That message is no longer in this chat — it may have been compacted, edited in another branch or deleted.",
          { tone: "attention", timeout: 7000 },
        );
      }
    }
    this._syncResumable();
    // The saved plan of the chat, before any live plan step of a new turn.
    void this._showStoredPlan(payload.id);
    // The agent kept working while the page was away: pick the turn back up,
    // without moving a reader who is not at the end of a resumed chat.
    if (payload.active_turn && this._ownsRead(read)) {
      await this._attachToRunningTurn(payload.id, payload.active_turn, { reveal: !place, stored: payload.messages });
    }
    // The devices a chat may switch to are the ones connected now: read once
    // the chat is on screen, so the target chip names them.
    void this.refreshExecutionTarget(payload.id);
  }

  /**
   * Remember where the reader is in *contextId*, so reopening that chat puts
   * them back there. Failing to read a place (no layout: a hidden pane) forgets
   * the old one instead of restoring a guess.
   */
  _rememberPlace(contextId) {
    // Only the chat on screen has a place to read: while another chat is still
    // being fetched, the id in the store is ahead of the transcript, and reading
    // the screen for it would hand this chat the position of the one before.
    if (contextId !== this._renderedId) return;
    const place = this._transcript.place?.() ?? null;
    this._places.delete(contextId);
    if (!place) return;
    this._places.set(contextId, place);
    // Bounded: a session reads a handful of chats, not an unbounded archive.
    while (this._places.size > 40) this._places.delete(this._places.keys().next().value);
  }

  /** Stop following the turn on screen without stopping the agent. */
  _detach() {
    // Another chat is taking the screen: a read still in flight for this one
    // must not draw its answer over it, its live bubble is gone with it, and a
    // resync it scheduled is not about the chat that is coming.
    this._liveAnswer = null;
    this._cancelResume();
    this._syncAbort?.abort();
    // The generation a read is checked against: a read that started before this
    // transition - even for the very chat being opened again (A -> B -> A) -
    // is older than the screen and must not be drawn.
    this._syncSeq += 1;
    // Ход уходит с экрана, не дождавшись принятия: исход отправки с листом
    // неопределён - ожидание снимаем, черновик того контекста не стираем.
    const detached = this._activeTurn;
    if (detached?.ack) this._refuseSend(detached.ack, { contextId: detached.contextId, reason: "detached", uncertain: true });
    if (detached) this._finishStreamAcks(detached.contextId, { reason: "detached", uncertain: true });
    if (!this._activeTurn && !this._connection) return;
    this._connection?.close();
    this._connection = null;
    this._activeTurn = null;
    this._store.set({ streaming: false });
  }

  /** Forget a chat; if it is the one on screen, move to the newest other one. */
  async deleteConversation(contextId) {
    const intent = ++this._navigationIntent;
    await api.deleteConversation(contextId);
    this._places.delete(contextId);
    if (intent !== this._navigationIntent) return;
    if (contextId === this._store.get().contextId) {
      this._detach();
      this._store.set({ contextId: null, hasAgentContext: false, reference: null });
      this._transcript.clear();
      this._renderedId = null;
      this._shownCompactions = 0;
    }
    await this._refreshConversations();
    const next = this._store.get().conversations[0];
    if (intent === this._navigationIntent && !this._store.get().contextId && next) await this.openConversation(next.open_id ?? next.id);
  }

  async renameConversation(contextId, title) {
    await api.renameConversation(contextId, title);
    await this._refreshConversations();
  }

  /**
   * Attach to a turn already running on the server and replay it in place.
   *
   * `reveal` is the explicit way in (a chat was just opened, or just sent):
   * the newest message is shown. A resync attaches without moving the reader,
   * who may be reading further up - and an answer this page was already
   * streaming keeps its text until the server's snapshot replaces it.
   */
  async _attachToRunningTurn(contextId, { message: userText, resumes, elapsed_ms: elapsedMs }, { reveal = true, stored = null } = {}) {
    // One turn per chat. A second attach to a chat this page already follows
    // would stack another request and answer under it, open a second socket
    // and leave the first one open - the turn on screen already is that turn.
    if (this._activeTurn?.contextId === contextId) return;
    const last = this._transcript.last();
    // The answer this page was streaming into when it went away is this same
    // turn, still on screen: the snapshot refills that bubble instead of
    // stacking a second one under the request. A stored message has an id; a
    // live one does not yet.
    const rebuild = last?.role === "assistant" && !last.messageId ? last : null;
    if (!rebuild) {
      if (resumes) {
        if (last?.role !== "marker") this._transcript.add({ role: "user", kind: "continuation", timestamp: Date.now() - elapsedMs }, { reveal });
      } else if (!(last?.role === "user" && visibleRequestText(last.text) === visibleRequestText(userText))) {
        this._transcript.add({ role: "user", content: userText, timestamp: Date.now() - elapsedMs }, { reveal });
      }
    } else {
      // The kept answer is on screen, but the request ahead of it may not be:
      // the read that carried the answer over was taken in window W2 (the
      // turn registers before its user message is written) or W1 (the server
      // does not know the turn yet), and the thread it rendered holds no
      // trace of the request. The turn's own request goes back in front of
      // the answer - exactly once: never duplicated when the bubble is
      // already held there, already stored in the thread, or drawn by this
      // very attach.
      const request = this._transcript.requestOf(rebuild);
      const same = request
        && (resumes
          ? request.kind === "continuation"
          : visibleRequestText(request.text) === visibleRequestText(userText))
        ? request : null;
      // Without the stored thread to ask, a stored request ahead of the
      // answer is the closest thing to one; with it, the thread decides.
      const already = same && (!same.messageId || stored === null) ? same : null;
      if (!already && !this._userTurnAlreadyStored(userText, stored)) {
        this._transcript.addBefore(rebuild, resumes
          ? { role: "user", kind: "continuation", timestamp: Date.now() - elapsedMs }
          : { role: "user", content: userText, timestamp: Date.now() - elapsedMs }, { reveal });
      }
    }
    this._transcript.retireContinue();
    const message = rebuild
      ?? this._transcript.add({ role: "assistant", ...this._storeAuthor(), timestamp: Date.now() - elapsedMs }, { reveal });
    message.setWaiting(true);
    message.setStreaming(true);
    message.reasoning.start(elapsedMs);
    message.startTurnTimer?.(elapsedMs);
    message.reasoning.setStepSource(this._liveStepSource(contextId, message));
    if (reveal) this._transcript.scrollToBottom(true);
    // A following reader lands at the end at once, without waiting a frame.
    else this._transcript.scrollToBottom();
    this._store.set({ streaming: true });

    // The snapshot's token frame carries the whole answer so far, so it
    // replaces this bubble's text instead of being appended to it - but only
    // when it arrives: clearing it here would blank a reader's screen for the
    // round trip and drop the place they were reading.
    const turn = {
      message, contextId, failed: false, finalText: "", spoken: false, done: false,
      snapshot: Boolean(rebuild),
      // What identifies the turn the page attached to: the request the server
      // says it runs. This page did not send it, so window W1 does not apply.
      request: userText, resumes: Boolean(resumes), sent: false, received: false,
    };
    this._activeTurn = turn;
    // This turn owns the bubble now: a read that follows may adopt it in place.
    this._liveAnswer = null;
    try {
      this._connecting = true;
      let connection;
      try {
        connection = await ChatConnection.open(contextId);
      } finally {
        this._connecting = false;
      }
      // Another turn took the screen while the socket opened: this one's
      // frames belong to nobody, and leaving it open would stream into a bubble
      // the newer turn no longer shows.
      if (this._activeTurn !== turn) {
        connection.close();
        return;
      }
      this._connection = connection;
      this._bind(this._connection, turn);
      this._connection.attach();
    } catch (error) {
      turn.failed = true;
      message.setFailed(error.message);
      this._settle(turn);
    }
  }

  // -- streaming ---------------------------------------------------------
  _bind(connection, turn) {
    const { message } = turn;
    /**
     * A frame is only this turn's while this turn is the one on screen. A
     * socket that was closed for a resync, a stop or a newer turn can still
     * deliver what was already in flight; painting it would put one turn's
     * text, steps or status into another's bubble.
     */
    const live = (handler) => (payload) => {
      if (this._activeTurn !== turn || this._connection !== connection) return;
      // The server has spoken about this turn: it is out of window W1, and a
      // snapshot without it means the turn has ended, not that it is still
      // being registered.
      turn.received = true;
      handler(payload);
    };
    /**
     * A content frame stops being this turn's once the server has refused it.
     * What was already in flight between `error` and `done` - text, reasoning,
     * a step - would otherwise be appended to an answer that reads as failed.
     */
    const liveContent = (handler) => live((payload) => {
      if (turn.failed) return;
      handler(payload);
    });
    connection
      .on("token", liveContent(({ content }) => {
        // An attaching page is sent the answer it missed as one frame: it
        // states what the bubble shows, so it replaces rather than repeats.
        if (turn.snapshot) {
          turn.snapshot = false;
          message.setText(content);
        } else message.appendText(content);
        this._transcript.follow();
      }))
      // The streamed text was narration before an action; the trace now holds it.
      .on("answer_reset", liveContent(() => message.setText("")))
      .on("final_output", liveContent(({ content }) => {
        turn.finalText = content;
        message.setText(content);
        this._transcript.follow();
      }))
      .on("routed", live(({ agent_name: agentName, author_key: authorKey, system, agent }) => {
        message.setAuthor(agentName, authorKey || (system && agent ? system + "/" + agent : ""));
        // Принятие отправки с листом: кадр несёт только маршрут, но приходит
        // он на сокете именно того хода, который начал отправку (live выше
        // отсекает чужие), а контекст записи сверяем с ходом.
        if (turn.ack && turn.ack.contextId === turn.contextId) this._acceptSend(turn.ack, { via: "routed" });
      }))
      // The model that actually answers this turn. A request the first model
      // cannot take (a picture it does not see, a route that fails) is served by
      // the next one: the switch is shown instead of leaving the answer's model
      // a guess. Only the turn's own stream names it (web_chat/observer.py).
      // Живой кадр целиком: extras (provider/label/effort), когда сервер их знает.
      .on("model", live((frame) => message.setModel(frame)))
      // The server's own count of the running turn: a page that attaches
      // starts its clocks from this frame, not from the history it read first.
      .on("attached", live(({ elapsed_ms: elapsedMs }) => {
        message.reasoning.setElapsed(elapsedMs);
        // Re-anchor the turn clock to the server's count at this attach.
        message.startTurnTimer?.(elapsedMs);
      }))
      // The turn changed files: its request now offers Restore.
      .on("checkpoint", live(({ turn_id: turnId, files }) => {
        this._transcript.requestOf(message)?.setCheckpoint({ turn_id: turnId, files });
      }))
      // A message sent while the agent works: how it is delivered, the queue,
      // and - delivered at a step - its place in the thread.
      .on("delivery", ({ id, delivery, decided_by: decidedBy }) => {
        const how = { now: "The agent stops and takes it now", next_step: "The agent reads it at its next step", after_turn: "It waits until the agent finishes" }[delivery];
        toast(decidedBy === "user" ? how : `${how} (decided: ${decidedBy})`, { timeout: 4000 });
        // Сервер первым называет принятую позицию id; записи ожидания идут
        // по порядку отправки, поэтому id достаётся самой ранней без id.
        // Окончательное подтверждение - следующий кадр queue по этому id.
        if (id && this._connection === connection) {
          const entry = this._sendAcks.find((candidate) => !candidate.deliveryId);
          if (entry) entry.deliveryId = id;
        }
      })
      .on("queue", ({ items }) => {
        this._store.set({ queue: items });
        // Принятие сообщения во время работы агента: позиция с id из кадра
        // delivery И точно совпадающие видимый текст и число картинок.
        // Несовпадение оставляет черновик нетронутым (исход неопределён).
        for (const item of items ?? []) {
          if (!item?.id) continue;
          const entry = this._sendAcks.find((candidate) => candidate.deliveryId === item.id);
          if (entry && this._sendMatches(entry, item)) this._acceptSend(entry, { via: "delivery", delivery: item.delivery });
        }
      })
      .on("policy_review", ({ ok }) => {
        if (!ok) toast("This request is no longer waiting for an answer.", { tone: "error" });
      })
      // Where this chat works, as the server now has it: the answer to a
      // switch, its devices included - whether the switch was accepted or not.
      .on("execution_target", (state) => {
        // Only the chat on screen takes a repaint: a frame of a connection the
        // page has already left belongs to another chat, and applying it would
        // put that chat's node and folder on this one's chips.
        if (this._connection !== connection) return;
        this._applyExecutionTarget(state);
      })
      .on("steered", live(({ id, text, images }) => {
        this._transcript.addBefore(message, { role: "user", content: text, images: images ?? [], timestamp: Date.now() });
        // Сообщение дочитано на шаге: серверный id той же позиции очереди -
        // принятие без ожидания кадра queue. Без id сверяемся по содержимому
        // только для записей, ещё не получивших id из delivery.
        const entry = id
          ? this._sendAcks.find((candidate) => candidate.deliveryId === id)
            ?? this._sendAcks.find((candidate) => !candidate.deliveryId && this._sendMatches(candidate, { id, text, images }))
          : null;
        if (entry) this._acceptSend(entry, { via: "steered" });
      }))
      // An image the model generated, shown as soon as it arrives.
      .on("image", liveContent(({ url }) => {
        message.addImage(url);
        this._transcript.follow();
      }))
      // The answer presented a checked interface (web_chat/ui_document.py):
      // it joins the answer now, and is stored with it at the end of the turn.
      .on("ui", liveContent(({ ui }) => {
        message.addUiBlock?.(ui);
        this._transcript.follow();
      }))
      // A button of an interface became the user's turn. The sentence and its
      // provenance are the server's (composed from the stored document), so
      // the request bubble is added from this frame, never from local text.
      .on("ui_submitted", live(({ text: submitted, origin, duplicate }) => {
        // The server stored the values and, for a new press, started the turn:
        // tell the widget the revision it now holds and that its button is done.
        this._transcript.acknowledgeUi?.(origin?.message_id, origin?.ui_id, {
          stateRevision: origin?.state_revision,
          sent: true,
        });
        if (duplicate) {
          // This press was already honoured (a retry after a dropped socket):
          // the turn it started is elsewhere, so show nothing new.
          this._transcript.drop(turn.message);
          toast("This choice was already sent.", { timeout: 4000 });
          turn.duplicate = true;
          turn.done = true;
          this._settle(turn);
          return;
        }
        turn.submitted = true;
        turn.request = submitted;
        // The request is drawn once: a rebuild that restored this turn's
        // request ahead of the answer (window W2) already holds it.
        const request = this._transcript.requestOf(turn.message);
        if (request && !request.messageId && (request.text ?? "") === (submitted ?? "")) return;
        this._transcript.addBefore(turn.message, {
          role: "user",
          content: submitted,
          origin: origin ?? null,
          timestamp: Date.now(),
        });
        this._transcript.follow();
      }))
      // A button press was refused (schema, stale, busy, or the turn could not
      // start). This socket exists for that one press, so settle it here; the
      // conversation's own running turn is not touched.
      .on("ui_refused", ({ content, message_id: messageId, ui_id: uiId, values, state_revision: stateRevision }) => {
        // A stale refusal also carries the values the server holds, so the
        // widget adopts them instead of keeping a choice that lost the race.
        this._transcript.acknowledgeUi?.(messageId, uiId, { failed: true, values, stateRevision });
        if (turn !== this._activeTurn) return;
        turn.failed = true;
        turn.spoken = false;
        turn.done = true;
        message.setFailed(content ?? "The choice was not sent.");
        this._settle(turn);
      })
      // The full list is a step in the trace; the toast makes sure it is seen once.
      .on("tool_issues", ({ system, agent, agent_name: agentName, summary }) => {
        const key = `${system}/${agent}`;
        if (this._warnedAgents.has(key)) return;
        this._warnedAgents.add(key);
        toast(`${agentName}: ${summary.length} tool problem(s), calls may fail. ${summary[0]}`, { tone: "error", timeout: 12000 });
      })
      .on("step", liveContent(({ step }) => {
        message.reasoning.upsert(step);
        // Narration and tool titles are public events too: the message keeps
        // them when the trace folds, the answer replaces the stream, or the
        // page attaches again and the stored events replay them.
        message.observeStep(step);
        this._transcript.follow();
      }))
      // A typed public event of the running turn, when the server sends one.
      .on("event", liveContent(({ event }) => message.applyEvent(event)))
      .on("step_removed", liveContent(({ id }) => message.reasoning.remove(id)))
      .on("reasoning", liveContent(({ id, delta }) => {
        message.reasoning.appendReasoning(id, delta);
        this._transcript.follow();
      }))
      // The first Stop was accepted: the agent is finishing its current step.
      .on("stopping", live(() => this._store.set({ stopping: true })))
      // The turn ended early and was recorded; Continue resumes it.
      .on("interrupted", live(({ content, interruption }) => {
        turn.spoken = false;
        turn.interrupted = true;
        // The final failure's text rides along: the error frame that preceded
        // this one carried it (redacted); outside the folded trace is where
        // the reader looks for why the turn stopped.
        message.setInterrupted(interruption, { summary: content, resumable: interruption.resumable, error: turn.errorText ?? "" });
      }))
      // The conversation was pinned to another Grid version, system
      // configuration or runtime and has been re-pinned to this one: the turn
      // goes on, so this is a quiet line, not an error. Keyed on the typed
      // code (`revision.*`), never on the sentence.
      .on("revision_notice", live(({ code, content }) => {
        message.addRevisionNotice({ code, content });
      }))
      .on("error", live(({ content, code }) => {
        turn.failed = true;
        turn.spoken = false;
        // A real incompatibility keeps the turn refused; the client can still
        // carry the conversation into a new chat on the current configuration.
        if (isRevisionCode(code)) {
          message.setRevisionRefusal(content, {
            code,
            onContinue: () => void this.continueInNewChat("tail"),
          });
        } else {
          turn.errorText = content;
          message.setFailed(content);
        }
      }))
      .on("busy", live(({ content }) => {
        turn.failed = true;
        message.setFailed(content);
      }))
      .on("done", live(({ duration_ms: durationMs, stopped, detached, tokens_in: tokensIn, tokens_out: tokensOut, tokens_missing: tokensMissing, generations_known: generationsKnown, context_tokens: contextTokens, final_tokens_in: finalTokensIn, final_tokens_out: finalTokensOut, final_usage_state: finalUsageState }) => {
        // The turn is over. Only this frame says so: a socket that goes quiet
        // leaves the turn as the server still has it, to be attached again.
        turn.done = true;
        // A turn the user stopped themselves has no answer to announce.
        turn.stopped = Boolean(stopped);
        // The size of the context the turn ended with, beside its actions.
        message.setContextTokens(contextTokens ?? null);
        // Финальная генерация ответа — свой счётчик реплики, отдельно от итога хода выше.
        message.setFinalTokens?.(finalTokensIn ?? null, finalTokensOut ?? null, finalUsageState ?? null);
        // The turn clock stops here, at the server's total for the turn.
        message.finishTurnTimer?.(durationMs);
        // Серверный итог хода — правда и для detached-пути: без него settle
        // пересчитал бы итог по строкам и shared-копии сложились бы повторно.
        const turnUsage = { tokensIn: tokensIn ?? 0, tokensOut: tokensOut ?? 0, tokensMissing: tokensMissing ?? 0, generationsKnown: generationsKnown ?? 0 };
        if (detached) {
          // The turn finished before we could attach: show what was stored.
          turn.detached = true;
          message.reasoning.finish(durationMs, this._transcript.isFollowing(), turnUsage);
          this._settle(turn);
          return;
        }
        message.reasoning.finish(durationMs, this._transcript.isFollowing(), turnUsage);
        turn.finished = true;
        this._settle(turn);
        if (!turn.failed && !stopped && !message.text) {
          // The run ended on tool calls with no closing message. The trace above
          // shows what happened; the body must not just sit there empty.
          message.setNotice("The agent finished this turn without a written answer.");
          return;
        }
        if (turn.spoken && !turn.failed && !stopped && message.text) {
          this._speech.speak(message.id, message.text);
        }
      }))
      .onClose(() => this._settle(turn));
  }

  /** Idempotent: `done` and the socket closing both land here. */
  _settle(turn, { reconcile = true } = {}) {
    if (!this.isStreaming || turn !== this._activeTurn) return;
    this._store.set({ streaming: false, stopping: false });
    turn.message.setWaiting(false);
    // The turn is over: the final answer can now be read aloud.
    turn.message.setStreaming(false);
    // No `done` and the socket closed anyway: the turn may still be running
    // on the server, so its trace stays live until the page attaches again
    // (resumeLive) and either finds it running or finds it stored.
    if (turn.done && !turn.finished) {
      turn.finished = true;
      turn.message.reasoning.finish(undefined, this._transcript.isFollowing());
      // No server total reached this settle: freeze at the page's own count
      // (a total from `done` above is kept, not overwritten).
      turn.message.finishTurnTimer?.(undefined);
    }
    // A turn that never got sent ends on screen here: freeze its clock too.
    // A socket lost without `done` is not this case — the turn may still be
    // running and the page attaches again, re-anchoring the same clock.
    if (turn.failed && !turn.done) turn.message.finishTurnTimer?.(undefined);
    this._transcript.follow();
    this._connection?.close();
    this._connection = null;
    this._activeTurn = null;
    // The answer was streamed here, not read from the server: the stored
    // conversation has it only once the run returned. The read that follows
    // keeps this bubble instead of redrawing the thread without it - and the
    // request ahead of it with it, while the thread holds neither (W1/W2).
    if (!turn.failed && !turn.message.messageId) {
      this._liveAnswer = {
        contextId: turn.contextId,
        message: turn.message,
        settled: Boolean(turn.done),
        request: this._transcript.requestOf(turn.message) ?? null,
      };
    }
    // Непринятая отправка с листом к концу хода: ожидание снимается как
    // отказ (исход неопределён без кадра done), черновик не стирается.
    // Сообщения во время работы - последний шанс точно найти их в очереди
    // сервера по delivery id, иначе тоже отказ.
    if (turn.ack) this._refuseSend(turn.ack, { contextId: turn.contextId, uncertain: !turn.done, reason: turn.failed ? "failed" : "unconfirmed" });
    this._finishStreamAcks(turn.contextId, { uncertain: !turn.done });
    turn.onSettled?.();
    // The user's own counts may have moved; the page refreshes its badge.
    // `answer` is true only for a turn that ended with something to read: a
    // failed, stopped or interrupted one says its own thing on screen
    // (ui/alerts.js announces the answers).
    document.dispatchEvent(new CustomEvent("grid:turn-settled", {
      detail: {
        contextId: turn.contextId,
        answer: Boolean(turn.done) && !turn.failed && !turn.stopped && !turn.interrupted,
        text: turn.message.text ?? "",
      },
    }));
    // The newest answer now offers "Continue in new chat"; earlier ones do not.
    this._transcript.refreshContinueInNewChat?.();
    this._syncResumable();
    void this._refreshConversations();
    // A failed turn stores no answer, so reconciling would re-render the
    // transcript without it and wipe the error the reader has to see. But the
    // turn may have compacted the session before it started or while it ran
    // (a prompt-too-long retry), and the marker that compaction wrote into
    // the stored thread must still reach the screen: it is inserted in
    // place, the error stays where it is.
    if (reconcile && !turn.failed) void this._reconcile(turn.contextId, { force: turn.detached });
    else if (reconcile) void this._syncCompactionMarkers(turn.contextId);
  }

  /**
   * Take the generation of a read that may draw on screen, aborting the older
   * one. Reads run concurrently - an opening, a resync, a reconcile after a
   * turn - and the screen belongs to the newest of them, under the navigation
   * it was started in (`_ownsRead`). `_detach` moves the generation on as well,
   * so an answer from before a transition is never drawn.
   * @param {?AbortController} abort the caller's own request, if it has one
   * @returns {{seq: number, intent: number, contextId: ?string}} the read
   */
  _claimRead(abort = null) {
    this._syncAbort?.abort();
    this._syncAbort = abort;
    return {
      seq: ++this._syncSeq,
      intent: this._navigationIntent,
      contextId: this._store.get().contextId,
    };
  }

  /** Is *read* still the newest one, for the chat and navigation on screen? */
  _ownsRead(read) {
    return read.seq === this._syncSeq
      && read.intent === this._navigationIntent
      && read.contextId === this._store.get().contextId;
  }

  /**
   * The runtime may post-process a turn (memory writes, trimming). Re-render
   * only when the stored conversation no longer matches what is on screen, so
   * an expanded reasoning panel is not collapsed for no reason.
   *
   * A read never draws over a turn this page is still following: the stored
   * conversation cannot contain its answer yet, so rendering that history
   * would erase the live one. Reads also race each other - a newer read makes
   * an older answer stale, and the older one is dropped rather than drawn.
   * A read is also older than any transition: the chat it asked for may be the
   * one on screen again (A -> B -> A) without being the same screen.
   * @returns {Promise<?object>} the conversation read, or null when this read
   *   did not settle the screen - unreadable, numbered out by a newer read, or
   *   overtaken by a transition. Null is what makes a resync retry.
   */
  async _reconcile(contextId, { force = false } = {}) {
    if (contextId !== this._store.get().contextId) return null;
    if (!this._transcript) return null;
    const abort = new AbortController();
    // This read is the newest one: it supersedes the one before it, and it is
    // bound to the navigation it started in. The chat id alone cannot tell A
    // from A-after-B: the reader may come back to the same chat while this
    // answer is still on its way.
    const read = this._claimRead(abort);
    const turnAtRead = this._activeTurn;
    try {
      // Null when the reader moved to another chat while it loaded.
      const payload = await this._fetchConversation(contextId, { signal: abort.signal });
      if (!payload) return null;
      // A newer read took over while this one was in flight; or the screen
      // went through another navigation and came back to this chat; or it is
      // another chat now. Either way this answer predates the screen it would
      // be drawn on. Not a reason to call the screen settled: if that newer
      // read fails, a resync retries. A forced read still owes the screen one
      // thing: the compaction markers the thread gained (a manual compact, a
      // deleted message) must not stay unseen until the next turn.
      if (!this._ownsRead(read)) {
        if (force) this._insertCompactionMarkers(payload);
        return null;
      }
      // The newest read settles this chat: whatever an opening of it was
      // showing as loading is over, drawn or attached by this pass.
      this._transcript.setLoading(false);
      // The turn on screen already has everything; its history cannot add to
      // it, and drawing the stored thread would cut the answer off mid-word.
      if (this._activeTurn?.contextId === contextId) {
        this._store.set({ queue: payload.pending ?? [], hasAgentContext: Boolean(payload.metadata?.routed_agent) });
        // The running turn's history cannot be drawn over its live answer,
        // but a forced read still owes the thread its new compaction markers.
        if (force) this._insertCompactionMarkers(payload);
        return payload;
      }
      // A turn that was on screen when the read started ended meanwhile: its
      // own settle reconciles, with a read newer than this one.
      if (turnAtRead) return payload;
      // The answer this page streamed is not in the stored conversation (a
      // running turn, or a write that has not landed yet): it is adopted in
      // place, not redrawn from a history that lacks it.
      const keep = this._answerToKeep(contextId, payload);
      // The request of the same turn rides along with the kept answer while
      // the snapshot holds neither: window W2 carries a running turn whose
      // user message is not written yet, and W1 is the page's own entirely.
      // A render that kept the answer but dropped the request would answer a
      // message the reader cannot see any more.
      const request = keep ? this._keptRequest(contextId, payload) : null;
      const keeps = keep ? (request ? [request, keep] : [keep]) : null;
      // Same messages on screen: only take their ids and versions, so an
      // expanded reasoning panel stays as it is.
      if (keep || force || !this._transcript.adopt(payload.messages)) {
        // A resync is not an opening: the reader keeps their place unless the
        // stream was being followed (a following reader still lands at the end).
        this._renderedId = payload.id;
        this._shownCompactions = countCompactions(payload.messages);
        this._transcript.render(payload.messages, { loadStep: this._stepLoader(payload.id), reveal: false, keep: keeps });
      }
      // The stored conversation now shows its own answer (or never will): the
      // bubble that was held on screen is not needed any more.
      if (!keep) this._liveAnswer = null;
      this._store.set({ queue: payload.pending ?? [], hasAgentContext: Boolean(payload.metadata?.routed_agent) });
      this._transcript.refreshContinueInNewChat?.();
      this._syncResumable();
      // The queue started the next waiting message: follow that turn too.
      if (payload.active_turn && !this.isStreaming) {
        await this._attachToRunningTurn(payload.id, payload.active_turn, { reveal: false, stored: payload.messages });
      }
      return payload;
    } catch (error) {
      if (error?.name === "AbortError") return null; // a newer read took over
      console.warn("Could not reconcile the conversation", error);
      return null;
    } finally {
      if (this._syncAbort === abort) this._syncAbort = null;
    }
  }

  /**
   * Bring the compaction markers of the stored thread onto the screen without
   * re-rendering it.
   *
   * A failed turn is not reconciled: the stored conversation holds no answer
   * for it, and a full render would wipe the error the reader has to see.
   * Yet that turn may have compacted the agent's session before it started
   * or while it ran (a prompt-too-long retry), and the marker the compaction
   * left in the stored thread has to be shown anyway - it is inserted in
   * place, before the turn's own live bubbles, which is where the stored
   * thread keeps it.
   * @returns {Promise<?object>} the conversation read, or null when this read
   *   did not settle the screen
   */
  async _syncCompactionMarkers(contextId) {
    if (contextId !== this._store.get().contextId || this._renderedId !== contextId || !this._transcript) return null;
    const abort = new AbortController();
    const read = this._claimRead(abort);
    try {
      const payload = await this._fetchConversation(contextId, { signal: abort.signal });
      if (!payload || !this._ownsRead(read)) return null;
      this._insertCompactionMarkers(payload);
      return payload;
    } catch (error) {
      if (error?.name !== "AbortError") console.warn("Could not sync the compaction markers", error);
      return null;
    } finally {
      if (this._syncAbort === abort) this._syncAbort = null;
    }
  }

  /**
   * Insert the compaction markers *payload*'s thread holds that the screen
   * lacks. Markers are only ever appended to a thread and every full render
   * recounts them (`_shownCompactions`), so the missing ones are always the
   * newest; they land before the live bubbles trailing the thread - a failed
   * turn's request and error - which is where the stored thread keeps them.
   */
  _insertCompactionMarkers(payload) {
    if (!payload || this._renderedId !== payload.id || !this._transcript) return;
    const stored = (Array.isArray(payload.messages) ? payload.messages : [])
      .filter((message) => message?.kind === "compaction");
    const missing = stored.slice(this._shownCompactions);
    if (!missing.length) return;
    const anchor = this._transcript.last();
    for (const message of missing) {
      const marker = {
        role: "marker",
        kind: "compaction",
        timestamp: message.timestamp ?? message.compaction?.timestamp ?? null,
        compaction: message.compaction ?? null,
      };
      if (anchor && !anchor.messageId) this._transcript.addBefore(anchor, marker);
      else this._transcript.add(marker, { reveal: false });
    }
    this._shownCompactions = stored.length;
  }

  /**
   * The live answer bubble a read must carry over, or null when the stored
   * conversation already has the answer.
   *
   * The server writes the user's request when a turn starts and the answer
   * when the run returns (`core/factory/turns.py`): `run_output_text` always
   * hands one back, an explicit note when the run ended on tool calls, so a
   * returned run stores an assistant message. Only a stopped or interrupted
   * run stores none - and a failed turn is not reconciled at all.
   *
   * The bubble is identified by the turn the server is still running
   * (`active_turn`), not by the role of the last stored message: a write may
   * simply not have landed yet, and then the thread still ends on the request.
   */
  _answerToKeep(contextId, payload) {
    const kept = this._liveAnswer;
    if (!kept || kept.contextId !== contextId) return null;
    const handle = kept.message;
    // Adopted into the stored thread, or no longer the trailing message.
    if (handle.messageId || this._transcript.last() !== handle) return null;
    // A turn is running. It is the turn this bubble answers while its request
    // is the one the server says it runs - and the request is what tells the
    // turn this page saw from the one the queue may have started meanwhile.
    // The thread cannot hold the answer of a running turn (it is written when
    // the run returns), and the snapshot that follows fills this bubble. A
    // turn whose request is not the running one's is a turn that has ended -
    // and holding its bubble would draw the answer twice once the queue's
    // turn stores its own.
    const stored = Array.isArray(payload.messages) ? payload.messages : [];
    // Once the thread stores the request, the turn is this page's past: the
    // writes have caught up with it, and an assistant message after it is the
    // answer as the server recorded it (the run's output, the partial answer
    // a Stop kept, or the note the run ended with).
    const requestStored = kept.request
      ? (Boolean(kept.request.messageId) || this._userTurnAlreadyStored(kept.request.text ?? "", stored))
      : null;
    if (payload.active_turn) {
      if (!kept.request) return handle; // nothing identifies the turn: assume the running one
      const resumes = payload.active_turn.resumes === true;
      const same = resumes
        ? kept.request.kind === "continuation"
        : visibleRequestText(kept.request.text) === visibleRequestText(payload.active_turn.message);
      return same ? handle : null;
    }
    // No turn runs. The answer is stored once an assistant message follows the
    // request of this turn - the stored thread shows it then, exactly once,
    // and the held bubble is dropped so it is not drawn twice. Until that
    // write lands, what trails the thread is the request itself (or, when
    // the server never wrote the turn, the answer of the turn before), and
    // the bubble stays: a stopped turn's partial answer, streamed while the
    // reader watched, is not reset to the history that surrounds it.
    if (requestStored === true) {
      if (stored.length && stored.at(-1)?.role !== "user") return null;
    } else if (requestStored === null && stored.length && stored.at(-1)?.role !== "user") {
      return null; // no request to identify the turn: the old rule stands
    }
    // An empty bubble is only worth keeping while its turn may still fill it:
    // otherwise it is the "working" indicator of a turn the server has
    // nothing for, and it must not pulse forever.
    return handle.text || kept.settled ? handle : null;
  }

  /**
   * Is the request of the running (or just-finished) turn already in the
   * stored thread? The server registers a turn before it writes the user's
   * message (`core/factory/turns.py`), so a snapshot can carry `active_turn`
   * and still lack the request (window W2). Once written, the request is the
   * thread's newest user message - the answers of its own turn, and every
   * message of the turns before it, only trail or precede it.
   */
  _userTurnAlreadyStored(userText, stored) {
    const messages = Array.isArray(stored) ? stored : [];
    // The page shows and sends what the reader wrote; the stored request also
    // closes with the "Attached files:" block naming its uploads (lib/files.js
    // hides that block). Compare the visible words on both sides - a raw text
    // against a stored message with attachments is never equal, so the turn
    // looked unsent and its live request and answer were kept beside the
    // stored ones, drawing the pair twice.
    const wanted = visibleRequestText(userText);
    for (let index = messages.length - 1; index >= 0; index -= 1) {
      const message = messages[index];
      if (message?.role !== "user") continue; // the answers this turn may have stored
      return visibleRequestText(message.content) === wanted;
    }
    return false;
  }

  /**
   * The request bubble of the turn whose answer a read keeps, when the stored
   * thread does not have it. The render that carries the answer over carries
   * the request with it - in front of the answer, where the turn had it.
   */
  _keptRequest(contextId, payload) {
    const kept = this._liveAnswer;
    const request = kept?.request ?? null;
    if (!request || kept.contextId !== contextId) return null;
    if (request.messageId) return null; // stored: the render draws it
    if (this._userTurnAlreadyStored(request.text ?? "", payload.messages)) return null;
    return request;
  }

  /**
   * Is the tail this page still shows - the request it sent, the answer that
   * streamed into it - missing from the snapshot? The server registers a turn
   * before it writes the request, and writes the answer only when the run
   * returns: in between, a read shows the thread as it was before the turn.
   * A resync that settled for that snapshot would leave the reader's message
   * looking unsent, so it reads again instead.
   */
  _liveTailUnaccounted(contextId, payload) {
    const kept = this._liveAnswer;
    if (!kept || kept.contextId !== contextId) return false;
    const stored = Array.isArray(payload?.messages) ? payload.messages : [];
    const request = kept.request ?? null;
    // The request is accounted for once the thread stores it (or the answer
    // was adopted into it); the answer once an assistant message follows it.
    const requestStored = request
      ? (Boolean(request.messageId) || this._userTurnAlreadyStored(request.text ?? "", stored))
      : Boolean(kept.message.messageId);
    const answerStored = requestStored && stored.length > 0 && stored.at(-1)?.role === "assistant";
    return !requestStored || !answerStored;
  }

  /** Fetches a stored step that left its payloads on the server (``lazy``). */
  _stepLoader(contextId) {
    return (messageId, stepId) => api.conversationStep(contextId, messageId, stepId);
  }

  /**
   * Where a live answer's lazy steps come from.
   *
   * A step frame of a running turn carries only its identity, labels and
   * status: opening the card fetches the rest. Until the turn is stored the
   * recorder answers under the reserved message id ``live``; afterwards the
   * message's own id works, so a card opened late still loads.
   */
  _liveStepSource(contextId, message) {
    return () => (stepId) => {
      const stored = message.messageId;
      return stored
        ? api.conversationStep(contextId, stored, stepId)
        : api.conversationLiveStep(contextId, stepId);
    };
  }

  /** Offer Continue in the composer while the last turn can still be resumed. */
  _syncResumable() {
    this._store.set({ resumable: !this.isStreaming && this._transcript.resumable() });
  }

  /** Display name of a pinned agent, or null when the router decides. */
  _pinnedAgentName(systemKey, agentKey) {
    if (!agentKey) return null;
    const system = this._store.get().systems.find((item) => item.key === systemKey);
    return system?.agents.find((agent) => agent.key === agentKey)?.name ?? agentKey;
  }

  /**
   * The author fields a fresh bubble starts with. A pinned agent is known
   * at once, key included; otherwise the bubble waits as "Routing…" - it is
   * never pre-named "Grid", because routing may pick somebody else and the
   * routed frame (pinned in the server snapshot) renames it on arrival.
   */
  _initialAuthor(systemKey, agentKey) {
    const pinned = this._pinnedAgentName(systemKey, agentKey);
    if (pinned == null) return { author: "Routing…", authorKey: "" };
    return { author: pinned, authorKey: systemKey && agentKey ? systemKey + "/" + agentKey : (agentKey || "") };
  }

  /** _initialAuthor for the store's current pin (a late attach). */
  _storeAuthor() {
    const { systemKey, agentKey } = this._store.get();
    return this._initialAuthor(systemKey, agentKey);
  }
}
