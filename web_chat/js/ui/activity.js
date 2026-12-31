/**
 * The public conversation of a turn and the work between its messages.
 *
 * A top-level agent message closes the execution segment before it. Reasoning,
 * calls and sub-agent blocks after that message form the next segment. Every
 * segment is the same full reasoning panel: one implementation, one set of
 * icons, animations, lazy payloads and disclosure behaviour.
 *
 * Live frames and stored history take the same path. Stored traces carry the
 * full steps; typed public events restore their wording and authors, or act as
 * a fallback for old messages without a trace. Step ids route late updates to
 * the segment that already owns the step, never to the newest one.
 */

import { h } from "../lib/dom.js";
import { renderMarkdown } from "../lib/markdown.js";
import { createReasoningPanel, distinctGenerationUsage } from "./reasoning.js";
import { tokens as tokenCount } from "../lib/format.js";
import { knownEventAuthor, paintAuthorBadge, resolveAuthor } from "./author.js";

/** The kinds a person may read. A report is internal by contract. */
export const COMMUNICATION_KINDS = new Set(["message", "status"]);

/** Steps whose title is a status a person may read (`PUBLIC_STATUS_STEP_KINDS`). */
export const STATUS_STEP_KINDS = new Set(["prepare", "routing", "tool", "compact", "plan", "handoff", "mcp"]);

// Role words are filtered in ui/author.js (knownEventAuthor): an event whose
// author is a role, or empty, is unattributed and takes the turn's fallback
// author - or the unknown badge, never an invented "Grid"/"system".

/** Whether an event is a public communication this view may draw. */
export function isPublicCommunication(event) {
  if (!event || typeof event !== "object") return false;
  const kind = String(event.kind ?? "");
  if (!COMMUNICATION_KINDS.has(kind)) return false;
  return String(event.visibility ?? "public") === "public";
}

/** The identity a live event and its stored replay share. */
export function communicationKey(event) {
  const kind = String(event?.kind ?? "");
  const stepId = event?.step_id;
  if (stepId) return `${kind}:step:${stepId}`;
  if (event?.id) return `${kind}:id:${event.id}`;
  return `${kind}:text:${String(event?.content ?? "")}`;
}

/** "Read config.yaml · core/app.py": the observer's own status wording. */
function statusText(step) {
  const title = String(step?.title ?? "");
  const subtitle = String(step?.subtitle ?? "");
  return subtitle && !title.includes(subtitle) ? `${title} · ${subtitle}` : title;
}

/** The public communication a top-level step represents, or null when silent. */
/** Текст usage промежуточного сообщения вне панели; пусто без показаний. */
function messageUsageText(event) {
  if (!event) return "";
  if (event.tokens_in || event.tokens_out) {
    return `↑${tokenCount(event.tokens_in || 0)} ↓${tokenCount(event.tokens_out || 0)}`;
  }
  // Состояние видно и без чисел: known-zero — честный ноль своей генерации,
  // unknown — показаний нет, none — модель за сообщением не вызывалась.
  // Typed-событие без шага полей не несёт: его строка потом обновится шагом.
  if (event.usage_state === "known") return "↑0 ↓0";
  if (event.usage_state === "unknown" || event.generation_id) return "usage unavailable";
  if (event.usage_state === "none") return "no model call";
  return "";
}

const paintMessageUsage = (block, event) => {
  if (block.usage) block.usage.textContent = messageUsageText(event);
};

export function eventFromStep(step) {
  if (!step || typeof step !== "object") return null;
  if (step.parent_id) return null;
  const kind = String(step.kind ?? "");
  const base = {
    step_id: step.id,
    status: String(step.status ?? "done"),
    author: "",
    at_ms: step.at_ms ?? 0,
    visibility: "public",
    // Токены генерации-производителя: outside-блок промежуточного сообщения
    // показывает их так же, как строка внутри панели; без модели полей нет.
    ...(step.tokens_in || step.tokens_out || step.generation_id || step.usage_state
      ? {
          tokens_in: step.tokens_in || 0,
          tokens_out: step.tokens_out || 0,
          generation_id: step.generation_id || null,
          usage_state: step.usage_state || null,
        }
      : {}),
  };
  if (kind === "message") {
    const content = String(step.body ?? "") || String(step.subtitle ?? "");
    return content ? { ...base, kind: "message", content, _complete: true } : null;
  }
  if (kind === "error") {
    const content = String(step.body ?? "") || String(step.title ?? "");
    return content ? { ...base, kind: "status", content, status: "error" } : null;
  }
  if (STATUS_STEP_KINDS.has(kind)) {
    const content = statusText(step);
    return content ? { ...base, kind: "status", content } : null;
  }
  return null;
}

/** Every public event once: first position, latest status and wording. */
export function publicCommunications(events) {
  const seen = new Map();
  const list = [];
  for (const event of events ?? []) {
    if (!isPublicCommunication(event)) continue;
    const key = communicationKey(event);
    if (seen.has(key)) {
      list[seen.get(key)] = event;
      continue;
    }
    seen.set(key, list.length);
    list.push(event);
  }
  return list;
}

/** An old event-only history still opens in the full execution component. */
function stepFromStatus(event) {
  return {
    id: String(event.step_id ?? event.id ?? communicationKey(event)),
    kind: "tool",
    title: String(event.content ?? ""),
    status: String(event.status ?? "done"),
    subtitle: "",
    detail: "",
    body: "",
    refs: [],
    at_ms: event.at_ms ?? 0,
    duration_ms: null,
    tone: "neutral",
    policy: null,
    parent_id: event.parent_id ?? null,
    // Event-only строка наследует токены события, если оно их несло (шаг-предок).
    ...(event.tokens_in || event.tokens_out || event.generation_id || event.usage_state
      ? {
          tokens_in: event.tokens_in || 0,
          tokens_out: event.tokens_out || 0,
          generation_id: event.generation_id || null,
          usage_state: event.usage_state || null,
        }
      : {}),
  };
}

function stepFromMessage(event) {
  const content = String(event.content ?? "");
  return { ...stepFromStatus(event), kind: "message", title: content, body: content };
}

/**
 * The alternating message/execution stream of one assistant answer. The
 * returned object is both the activity view and the reasoning controller the
 * chat drives, so a step can never be drawn in two parallel representations.
 */
export function createActivityView({ mode = "segmented", childMessagesOutside = true, planSlot = null } = {}) {
  const timeline = h("div.msg__activityTimeline");
  const el = h("section.msg__activity", { hidden: true, "aria-label": "Agent activity" }, timeline);

  const blocks = new Map();
  const blockEls = new Map();
  const modelSteps = new Map();
  const modelEvents = new Map();
  const executions = [];
  const stepPanels = new Map();
  const realSteps = new Set();
  const publicChildSteps = new Set();
  const publicChildEvents = new Map();
  // Генерация -> сегмент её top-level вызовов: вызовы одного ответа модели
  // остаются в одной панели после вводной реплики этого ответа.
  const generationSegments = new Map();
  let currentExecution = null;
  let planExecution = null;
  // The turn's own {name, key} until routing names it; blocks without an
  // author of their own repaint from it when it changes.
  let fallbackAuthor = { name: "", key: "" };
  let replayEvents = [];
  let viewMode = mode === "combined" ? "combined" : "segmented";
  let liveRunning = false;
  let stepSource = null;
  let storedLoader = null;
  // Explicit public commentary of a sub-agent, drawn as prose of its own in
  // the conversation (on) instead of as a line inside its execution block
  // (off). Only the segmented stream has an outside to draw it in: combined
  // already keeps every message inside the one panel.
  let showChildMessagesOutside = childMessagesOutside !== false;
  // When the turn itself began, on the page's clock. Every live segment counts
  // its rows from the turn's start, never from the moment the segment opened.
  let turnStartedAt = null;
  // Where the segment being built began, in turn-relative milliseconds: 0 for
  // the first one, else the `at_ms` of the message that closed the previous
  // segment. Together with the next boundary (or the turn's own total) it is
  // the exact segment interval - no sum of step durations, whose parallel
  // calls overlap.
  let boundaryAt = 0;
  // Armed by a visible batch sibling's public message: the sentence itself
  // does not close the batch segment (siblings keep drawing in it), but the
  // main agent's next top-level step opens the segment after the sentence.
  let batchBoundaryPending = false;
  // True while hydrate rebuilds the turn: panels created meanwhile defer
  // their regroup/order to one flush at the end (no O(n^2) per-upsert work).
  let rebuildBatch = false;

  /** How long the live turn has run, or null when no live turn is measured. */
  const turnElapsed = () => (turnStartedAt == null ? null : Math.max(Date.now() - turnStartedAt, 0));

  /** A stored step's `at_ms` as a turn-relative boundary, or null when unknown. */
  const numberAt = (value) => {
    const at = Number(value);
    return Number.isFinite(at) && at >= 0 ? at : null;
  };

  /** Ответ модели, которому принадлежит шаг (generation_id из web_chat/trace.py). */
  const generationOf = (value) => {
    const id = value?.generation_id;
    return typeof id === "string" && id.trim() ? id : null;
  };

  /** Виды шагов-вызовов модели: группа, которую вводит вводная реплика. */
  const CALL_STEP_KINDS = new Set(["tool", "agent", "mcp"]);

  /** Creation counter of a native step id (`s<N>`, legacy `legacy-<N>`), or null. */
  const seqOf = (id) => {
    const match = /^(?:s|legacy-)(\d+)$/.exec(String(id ?? ""));
    return match ? Number(match[1]) : null;
  };

  /** Statuses a step never leaves: a stale running frame must not reopen it. */
  const TERMINAL_STATUSES = new Set(["done", "error"]);

  const refresh = () => {
    const active = liveRunning && currentExecution;
    const hasWork = executions.some((entry) => !entry.panel.isEmpty || entry.panel.hasPlan);
    el.hidden = !active && blocks.size === 0 && !hasWork;
  };

  /**
   * Tokens of the segment by distinct generations — never a sum over rows.
   *
   * Токены строки — shared-копия её генерации, поэтому reasoning и tool-вызовы
   * одного ответа не складываются повторно; вложенные генерации субагентов
   * входят один раз по gid, а не теряются за outermost-фильтром.
   */
  const segmentUsage = (entry) => distinctGenerationUsage([...entry.steps.values()]);

  /**
   * Close exactly the segment before a message, or the last one at turn end.
   *
   * Its duration is the distance between boundaries: `endAt` is the `at_ms` of
   * the message that ends it, or `durationMs` is the turn's own total and the
   * segment ends with the turn. With neither, the interval is unknown and the
   * panel shows no made-up number (a live panel without a `done` falls back to
   * its own clock, which measures from the same boundary).
   */
  const closeExecution = ({ durationMs = null, endAt = null, routeAt = null, autoCollapse = true, usage = null } = {}) => {
    const entry = currentExecution;
    if (!entry) return;
    currentExecution = null;
    batchBoundaryPending = false;
    entry.closed = true;
    // The turn-relative instant that ended this segment, kept for routing:
    // a never-drawn step stamped before it belongs to this panel, one stamped
    // at or after it belongs after the message that closed the segment.
    // `routeAt` carries the closing message\'s own stamp even when that stamp
    // is not trusted as a segment-timing boundary (`atKnown` false).
    entry.endAt = routeAt ?? endAt ?? (durationMs != null ? Number(durationMs) : null);
    // An empty segment is not a segment: narration can arrive before any work,
    // and the panel it would draw contains nothing to time.
    if (entry.panel.isEmpty && !entry.panel.hasPlan) {
      entry.panel.finish(0, false);  // stop its clock; it never had work to show
      entry.container.remove();
      const index = executions.indexOf(entry);
      if (index >= 0) executions.splice(index, 1);
      refresh();
      return;
    }
    const startAt = entry.startAt ?? 0;
    // A boundary that lies before a step it should end is not a timing this
    // trace can be trusted for (a legacy step without `at_ms` reads as 0):
    // the interval then stays unknown rather than becoming a false zero.
    const latestStepAt = [...entry.steps.values()].reduce(
      (latest, step) => Math.max(latest, Number(step.at_ms) || 0), startAt,
    );
    const exact = durationMs != null && Number(durationMs) >= startAt
      ? Number(durationMs) - startAt
      : endAt != null && endAt >= latestStepAt
        ? endAt - startAt
        : undefined;
    entry.panel.finish(
      exact,
      autoCollapse,
      usage ?? segmentUsage(entry),
    );
    if (!entry.live) entry.panel.setPlanCollapsed(true);
    refresh();
  };

  /** One execution segment's panel and container, not yet placed or started. */
  const buildExecution = () => {
    const panel = createReasoningPanel({
      showPublicMessages: viewMode === "combined",
      // Сводный заголовок панели — от имени агента хода, а не последнего
      // субагента, чей блок оказался последней строкой.
      ownerName: () => fallbackAuthor.name,
    });
    if (rebuildBatch) panel.beginDefer?.();
    if (storedLoader) panel.setStepSource(() => storedLoader);
    else if (stepSource) panel.setStepSource(stepSource);
    const container = h("div.msg__activityExecution", {}, panel.el);
    // With a message-owned plan slot the card lives at the bottom of the
    // message, after the answer - moved there when a plan first shows.
    if (!planSlot) container.append(panel.planEl);
    return {
      panel, container, steps: new Map(), live: liveRunning,
      // The segment's own boundary, and how far the turn had run when it opened
      // (the panel's clock measures from the boundary, not from zero).
      startAt: boundaryAt ?? 0,
    };
  };

  /** Start a segment only at the point the stream reaches it. */
  const ensureExecution = (elapsedMs = 0, turnElapsedMs = null) => {
    if (currentExecution) return currentExecution;
    const elapsedTurn = turnElapsedMs ?? turnElapsed() ?? elapsedMs;
    const entry = buildExecution();
    executions.push(entry);
    currentExecution = entry;
    timeline.append(entry.container);
    if (entry.live) entry.panel.start(Math.max(elapsedTurn - entry.startAt, 0), elapsedTurn);
    refresh();
    return entry;
  };

  /** A parallel/sequence container step: one parent boundary for its calls. */
  const isBatchContainer = (step) => Boolean(step && (step.tool === "parallel" || step.tool === "sequence"));

  /** Whether an event's parent chain runs under a parallel/sequence batch. */
  const isBatchRooted = (event) => {
    let cur = event?.parent_id ? modelSteps.get(String(event.parent_id)) : null;
    const seen = new Set();
    while (cur && !seen.has(String(cur.id))) {
      seen.add(String(cur.id));
      if (isBatchContainer(cur)) return true;
      cur = cur.parent_id ? modelSteps.get(String(cur.parent_id)) : null;
    }
    return false;
  };

  /**
   * Chronological start of a segment as the timeline now stands: never
   * before the message that precedes it, and honest about the earliest step
   * actually drawn in it (a segment created before its boundary message
   * arrived still starts where its first step says).
   */
  const effectiveStart = (entry, prevMsgAt) => {
    const floor = Math.max(entry.startAt ?? 0, prevMsgAt ?? 0);
    let first = null;
    for (const step of entry.steps.values()) {
      const at = numberAt(step.at_ms);
      if (at != null && (first == null || at < first)) first = at;
    }
    return first == null ? floor : Math.min(first, floor);
  };

  /** Timeline children with their chronological intervals, in standing order. */
  const effectiveIntervals = () => {
    const intervals = [];
    let prevMsgAt = null;
    let prevMsgSeq = null;
    const children = [...timeline.childNodes];
    children.forEach((child, index) => {
      const entry = executions.find((candidate) => candidate.container === child);
      if (!entry) {
        const block = blockEls.get(child);
        if (block) {
          prevMsgAt = block.at ?? prevMsgAt;
          prevMsgSeq = block.seq ?? prevMsgSeq;
        }
        return;
      }
      const start = effectiveStart(entry, prevMsgAt);
      let end = entry.endAt ?? null;
      let endSeq = null;
      for (let next = index + 1; next < children.length; next += 1) {
        const block = blockEls.get(children[next]);
        if (block) {
          end = block.at ?? end;
          endSeq = block.seq ?? null;
          break;
        }
        const nextEntry = executions.find((candidate) => candidate.container === children[next]);
        if (nextEntry) {
          const nextStart = effectiveStart(nextEntry, prevMsgAt);
          end = end == null ? nextStart : Math.min(end, nextStart);
          break;
        }
      }
      intervals.push({ entry, start, end, startSeq: prevMsgSeq, endSeq });
    });
    return intervals;
  };

  /**
   * The segment a stamp belongs to, by the intervals the timeline now shows.
   * At an exact boundary the creation counters decide: a step numbered before
   * the closing message happened before it, a later one after it.
   */
  const segmentForAt = (at, seq) => {
    if (at == null) return null;
    for (const interval of effectiveIntervals()) {
      const afterStart = at > interval.start
        || (at === interval.start && (seq == null || interval.startSeq == null || seq >= interval.startSeq));
      const beforeEnd = interval.end == null || at < interval.end
        || (at === interval.end && seq != null && interval.endSeq != null && seq < interval.endSeq);
      if (afterStart && beforeEnd) return interval.entry;
    }
    return null;
  };

  /** Where a never-drawn stamp falls: the segment holding it, created in place if none does. */
  const ensureSegmentForAt = (at, seq) => {
    const found = segmentForAt(at, seq);
    if (found) return found;
    // No segment covers the stamp: it is either after every boundary (the
    // ordinary next segment) or in a gap before a child already drawn - then
    // its segment is created between the neighbours, historical, and does
    // not become the current one.
    let prevAt = 0;
    let endAt = null;
    for (const child of timeline.childNodes) {
      const block = blockEls.get(child);
      if (block) {
        if (block.at != null && (block.at > at || (block.at === at && seq != null && block.seq != null && seq < block.seq))) {
          endAt = block.at;
          break;
        }
        if (block.at != null) prevAt = block.at;
        continue;
      }
      const entry = executions.find((candidate) => candidate.container === child);
      if (entry) {
        const start = effectiveStart(entry, prevAt);
        if (start > at) {
          endAt = entry.endAt ?? start;
          break;
        }
      }
    }
    const beforeNode = [...timeline.childNodes].find((child) => {
      const block = blockEls.get(child);
      if (block) return block.at != null && (block.at > at || (block.at === at && seq != null && block.seq != null && seq < block.seq));
      const entry = executions.find((candidate) => candidate.container === child);
      return entry ? effectiveStart(entry, prevAt) > at : false;
    });
    if (!beforeNode) return ensureExecution(0, turnElapsed());
    const entry = buildExecution();
    entry.startAt = prevAt;
    entry.endAt = endAt;
    executions.push(entry);
    timeline.insertBefore(entry.container, beforeNode);
    refresh();
    return entry;
  };

  /**
   * The segment a step belongs to by ownership: the segment of the nearest
   * ancestor (through the parent chain in modelSteps) already drawn. One
   * rule behind the open parent, batch siblings staying in the batch panel
   * and a single executor keeping all its work in its own panel however
   * late a frame arrives: parentage outranks the stamp interval.
   */
  const ancestorSegmentForStep = (step) => {
    if (!step?.parent_id) return null;
    let cur = modelSteps.get(String(step.parent_id));
    const seen = new Set();
    while (cur && !seen.has(String(cur.id))) {
      seen.add(String(cur.id));
      const seg = stepPanels.get(String(cur.id));
      if (seg) return seg;
      cur = cur.parent_id ? modelSteps.get(String(cur.parent_id)) : null;
    }
    return null;
  };

  /**
   * Полный заголовок родительского агента для плашки реплики: ближайший
   * предок вида agent, не batch-контейнер. Ключ автора (цвет) при этом
   * остаётся из события, а не из шага: заголовок — только отображаемое имя.
   * Инструменты (Parallel calls и т.п.) автором не становятся.
   */
  const fullAgentTitleFor = (parentId) => {
    let cur = parentId ? modelSteps.get(String(parentId)) : null;
    const seen = new Set();
    while (cur && !seen.has(String(cur.id))) {
      seen.add(String(cur.id));
      if (cur.kind === "agent" && !isBatchContainer(cur)) {
        const title = String(cur.title ?? "").trim();
        if (title) return title;
      }
      cur = cur.parent_id ? modelSteps.get(String(cur.parent_id)) : null;
    }
    return null;
  };

  /** Перекрасить плашки дочерних реплик полным заголовком, когда родитель нарисован. */
  const repaintChildBadges = () => {
    for (const block of blocks.values()) {
      if (!block.parentId) continue;
      const title = fullAgentTitleFor(block.parentId);
      if (title && block.author !== title) {
        block.author = title;
        paintAuthorBadge(block.authorNode, title, block.ownKey);
      }
    }
  };

  /** Remove a non-current segment whose last row was taken away (it is not a segment). */
  const dropEmptySegment = (entry) => {
    if (!entry || entry === currentExecution || !entry.panel.isEmpty || entry.panel.hasPlan || entry.steps.size) return;
    entry.container.remove();
    const index = executions.indexOf(entry);
    if (index >= 0) executions.splice(index, 1);
  };

  /** Drop every segment emptied by the operation that just ran (never the current one). */
  const dropEmptySegments = () => {
    for (const entry of [...executions]) dropEmptySegment(entry);
  };

  /**
   * A child sentence drawn before its parent chain arrived could not be
   * judged batch-rooted or not. Once the chain is known and turns out to run
   * under a batch container, the sentence belongs right after the batch
   * panel (not cutting it), and batch steps drawn into later segments while
   * the sentence cut the segment belong back inside the panel. Resolved
   * lazily, on the step arrivals that complete a chain; a chain that
   * resolves to a plain top-level parent needs no move - the sentence
   * already cut the segment as a non-batch sentence would.
   */
  const resolveDeferredBatchMessages = () => {
    if (viewMode !== "segmented" || !showChildMessagesOutside) return;
    const ready = [];
    for (const block of blocks.values()) {
      if (!block.parentId || block.batchResolved) continue;
      let cur = modelSteps.get(String(block.parentId));
      const seen = new Set();
      let container = null;
      let known = false;
      while (cur && !seen.has(String(cur.id))) {
        seen.add(String(cur.id));
        if (isBatchContainer(cur)) { container = cur; known = true; break; }
        if (!cur.parent_id) { known = true; break; }
        const next = modelSteps.get(String(cur.parent_id));
        if (!next) break;
        cur = next;
      }
      if (!known) continue;
      block.batchResolved = true;
      if (container) ready.push({ block, container });
    }
    ready.sort((a, b) => (a.block.at ?? 0) - (b.block.at ?? 0) || (a.block.seq ?? 0) - (b.block.seq ?? 0));
    for (const { block, container } of ready) {
      const batchSeg = stepPanels.get(String(container.id));
      if (!batchSeg || !blockEls.has(block.el)) continue;
      if (block.at != null) insertMessageNode(block.el, block.at, block.seq);
      sweepHomeSteps(batchSeg);
    }
  };

  /**
   * Move every step whose nearest drawn ancestor sits in `seg` into that
   * segment, to a fixpoint: one pass migrates only the generation whose
   * parent is already home, the next pass their children, and so on - so a
   * single late parent arrival (one done frame, no running frame before
   * it) migrates its whole nested subtree at once, grandchildren included.
   * A step that arrived before its chain completed was drawn wherever it
   * landed; each later arrival that completes a chain (its own, its
   * agent's, or a container's) sweeps the already-drawn kin home.
   */
  const sweepHomeSteps = (seg) => {
    if (!seg) return;
    for (;;) {
      let movedAny = false;
      for (const entry of [...executions]) {
        if (entry === seg) continue;
        if (moveStepsBetween(entry, seg, (step) => ancestorSegmentForStep(step) === seg) > 0) movedAny = true;
      }
      dropEmptySegments();
      if (!movedAny) break;
    }
    if (currentExecution && currentExecution.panel.isEmpty && !currentExecution.panel.hasPlan && currentExecution.steps.size === 0) {
      closeExecution();
    }
  };

  /** Move every step of `from` matching `pred` into `to`, keeping stamp order. */
  const moveStepsBetween = (from, to, pred) => {
    if (!from || !to || from === to) return;
    const moving = [...from.steps.values()].filter(pred).sort((a, b) =>
      (numberAt(a.at_ms) ?? 0) - (numberAt(b.at_ms) ?? 0)
      || (seqOf(a.id) ?? 0) - (seqOf(b.id) ?? 0));
    for (const step of [...moving].reverse()) {
      from.panel.remove(String(step.id));
      from.steps.delete(String(step.id));
      stepPanels.delete(String(step.id));
    }
    for (const step of moving) {
      to.steps.set(String(step.id), step);
      stepPanels.set(String(step.id), to);
      const movedGeneration = !step.parent_id ? generationOf(step) : null;
      if (movedGeneration) generationSegments.set(movedGeneration, to);
      to.panel.upsert(step);
    }
    dropEmptySegment(from);
    return moving.length;
  };

  /**
   * Move a panel's plan card into the message-owned slot at the bottom of
   * the message. The same node is re-appended on updates, so the one card
   * stays in place across segments, restores and toggle replays.
   */
  const showPlanInSlot = (panel) => {
    if (!planSlot) return;
    planSlot.hidden = false;
    // One card, ever: a replay builds fresh panels, so evict any stale card
    // a previous panel left in the slot before moving this one in.
    for (const node of [...planSlot.childNodes]) {
      if (node !== panel.planEl) node.remove();
    }
    planSlot.append(panel.planEl);
  };

  /**
   * Place a message before the first timeline child that starts after it (at
   * an equal stamp, before a child whose creation counter follows its own).
   * Returns whether it was inserted before an existing child. Steps drawn on
   * the wrong side of the sentence in the neighbouring segments are then
   * rebalanced across it, batch siblings excepted: they belong to the batch
   * panel however late their frame arrived.
   */
  const insertMessageNode = (node, routeAt, seq = null) => {
    let prevMsgAt = null;
    let prevMsgSeq = null;
    let inserted = false;
    for (const child of timeline.childNodes) {
      const exec = executions.find((entry) => entry.container === child);
      if (exec) {
        const start = effectiveStart(exec, prevMsgAt);
        // The sentence precedes a segment whose earliest drawn step is
        // stamped after it (at an equal stamp: created after it, s<N>) -
        // the segment's effective start can lie below both when the message
        // that should precede the segment has not been drawn yet.
        let firstAt = null;
        let firstSeq = null;
        for (const step of exec.steps.values()) {
          const stepAt = numberAt(step.at_ms);
          if (stepAt == null) continue;
          const stepSeq = seqOf(step.id);
          if (firstAt == null || stepAt < firstAt || (stepAt === firstAt && stepSeq != null && (firstSeq == null || stepSeq < firstSeq))) {
            firstAt = stepAt;
            firstSeq = stepSeq;
          }
        }
        if (start > routeAt
          || (firstAt != null && routeAt < firstAt)
          || (seq != null && ((start === routeAt && prevMsgSeq != null && seq < prevMsgSeq)
            || (firstAt === routeAt && firstSeq != null && seq < firstSeq)))) {
          timeline.insertBefore(node, child);
          inserted = true;
          break;
        }
      } else {
        const block = blockEls.get(child);
        const start = block?.at ?? null;
        if (start != null && (start > routeAt || (start === routeAt && seq != null && block.seq != null && seq < block.seq))) {
          timeline.insertBefore(node, child);
          inserted = true;
          break;
        }
        if (block) {
          prevMsgAt = block.at ?? prevMsgAt;
          prevMsgSeq = block.seq ?? prevMsgSeq;
        }
      }
    }
    if (!inserted) timeline.append(node);
    if (inserted) {
      const children = [...timeline.childNodes];
      const at = children.indexOf(node);
      const entryOf = (childNode) => executions.find((entry) => entry.container === childNode) ?? null;
      const prevEntry = [...children.slice(0, at)].reverse().map(entryOf).find(Boolean) ?? null;
      const nextEntry = children.slice(at + 1).map(entryOf).find(Boolean) ?? null;
      // Steps stamped after this sentence but before the next one belong to
      // the segment right after it - created here when no segment stands
      // there yet (the neighbours may both be separated by other messages).
      const nextMsgAt = children.slice(at + 1).map((child) => blockEls.get(child)?.at ?? null).find((value) => value != null) ?? null;
      const nextMsgBlock = children.slice(at + 1).map((child) => blockEls.get(child)).find(Boolean) ?? null;
      const nextMsgSeq = nextMsgBlock?.seq ?? null;
      // Lexicographic (at_ms, s<N>) against this sentence and the next one:
      // at an equal stamp the creation counter decides the side.
      const afterStamp = (step) => {
        const drawnAt = numberAt(step.at_ms);
        if (drawnAt == null) return false;
        if (drawnAt !== routeAt) return drawnAt > routeAt;
        const drawnSeq = seqOf(step.id);
        return drawnSeq != null && seq != null && drawnSeq > seq;
      };
      const beforeStamp = (step) => {
        const drawnAt = numberAt(step.at_ms);
        if (drawnAt == null) return false;
        if (drawnAt !== routeAt) return drawnAt < routeAt;
        const drawnSeq = seqOf(step.id);
        return drawnSeq != null && seq != null && drawnSeq < seq;
      };
      const beforeNextMsg = (step) => {
        if (nextMsgAt == null) return true;
        const drawnAt = numberAt(step.at_ms);
        if (drawnAt == null) return false;
        if (drawnAt !== nextMsgAt) return drawnAt < nextMsgAt;
        const drawnSeq = seqOf(step.id);
        return drawnSeq != null && nextMsgSeq != null && drawnSeq < nextMsgSeq;
      };
      const immediateNext = entryOf(children[at + 1]) ?? null;
      let target = immediateNext;
      if (!target && prevEntry) {
        const needs = [...prevEntry.steps.values()].some((step) => afterStamp(step) && beforeNextMsg(step));
        if (needs) {
          target = buildExecution();
          target.startAt = routeAt;
          target.endAt = nextMsgAt;
          executions.push(target);
          timeline.insertBefore(target.container, children[at + 1] ?? null);
        }
      }
      moveStepsBetween(prevEntry, target, (step) =>
        afterStamp(step) && beforeNextMsg(step) && ancestorSegmentForStep(step) !== prevEntry);
      moveStepsBetween(nextEntry, prevEntry, (step) =>
        beforeStamp(step) && ancestorSegmentForStep(step) !== nextEntry);
    }
    return inserted;
  };

  /**
   * Первый уже нарисованный top-level вызов ответа модели: перед ним должна
   * стоять запоздалая вводная реплика этого ответа. Вызовы одного ответа
   * упорядочены по (at_ms, s<N>), затем по стоянию сегментов.
   */
  const findFirstGenerationCall = (generation) => {
    if (!generation) return null;
    let best = null;
    let position = 0;
    for (const child of timeline.childNodes) {
      const entry = executions.find((candidate) => candidate.container === child);
      if (!entry) {
        position += 1;
        continue;
      }
      for (const step of entry.steps.values()) {
        if (step.parent_id) continue;
        if (generationOf(step) !== generation) continue;
        if (!CALL_STEP_KINDS.has(String(step.kind ?? ""))) continue;
        const at = numberAt(step.at_ms);
        const seq = seqOf(step.id);
        const key = [at == null ? Infinity : at, seq == null ? Infinity : seq, position];
        const rank = best?.key;
        if (!best
          || key[0] < rank[0]
          || (key[0] === rank[0] && (key[1] < rank[1]
            || (key[1] === rank[1] && key[2] < rank[2])))) {
          best = { key, step, entry, at, seq };
        }
      }
      position += 1;
    }
    return best;
  };

  /**
   * Шаги `entry`, которые принадлежат после реплики, вводящей `anchor`:
   * сам якорь, все более поздние вызовы и вся группа той же генерации
   * (реплика не должна разрезать вызовы своей генерации). Потомки
   * переносимого шага едут с ним, вложенный блок остаётся целым; поздний
   * потомок работы до реплики остаётся там же.
   */
  const stepsAfterAnchor = (entry, anchor, generation) => {
    if (!entry || !anchor?.step) return [];
    const moving = new Set([String(anchor.step.id)]);
    const anchorAt = anchor.at;
    const anchorSeq = anchor.seq;
    for (const step of entry.steps.values()) {
      const id = String(step.id);
      if (moving.has(id) || step.parent_id) continue;
      if (generation && generationOf(step) === generation) {
        moving.add(id);
        continue;
      }
      const at = numberAt(step.at_ms);
      if (anchorAt != null && at != null) {
        if (at > anchorAt) {
          moving.add(id);
          continue;
        }
        if (at === anchorAt) {
          const seq = seqOf(step.id);
          if (anchorSeq == null || seq == null || seq >= anchorSeq) moving.add(id);
        }
      }
    }
    let grew = true;
    while (grew) {
      grew = false;
      for (const step of entry.steps.values()) {
        const id = String(step.id);
        if (moving.has(id) || !step.parent_id) continue;
        if (moving.has(String(step.parent_id))) {
          moving.add(id);
          grew = true;
        }
      }
    }
    return [...entry.steps.values()]
      .filter((step) => moving.has(String(step.id)))
      .sort((a, b) => (numberAt(a.at_ms) ?? 0) - (numberAt(b.at_ms) ?? 0)
        || (seqOf(a.id) ?? 0) - (seqOf(b.id) ?? 0));
  };

  /** Сосед `node` в таймлайне после него; null, если он последний. */
  const nextTimelineChild = (node) => {
    const parent = node?.parentNode;
    if (!parent) return null;
    const index = parent.childNodes.indexOf(node);
    return index >= 0 ? parent.childNodes[index + 1] ?? null : null;
  };

  /**
   * One public message, and the boundary it draws in the turn's timeline.
   *
   * `atKnown` says whether `at_ms` is a real trace timing: only a stored or
   * streamed step carries one. An event-only replay has no timing to trust, so
   * it never invents a boundary (nor a segment interval).
   */
  const addMessage = (event, { atKnown = false } = {}) => {
    const key = communicationKey(event);
    const content = String(event.content ?? "");
    if (!content) return false;
    const ownAuthor = knownEventAuthor(event);
    // Плашка дочерней реплики — полный заголовок родительского агента
    // (Executor · задача [уровень]), а не короткое слово говорящего из
    // события; ключ автора (цвет) — из события (author_key), не из шага.
    const parentTitle = event.parent_id ? fullAgentTitleFor(event.parent_id) : null;
    const effectiveOwn = parentTitle
      ? { name: parentTitle, key: ownAuthor?.key ?? String(event.author_key ?? "").trim() }
      : ownAuthor;
    const own = effectiveOwn ? effectiveOwn.name : "";
    // Only a top-level replica may borrow the turn author's badge. A child
    // replica with no identity of its own hides its plate instead: painting
    // the main agent there would credit the main agent with a sub-agent's
    // words, however the replica arrived (live event, step frame, replay).
    const fallbackOk = !event.parent_id;
    const shown = effectiveOwn || (fallbackOk ? fallbackAuthor : { name: "", key: "" });
    let at = atKnown ? numberAt(event.at_ms) : null;
    // The message's own stamp whenever the wire carries one, trusted for
    // ordering (never for segment timing unless `atKnown`): it is what keeps
    // a message whose event arrives after later work in its chronological
    // place instead of at the end of the stream.
    let routeAt = numberAt(event.at_ms);
    const known = blocks.get(key);
    if (known) {
      // The trace carries full prose; a typed event may be capped by the wire.
      if (known.content !== content && (event._complete || !known.complete)) {
        known.content = content;
        known.text.innerHTML = renderMarkdown(content);
      }
      known.complete ||= Boolean(event._complete);
      // Typed-событие пришло раньше шага: токены подъезжают следом, с шагом.
      paintMessageUsage(known, event);
      if (effectiveOwn && (known.author !== effectiveOwn.name || known.ownKey !== effectiveOwn.key)) {
        known.own = effectiveOwn.name;
        known.ownKey = effectiveOwn.key;
        known.author = effectiveOwn.name;
        paintAuthorBadge(known.authorNode, effectiveOwn.name, effectiveOwn.key);
      } else if (!ownAuthor && known.fallbackOk && !known.author && fallbackAuthor.name) {
        known.author = fallbackAuthor.name;
        paintAuthorBadge(known.authorNode, fallbackAuthor.name, fallbackAuthor.key);
      }
      // У typed-события нет generation_id, у шага-кадра он есть. Если вызовы
      // этой генерации уже нарисованы, реплика должна стоять перед первым из
      // них: перестраиваем её место, когда идентификатор стал известен.
      if (viewMode === "segmented" && !event.parent_id) {
        const generation = generationOf(event);
        const anchor = generation ? findFirstGenerationCall(generation) : null;
        if (anchor) {
          const children = [...timeline.childNodes];
          const blockIndex = children.indexOf(known.el);
          const anchorIndex = children.indexOf(anchor.entry.container);
          if (blockIndex >= 0 && anchorIndex >= 0 && blockIndex > anchorIndex) {
            known.el.remove();
            blocks.delete(key);
            blockEls.delete(known.el);
            return addMessage(event, { atKnown });
          }
        }
      }
      // The same message arrived earlier as a typed event; its step frame now
      // supplies the real boundary, if it is the newest one.
      if (at != null && at >= boundaryAt && !currentExecution) boundaryAt = at;
      if (routeAt != null) known.at = routeAt;
      if (seqOf(event.step_id) != null) known.seq = seqOf(event.step_id);
      return true;
    }

    // A top-level utterance ends a segment. With child messages outside, a
    // sub-agent's public commentary ends its segment too, so the sentence
    // lands between the work before it and the work after it - unless it
    // belongs to a parallel batch: the batch segment stays open while its
    // siblings keep drawing beside the sentence, and instead arms a boundary
    // that the main agent's next top-level step cuts on.
    const batchRooted = viewMode === "segmented" && showChildMessagesOutside && Boolean(event.parent_id) && isBatchRooted(event);
    const closes = !event.parent_id || (viewMode === "segmented" && showChildMessagesOutside && !batchRooted);
    const segmentBefore = currentExecution;
    // Верхнеуровневая реплика вводит свой ответ модели: вызовы этой
    // генерации идут после неё, как бы поздно ни пришли её кадр или штамп.
    // Ставим её перед первым вызовом той же генерации: прежняя работа
    // остаётся до неё, а вызовы генерации — вместе после неё.
    const generation = viewMode === "segmented" && !event.parent_id ? generationOf(event) : null;
    const anchor = generation ? findFirstGenerationCall(generation) : null;
    if (anchor?.at != null) {
      routeAt = anchor.at;
      at = anchor.at;
    }
    const anchored = Boolean(anchor);
    // A message stamped before the segment now being built arrived late: it
    // belongs before that segment, and must neither close the segment (the
    // work after it is not ended by it) nor arm a batch boundary against it.
    const lateForSegment = !anchored && viewMode === "segmented" && routeAt != null && segmentBefore
      && routeAt < (segmentBefore.startAt ?? 0);
    // Steps already drawn in the segment this message closes, but stamped
    // after the message itself, were drawn only because the message event
    // reached the page after them. Hold them out and redraw them after the
    // sentence, where their stamps put them.
    // For a batch sentence the segment stays open for its siblings, so only
    // top-level steps are held: the main agent's own step drawn into the
    // batch panel before a late sentence event arrived belongs after it.
    let heldSteps = [];
    let anchorHistory = null;
    if (anchored) {
      heldSteps = stepsAfterAnchor(anchor.entry, anchor, generation);
      for (const drawn of [...heldSteps].reverse()) {
        anchor.entry.panel.remove(String(drawn.id));
        anchor.entry.steps.delete(String(drawn.id));
        stepPanels.delete(String(drawn.id));
      }
      if (anchor.entry !== segmentBefore) {
        // Реплика относится к уже закрытой прежней работе: режем этот
        // исторический сегмент перед его первым вызовом, не трогая текущий
        // (и любую более позднюю группу).
        anchorHistory = {
          next: nextTimelineChild(anchor.entry.container),
          endAt: anchor.entry.endAt ?? null,
          startAt: anchor.entry.startAt ?? 0,
        };
        dropEmptySegment(anchor.entry);
      }
    } else if ((closes || batchRooted) && !lateForSegment && viewMode === "segmented" && routeAt != null && segmentBefore) {
      const msgSeq = seqOf(event.step_id);
      for (const drawn of segmentBefore.steps.values()) {
        const drawnAt = numberAt(drawn.at_ms);
        // Lexicographic (at_ms, s<N>): at an equal stamp the step numbered
        // after the sentence happened after it and belongs after it.
        const drawnSeq = seqOf(drawn.id);
        const afterMsg = drawnAt != null && (drawnAt > routeAt
          || (drawnAt === routeAt && drawnSeq != null && msgSeq != null && drawnSeq > msgSeq));
        if (!afterMsg || String(drawn.id) === String(event.step_id ?? "")) continue;
        // Владение важнее штампа: шаг, нарисованный в этом сегменте по своей
        // цепочке родителя, остаётся в панели (в т.ч. позже своей реплики).
        if (ancestorSegmentForStep(drawn) === segmentBefore) continue;
        if (batchRooted && !closes && drawn.parent_id) continue;
        heldSteps.push(drawn);
      }
      heldSteps.sort((a, b) => (numberAt(a.at_ms) ?? 0) - (numberAt(b.at_ms) ?? 0));
      for (const drawn of [...heldSteps].reverse()) {
        segmentBefore.panel.remove(String(drawn.id));
        segmentBefore.steps.delete(String(drawn.id));
        stepPanels.delete(String(drawn.id));
      }
    }
    if (!closes || lateForSegment) {
      if (batchRooted && currentExecution && !lateForSegment) batchBoundaryPending = true;
    } else if (!anchored || anchor.entry === segmentBefore) {
      closeExecution({ endAt: at, routeAt });
    }
    if ((!anchored || anchor.entry === segmentBefore) && at != null && at >= boundaryAt) boundaryAt = at;
    const authorNode = h("span.msg__activityAuthor", !event.parent_id ? { dataset: { mainAgent: "true" } } : {});
    paintAuthorBadge(authorNode, shown.name, shown.key);
    const text = h("div.msg__activityText", { html: renderMarkdown(content) });
    const usage = h("span.step__usage.msg__activityUsage");
    const node = h("div.msg__activityMessage", { dataset: { kind: "message" } }, authorNode, text, usage);
    const messageSeq = seqOf(event.step_id);
    const block = { el: node, text, usage, authorNode, content, author: shown.name, own, ownKey: effectiveOwn ? effectiveOwn.key : "", fallbackOk, complete: Boolean(event._complete), at: routeAt, seq: anchored ? (anchor.seq ?? messageSeq) : messageSeq, parentId: event.parent_id ?? null, batchResolved: batchRooted };
    paintMessageUsage(block, event);
    blocks.set(key, block);
    blockEls.set(node, block);
    // In segmented mode a stamped message takes its chronological place
    // however the frames arrived; an unstamped one keeps arrival order.
    if (anchored && anchorHistory) {
      const reference = executions.includes(anchor.entry)
        ? nextTimelineChild(anchor.entry.container)
        : anchorHistory.next;
      timeline.insertBefore(node, reference && reference.parentNode === timeline ? reference : null);
    } else if (viewMode === "segmented" && routeAt != null) insertMessageNode(node, routeAt, block.seq);
    else timeline.append(node);
    if (heldSteps.length) {
      // A batch segment held open above only for its siblings: the held
      // top-level steps open the segment after the sentence, so cut it here
      // (an emptied segment removes itself, as in `closeExecution`).
      let seg;
      if (anchored && anchorHistory) {
        seg = buildExecution();
        seg.startAt = anchor.at ?? anchorHistory.startAt;
        seg.endAt = anchorHistory.endAt;
        executions.push(seg);
        const reference = nextTimelineChild(node);
        timeline.insertBefore(seg.container, reference && reference.parentNode === timeline ? reference : null);
      } else {
        if (!closes) closeExecution({ endAt: at, routeAt });
        seg = ensureExecution(0, turnElapsed());
      }
      for (const drawn of heldSteps) {
        seg.steps.set(String(drawn.id), drawn);
        stepPanels.set(String(drawn.id), seg);
        const drawnGeneration = !drawn.parent_id ? generationOf(drawn) : null;
        if (drawnGeneration) generationSegments.set(drawnGeneration, seg);
        if (drawn.kind === "plan") {
          planExecution = seg;
          showPlanInSlot(seg.panel);
        }
        seg.panel.upsert(drawn);
      }
      if (anchored && generation) generationSegments.set(generation, seg);
    }
    dropEmptySegments();
    refresh();
    return true;
  };

  /** Add a real trace step, or an event-only fallback when `synthetic` is set. */
  const addExecutionStep = (step, { synthetic = false } = {}) => {
    if (!step || typeof step !== "object" || !step.id) return false;
    const id = String(step.id);
    // A settled step never regresses: a running frame delivered after its
    // done/error frame (reordered arrival) must not reopen the row.
    const prevStep = modelSteps.get(id);
    if (prevStep && TERMINAL_STATUSES.has(prevStep.status) && step.status === "running") return false;
    const alreadyReal = realSteps.has(id);
    modelSteps.set(id, step);
    if (!synthetic) realSteps.add(id);
    if (viewMode === "combined") {
      const entry = stepPanels.get(id) ?? stepPanels.get(step.parent_id) ?? ensureExecution(0, turnElapsed());
      entry.steps.set(id, step);
      stepPanels.set(id, entry);
      if (step.kind === "plan") {
        planExecution = entry;
        showPlanInSlot(entry.panel);
      }
      entry.panel.upsert(step);
      refresh();
      return true;
    }
    if (showChildMessagesOutside && step.kind === "message" && step.parent_id && publicChildSteps.has(id)) {
      const stored = publicChildEvents.get(id);
      const content = String(step.body ?? "") || String(step.subtitle ?? "") || String(stored?.content ?? "");
      return addMessage({
        ...stored, kind: "message", step_id: id, parent_id: step.parent_id,
        at_ms: step.at_ms ?? stored?.at_ms, content, _complete: true,
        // Outside-реплика дочернего сообщения показывает токены его генерации.
        ...(step.tokens_in || step.tokens_out || step.generation_id || step.usage_state
          ? { tokens_in: step.tokens_in || 0, tokens_out: step.tokens_out || 0, generation_id: step.generation_id || null, usage_state: step.usage_state || null }
          : {}),
      }, { atKnown: true });
    }
    if (step.kind === "message" && !step.parent_id) {
      const event = eventFromStep(step);
      return event ? addMessage(event, { atKnown: !synthetic }) : false;
    }
    // A late frame belongs to its original segment, so a step already drawn is
    // patched where it is. A child not drawn yet belongs to its ancestor's
    // segment (ownership below), even when that segment was closed by the
    // ancestor's own public sentence: the executor's panel keeps all its
    // work, and its sentences stand outside it in a row.
    // Launching or ending a call never cuts a segment: the only boundaries
    // are the public messages drawn outside the panel.
    const isPlan = step.kind === "plan";
    // The main agent's next top-level step after a batch sibling's sentence
    // opens the segment after that sentence. A synthetic step counts too: an
    // event-only status is still the main agent speaking first, and the real
    // frame that follows it must patch the new segment, not the batch panel.
    if (batchBoundaryPending && currentExecution && !isPlan && !step.parent_id) {
      const at = numberAt(step.at_ms);
      const closing = currentExecution;
      closeExecution({ endAt: at });
      if (at != null && at >= boundaryAt) boundaryAt = at;
      batchBoundaryPending = false;
      // A placeholder drawn before the boundary was armed (a status event
      // that beat the batch sentences to the page) sits in the panel being
      // closed; lift it out so this frame redraws it after the sentences.
      const placed = stepPanels.get(id);
      if (placed === closing && !alreadyReal) {
        closing.panel.remove(id);
        closing.steps.delete(id);
        stepPanels.delete(id);
      }
    }
    const stepAt = numberAt(step.at_ms);
    const stepSeq = seqOf(id);
    // Ownership by parentage outranks the stamp interval: a step whose
    // ancestor chain is already drawn belongs to that ancestor's segment -
    // the open parent's, a batch sibling's batch panel, or a single
    // executor's own panel - however late it arrives or is stamped, even
    // after that executor's own public sentences closed the segment.
    // Parentless steps (the coordinator's own continuation) and steps whose
    // chain is not drawn yet fall through to the stamp interval below,
    // created between the standing neighbours when no segment covers them.
    const homeEntry = ancestorSegmentForStep(step);
    // Вызовы одного ответа модели остаются в панели своей генерации:
    // поздний вызов с чуть иным штампом не должен резать группу другим
    // сегментом. Участвуют только top-level вызовы; вложенные идут за родителем.
    const stepGeneration = !step.parent_id && CALL_STEP_KINDS.has(String(step.kind ?? ""))
      ? generationOf(step) : null;
    const owned = stepGeneration ? generationSegments.get(stepGeneration) : null;
    const generationEntry = owned && executions.includes(owned) ? owned : null;
    const intervalEntry = !isPlan && stepAt != null ? segmentForAt(stepAt, stepSeq) : null;
    const entry = stepPanels.get(id)
      ?? (isPlan ? planExecution : null)
      ?? homeEntry
      ?? generationEntry
      ?? intervalEntry
      ?? (isPlan ? ensureExecution(0, turnElapsed()) : ensureSegmentForAt(stepAt, stepSeq));
    if (stepGeneration && entry) generationSegments.set(stepGeneration, entry);
    if (isPlan) {
      planExecution = entry;
      showPlanInSlot(entry.panel);
    }
    entry.steps.set(id, step);
    stepPanels.set(id, entry);
    entry.panel.upsert(step);
    dropEmptySegments();
    // This arrival may have completed a batch parent chain for a sentence
    // drawn earlier (see resolveDeferredBatchMessages).
    resolveDeferredBatchMessages();
    const homeSeg = ancestorSegmentForStep(step)
      ?? ((step.kind === "agent" || isBatchContainer(step)) ? stepPanels.get(id) : null);
    if (homeSeg) sweepHomeSteps(homeSeg);
    repaintChildBadges();
    refresh();
    return true;
  };

  const addStatus = (event) => {
    const id = String(event.step_id ?? event.id ?? communicationKey(event));
    // The full trace wins: a compact replay must never erase its payload.
    if (realSteps.has(id)) return true;
    return addExecutionStep(stepFromStatus(event), { synthetic: true });
  };

  const addPublicMessage = (event) => {
    if (viewMode === "combined" || (!showChildMessagesOutside && event.parent_id)) {
      // Inside the block: the trace step is the row, so an event for a step
      // already drawn is a second copy of it; an event that arrives first
      // stands in for its step until the real frame patches the same row.
      const id = String(event.step_id);
      if (realSteps.has(id)) return true;
      return addExecutionStep(stepFromMessage(event), { synthetic: true });
    }
    if (event.parent_id && event.step_id) {
      const id = String(event.step_id);
      publicChildSteps.add(id);
      publicChildEvents.set(id, event);
      // Explicit public commentary belongs to the conversation, not to a
      // second copy inside the sub-agent's execution report.
      const entry = stepPanels.get(id);
      if (entry) {
        entry.panel.remove(id);
        entry.steps.delete(id);
        stepPanels.delete(id);
        // A historical segment whose only row was this replica is not a
        // segment at all; the current one is removed by its close instead.
        dropEmptySegment(entry);
      }
    }
    return addMessage(event);
  };

  const resetView = () => {
    for (const entry of executions) entry.panel.finish(0, false);
    blocks.clear();
    blockEls.clear();
    executions.length = 0;
    stepPanels.clear();
    realSteps.clear();
    publicChildSteps.clear();
    publicChildEvents.clear();
    generationSegments.clear();
    currentExecution = null;
    batchBoundaryPending = false;
    planExecution = null;
    boundaryAt = 0;
    timeline.replaceChildren();
  };

  refresh();

  return {
    el,

    get size() {
      return blocks.size;
    },

    get isEmpty() {
      return executions.every((entry) => entry.panel.isEmpty && !entry.panel.hasPlan);
    },

    get hasPlan() {
      return executions.some((entry) => entry.panel.hasPlan);
    },

    get mode() {
      return viewMode;
    },

    get childMessagesOutside() {
      return showChildMessagesOutside;
    },

    /** Record one public event; false when it is internal or the final answer. */
    add(event) {
      if (!isPublicCommunication(event)) return false;
      if (event.kind === "message") {
        if (!event.step_id) return false;
        modelEvents.set(communicationKey(event), event);
        return addPublicMessage(event);
      }
      modelEvents.set(communicationKey(event), event);
      return addStatus(event);
    },

    /** Record stored events; hydrate uses this same replay with the full trace. */
    apply(events) {
      replayEvents = [...(events ?? [])];
      for (const event of replayEvents) this.add(event);
      if (!liveRunning) closeExecution();
      return this;
    },

    /** A top-level message step is prose; work arrives through `upsert`. */
    observeStep(step) {
      const event = eventFromStep(step);
      return event?.kind === "message" ? addExecutionStep(step) : false;
    },

    /** The live reasoning controller: one panel per execution segment. */
    start(elapsedMs = 0) {
      storedLoader = null;
      liveRunning = true;
      turnStartedAt = Date.now() - Math.max(Number(elapsedMs) || 0, 0);
      boundaryAt = 0;
      ensureExecution(elapsedMs);
    },

    /**
     * The server's own count of the running turn (the `attached` frame).
     *
     * The history read that precedes an attach is older than the attach; only
     * this frame says how long the turn has really run, so the live clocks are
     * re-based on it. The segment keeps its own offset from the turn's start.
     */
    setElapsed(elapsedMs) {
      const elapsed = Number(elapsedMs);
      if (!Number.isFinite(elapsed) || elapsed < 0) return;
      turnStartedAt = Date.now() - elapsed;
      if (liveRunning && currentExecution) {
        currentExecution.panel.rebase(
          Math.max(elapsed - (currentExecution.startAt ?? 0), 0), elapsed,
        );
      }
    },

    upsert(step) {
      return addExecutionStep(step);
    },

    remove(id) {
      const key = String(id);
      modelSteps.delete(key);
      modelEvents.delete(`message:step:${key}`);
      modelEvents.delete(`status:step:${key}`);
      const entry = stepPanels.get(key);
      if (!entry) return;
      entry.panel.remove(key);
      entry.steps.delete(key);
      stepPanels.delete(key);
      realSteps.delete(key);
      refresh();
    },

    appendReasoning(id, delta) {
      const key = String(id);
      const known = modelSteps.get(key);
      if (known) modelSteps.set(key, { ...known, body: String(known.body ?? "") + delta });
      stepPanels.get(key)?.panel.appendReasoning(id, delta);
    },

    finish(durationMs, autoCollapse = true, usage = null) {
      // The server reports the whole turn. Each segment ends at its own next
      // boundary; this total closes the last one, and only a single panel
      // keeps the turn's tokens as-is.
      const single = executions.length === 1;
      let lastUsage = single ? usage : null;
      if (usage && !single && currentExecution) {
        // Неатрибутированный остаток серверного итога: генерации, у которых нет
        // строки ни в одном сегменте (финальный ответ без reasoning-шага),
        // относятся к последнему сегменту — он заканчивается вместе с ходом.
        const attributed = distinctGenerationUsage([...modelSteps.values()]);
        const residualIn = Math.max((usage.tokensIn || 0) - attributed.tokensIn, 0);
        const residualOut = Math.max((usage.tokensOut || 0) - attributed.tokensOut, 0);
        const residualMissing = Math.max((usage.tokensMissing || 0) - attributed.tokensMissing, 0);
        const residualKnown = Math.max((usage.generationsKnown || 0) - (attributed.generationsKnown || 0), 0);
        if (residualIn || residualOut || residualMissing || residualKnown) {
          const own = segmentUsage(currentExecution);
          lastUsage = {
            tokensIn: own.tokensIn + residualIn,
            tokensOut: own.tokensOut + residualOut,
            tokensMissing: own.tokensMissing + residualMissing,
            generationsKnown: (own.generationsKnown || 0) + residualKnown,
          };
        }
      }
      closeExecution({ durationMs, autoCollapse, usage: lastUsage });
      // Segments created historical (inserted before already-drawn later
      // work) were never current, so closing the current one misses them:
      // settle each at its own interval instead of leaving its clock running.
      for (const entry of executions) {
        if (entry.closed) continue;
        entry.closed = true;
        const exact = entry.endAt != null && entry.startAt != null && entry.endAt >= entry.startAt
          ? entry.endAt - entry.startAt
          : undefined;
        entry.panel.finish(exact, autoCollapse, segmentUsage(entry));
      }
      liveRunning = false;
      refresh();
    },

    setStepSource(source) {
      stepSource = source;
      for (const entry of executions) entry.panel.setStepSource(source);
    },

    setPlanCollapsed(collapsed) {
      for (const entry of executions) entry.panel.setPlanCollapsed(collapsed);
    },

    applyStoredPlan(stored) {
      const panel = (planExecution ?? ensureExecution(0, turnElapsed())).panel;
      showPlanInSlot(panel);
      panel.applyStoredPlan(stored);
      refresh();
    },

    /** Switch representation of the same steps, including the running turn. */
    setMode(next) {
      if (!["segmented", "combined"].includes(next) || next === viewMode) return this;
      viewMode = next;
      const trace = [...modelSteps.values()];
      replayEvents = [...modelEvents.values()];
      this.hydrate(trace, { loadStep: storedLoader, keepRunning: liveRunning });
      return this;
    },

    /** Draw a sub-agent's public messages outside its block, or inside it. */
    setChildMessagesOutside(value) {
      const next = Boolean(value);
      if (next === showChildMessagesOutside) return this;
      showChildMessagesOutside = next;
      // Nothing on this turn can move: combined draws child sentences inside
      // regardless, and a turn without any child replica renders the same
      // either way. The flag above is all the next rebuild needs.
      const hasChildMessages = [...modelSteps.values()].some((step) => step.kind === "message" && step.parent_id)
        || [...modelEvents.values()].some((event) => event.kind === "message" && event.parent_id);
      if (viewMode === "combined" || !hasChildMessages) return this;
      const trace = [...modelSteps.values()];
      replayEvents = [...modelEvents.values()];
      this.hydrate(trace, { loadStep: storedLoader, keepRunning: liveRunning });
      return this;
    },

    /** Rebuild a stored stream in one chronological order, with lazy payloads. */
    hydrate(steps, { loadStep = null, keepRunning = false, durationMs = null } = {}) {
      const resume = keepRunning && liveRunning;
      storedLoader = loadStep;
      liveRunning = resume;
      if (!resume) {
        turnStartedAt = null;
        boundaryAt = 0;
      }
      const trace = [...(steps ?? [])];
      const events = publicCommunications(replayEvents);
      resetView();
      modelSteps.clear();
      modelEvents.clear();
      for (const step of trace) modelSteps.set(String(step.id), step);
      for (const event of events) modelEvents.set(communicationKey(event), event);
      const traceIds = new Set(trace.map((step) => String(step.id)));
      const topMessages = new Set(trace.filter((step) => step.kind === "message" && !step.parent_id).map((step) => String(step.id)));
      const storedMessages = new Map(events
        .filter((event) => event.kind === "message" && topMessages.has(String(event.step_id)))
        .map((event) => [String(event.step_id), event]));
      const items = trace.map((step, order) => ({ step, at_ms: step.at_ms ?? 0, order }));
      let order = items.length;
      for (const event of events) {
        if (event.kind === "message") {
          if (!event.step_id || topMessages.has(String(event.step_id))) continue;
        } else if (traceIds.has(String(event.step_id ?? event.id))) continue;
        items.push({ event, at_ms: event.at_ms ?? 0, order: order++ });
      }
      items.sort((a, b) => (Number(a.at_ms) || 0) - (Number(b.at_ms) || 0) || a.order - b.order);

      rebuildBatch = true;
      for (const item of items) {
        if (item.event) {
          this.add(item.event);
          continue;
        }
        const step = item.step;
        if (viewMode === "combined") addExecutionStep(step);
        else if (step.kind === "message" && !step.parent_id) {
          const derived = eventFromStep(step);
          const stored = storedMessages.get(String(step.id));
          if (derived && stored) {
            addMessage(
              { ...derived, ...stored, kind: "message", step_id: step.id, content: derived.content, _complete: true },
              { atKnown: true },
            );
          } else if (derived) addMessage(derived, { atKnown: true });
          else if (stored) addMessage(stored);
        } else addExecutionStep(step);
      }
      rebuildBatch = false;
      for (const entry of executions) entry.panel.endDefer?.();
      // Every segment before a message already ended at that message's boundary;
      // the turn's own recorded total closes the last one (unknown when absent).
      if (!resume) closeExecution({ durationMs });
      refresh();
    },

    setAuthor(name, key = "") {
      fallbackAuthor = resolveAuthor(name, key);
      for (const entry of executions) entry.panel.refreshHeadline?.();
      for (const block of blocks.values()) {
        // Child replicas never take the turn author's badge, whenever it
        // becomes known; only eligible top-level blocks repaint.
        if (block.own || !block.fallbackOk) continue;
        block.author = fallbackAuthor.name;
        paintAuthorBadge(block.authorNode, fallbackAuthor.name, fallbackAuthor.key);
      }
      return this;
    },

    clear() {
      replayEvents = [];
      modelSteps.clear();
      modelEvents.clear();
      if (planSlot) {
        for (const node of planSlot.childNodes) node.hidden = true;
        planSlot.hidden = true;
      }
      storedLoader = null;
      liveRunning = false;
      turnStartedAt = null;
      boundaryAt = 0;
      resetView();
      refresh();
      return this;
    },
  };
}
