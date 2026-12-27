/**
 * The reasoning panel: a live timeline of everything an answer was built from.
 *
 * Three levels of detail, each one click deeper, so the panel informs without
 * ever getting in the way of the answer:
 *
 *   1. **The headline** - "Thinking", "Reading config.yaml", then "Worked for
 *      12s · 7 steps" once the turn lands. Collapses itself when the answer
 *      arrives, unless the reader chose to keep it open.
 *   2. **The steps** - one row per thing the agent did, with its own duration
 *      and the context it touched shown as chips.
 *   3. **The payloads** - a step expands to its exact input and result; model
 *      reasoning is prose and always readable in place.
 *
 * A sub-agent's run is a step of kind `agent` that holds a timeline of its
 * own, and behaves like this panel in miniature: it shows what the sub-agent is
 * doing while it runs, folds away once it reports, and ends with that report.
 * Steps name their block with `parent_id`; the wire stays a flat list.
 *
 * Steps are addressed by id and updated in place: the server re-sends a step
 * when it completes, and reasoning arrives as deltas appended to a text node,
 * so a long turn never re-renders what the reader is already looking at.
 */

import { h, icon, replace } from "../lib/dom.js";
import { duration, plural, tokens } from "../lib/format.js";
import { renderMarkdown } from "../lib/markdown.js";
import { decorateMath } from "../lib/math.js";
import { ICONS } from "./icons.js";
import { toolFamily } from "../lib/languages.js";
import { renderPayload } from "./tool-payload.js";
import { createPlanCard } from "./plan-card.js";

/** The tokens a step spent, prompt first, completion second; "" when none. */
const usageText = (tokensIn, tokensOut) => {
  const parts = [];
  if (tokensIn > 0) parts.push(`↑${tokens(tokensIn)}`);
  if (tokensOut > 0) parts.push(`↓${tokens(tokensOut)}`);
  return parts.join(" ");
};

/**
 * Видимый текст состояния usage. У каждой строки есть текст, а не пустота:
 * known — числа (честный ноль виден как ``↑0 ↓0``), unknown — что показаний нет,
 * none — вызова модели за строкой не было. Частичный итог помечается ``+``.
 */
function stateUsageText({ tokensIn = 0, tokensOut = 0, state = "none", missing = 0 } = {}) {
  const numbers = usageText(tokensIn, tokensOut);
  if (numbers) return missing > 0 ? `${numbers} +` : numbers;
  if (state === "known") return "↑0 ↓0";
  if (state === "unknown" || missing > 0) return "usage unavailable";
  return "no model call";
}

/** Состояние строки по её полям; старые trace без ``usage_state`` выводим из цифр/id. */
function ownUsageState(step) {
  if (step.startup) return "none";
  if (step.usage_state) return step.usage_state;
  if ((step.tokens_in || 0) > 0 || (step.tokens_out || 0) > 0) return "known";
  return step.generation_id ? "unknown" : "none";
}

/**
 * Текст usage одной строки. Контейнер с серверным ``subtree_*`` разделяет две
 * величины: породившая генерация (свои токены строки) и расход внутри блока
 * (поддерево минус своя) — делегат виден отдельно, а не слит в один итог.
 * Обычная строка показывает только свою генерацию в своём состоянии.
 */
function rowUsageText(step) {
  if (step.subtree_tokens_in == null && step.subtree_tokens_out == null) {
    const state = ownUsageState(step);
    return stateUsageText({
      tokensIn: step.tokens_in || 0,
      tokensOut: step.tokens_out || 0,
      state,
      missing: (step.tokens_missing || 0) + (state === "unknown" ? 1 : 0),
    });
  }
  const ownIn = step.tokens_in || 0;
  const ownOut = step.tokens_out || 0;
  const delegateIn = Math.max((step.subtree_tokens_in || 0) - ownIn, 0);
  const delegateOut = Math.max((step.subtree_tokens_out || 0) - ownOut, 0);
  const ownState = ownUsageState(step);
  const ownMissing = ownState === "unknown" ? 1 : 0;
  const delegateMissing = Math.max((step.subtree_missing || 0) - ownMissing, 0);
  let text = stateUsageText({ tokensIn: ownIn, tokensOut: ownOut, state: ownState, missing: 0 });
  // Поддерево prepare — не делегирование, а вложенные вызовы; слово выбираем по виду.
  const insideLabel = step.kind === "prepare" ? "inside" : "delegate";
  if (step.delegate_generations != null) {
    // Серверные поля потомков точнее деривации из subtree: виден и нулевой
    // известный расход делегата, а не только ненулевой/неизвестный.
    if (step.delegate_generations > 0) {
      const dIn = step.delegate_tokens_in || 0;
      const dOut = step.delegate_tokens_out || 0;
      const dMissing = step.delegate_missing || 0;
      if (dIn || dOut) {
        text += ` · ${insideLabel} ${usageText(dIn, dOut)}${dMissing > 0 ? " +" : ""}`;
      } else if (dMissing > 0) {
        text += ` · ${insideLabel} usage unavailable`;
      } else {
        text += ` · ${insideLabel} ↑0 ↓0`;
      }
    }
    return text;
  }
  if (delegateIn || delegateOut) {
    text += ` · ${insideLabel} ${usageText(delegateIn, delegateOut)}${delegateMissing > 0 ? " +" : ""}`;
  } else if (delegateMissing > 0) {
    text += ` · ${insideLabel} usage unavailable`;
  }
  return text;
}

/**
 * Итог по distinct генерациям шагов — единственно корректная сумма по строкам.
 * Токены шага — shared-копия его генерации: reasoning и все tool-вызовы одного
 * ответа несут одни цифры, и сумма по строкам умножила бы генерацию на число
 * строк. Поэтому: по gid берём max (стрим может показать меньшее чтение раньше),
 * gid без единого known-шага — unknown (missing), startup/шаги без модели
 * пропускаем. Legacy-шаг без gid (старые trace) — отдельное слагаемое: его
 * идентичность уже не восстановить, честно считаем строку как есть.
 */
export function distinctGenerationUsage(steps) {
  const byGeneration = new Map();
  let tokensIn = 0;
  let tokensOut = 0;
  let missing = 0;
  for (const step of steps || []) {
    if (!step || step.startup) continue;
    const gid = step.generation_id;
    const stepIn = step.tokens_in || 0;
    const stepOut = step.tokens_out || 0;
    if (gid) {
      const known = step.usage_state === "known" || stepIn > 0 || stepOut > 0;
      const entry = byGeneration.get(gid) || { tokensIn: 0, tokensOut: 0, known: false };
      entry.tokensIn = Math.max(entry.tokensIn, stepIn);
      entry.tokensOut = Math.max(entry.tokensOut, stepOut);
      entry.known = entry.known || known;
      byGeneration.set(gid, entry);
    } else {
      tokensIn += stepIn;
      tokensOut += stepOut;
      if (step.usage_state === "unknown") missing += 1;
    }
  }
  let generationsKnown = 0;
  for (const entry of byGeneration.values()) {
    if (entry.known) {
      tokensIn += entry.tokensIn;
      tokensOut += entry.tokensOut;
      generationsKnown += 1;
    } else {
      missing += 1;
    }
  }
  // generationsKnown отличает «usage известен и равен нулю» от «usage нет».
  return { tokensIn, tokensOut, tokensMissing: missing, generationsKnown };
}

/** Steps whose body is prose the reader should see without clicking. */
const INLINE_BODY_KINDS = new Set(["reasoning", "message"]);
const MAX_VISIBLE_REFS = 6;

/** Set text only when it differs: a clock that ticks without changing the
 * string still costs a style recalculation. */
const write = (node, value) => {
  if (node.textContent !== value) node.textContent = value;
};

const stepIcon = (kind) => ICONS[kind] ?? ICONS.prepare;

/** An icon per tool family: one glance says what kind of work the step runs,
 * before its label, payload or colour say the same thing again in text. */
const FAMILY_ICONS = {
  read: "file", write: "edit", edit: "edit", delete: "trash",
  search: "search", web: "url", agent: "users", task: "timeline", shell: "tool",
};
const familyIcon = (step) => ICONS[FAMILY_ICONS[toolFamily(step.tool)] ?? ""] ?? stepIcon(step.kind);

/**
 * The head of a parallel batch: the agents icon when one of its calls hands
 * work to an agent (Agent, WebSpider, orchestrate), else the tool icon. The
 * calls it runs are its rows; before they arrive, the batch's own envelope
 * (`calls[].tool`) says the same.
 */
function batchIcon(step, rows) {
  const tools = [...rows.values()].flatMap((row) => { const tool = row.tool?.(); return tool ? [tool] : []; });
  if (!tools.length) {
    try {
      for (const call of JSON.parse(step.detail || "")?.calls ?? []) if (call?.tool) tools.push(call.tool);
    } catch {
      // Not a JSON envelope: no call is known yet.
    }
  }
  return tools.some((tool) => toolFamily(tool) === "agent") ? ICONS.users : ICONS.tool;
}

/** Retrofit a head's glyph in place, as a step row does when its tool appears. */
function setGlyph(glyph, path) {
  if (glyph.dataset.path !== path) { glyph.dataset.path = path; replace(glyph, icon(path, { size: 14 })); }
}

/** When a step ended: a running one never has, so it sorts after every settled one. */
const endAt = (step) => (step.status === "running" ? Infinity : (Number(step.at_ms) || 0) + (Number(step.duration_ms) || 0));
/** Two calls that never ended keep the order they started in. */
const startedAt = (step) => Number(step.at_ms) || 0;
/** Creation counter of a native step id (`s<N>`, legacy `legacy-<N>`), or null. */
const seqOf = (id) => {
  const match = /^(?:s|legacy-)(\d+)$/.exec(String(id ?? ""));
  return match ? Number(match[1]) : null;
};
/** Statuses a step never leaves: a stale running frame must not reopen it. */
const TERMINAL_STATUSES = new Set(["done", "error"]);
/**
 * Order by ending, then starting; at equal stamps the creation counter in
 * the id decides, so rows keep their chronological place however the frames
 * were delivered (a stored trace lists them in creation order).
 */
const byEnd = (a, b) => {
  const order = endAt(a) - endAt(b) || startedAt(a) - startedAt(b);
  if (order) return order;
  const seqA = seqOf(a.id);
  const seqB = seqOf(b.id);
  return seqA != null && seqB != null ? seqA - seqB : 0;
};

/** Steps that hold a timeline of their own: a sub-agent's run, or the
 * pre-model block (admission, history, routing, warm-up). */
const isContainerStep = (step) => step.kind === "agent" || step.kind === "prepare";

function refChip(ref) {
  const label = h("span", { text: ref.label });
  const glyph = icon(ICONS[ref.kind] ?? (ref.kind === "task" ? ICONS.check : ICONS.file), { size: 12 });
  const title = ref.detail || ref.label;
  if (ref.kind === "url" && /^https?:\/\//i.test(ref.detail)) {
    return h("a.refChip", { href: ref.detail, target: "_blank", rel: "noreferrer noopener", title }, glyph, label);
  }
  // A tracker id deep-links into the tracker: the same task, one click away.
  if (ref.kind === "task" && ref.detail) {
    return h("a.refChip", { href: `/tasks?task=${encodeURIComponent(ref.detail)}`, title: `Open ${ref.detail} in the tracker` }, glyph, label);
  }
  return h("span.refChip", { title }, glyph, label);
}

function refsRow(refs) {
  if (!refs?.length) return null;
  const visible = refs.slice(0, MAX_VISIBLE_REFS).map(refChip);
  if (refs.length > MAX_VISIBLE_REFS) {
    const rest = refs.slice(MAX_VISIBLE_REFS);
    visible.push(h("span.refChip.refChip--more", { title: rest.map((ref) => ref.detail || ref.label).join("\n") }, `+${rest.length}`));
  }
  return h("div.step__refs", {}, visible);
}

/**
 * The fold row an open row starts with - the panel's own headline in miniature:
 * what the row did and how long it took, and a click folds it from wherever the
 * reader is, so a long result needs no scrolling back up to its head.
 */
function createFoldBar() {
  const label = h("span.step__foldLabel");
  const time = h("span.step__foldTime");
  const el = h(
    "button.step__fold",
    { type: "button", "aria-label": "Fold" },
    h("span.step__foldChevron", {}, icon(ICONS.chevron, { size: 14 })),
    label,
    time,
  );
  return { el, label, time };
}

/** What a settled row says about itself: how it ended, and in how long. */
const outcomeText = (step) => {
  if (step.status === "running") return "Running";
  const verb = step.status === "error" ? "Failed after" : "Done in";
  return step.duration_ms == null ? (step.status === "error" ? "Failed" : "Done") : `${verb} ${duration(step.duration_ms)}`;
};

/** The parts every row shares: icon, title, subtitle, policy badge, timing. */
function stepHead(step, { rollup = false } = {}) {
  const parts = {
    glyph: h("span.step__icon", {}, icon(familyIcon(step), { size: 14 })),
    title: h("span.step__title", { text: step.title }),
    subtitle: h("span.step__subtitle"),
    // A block's closed head also says what it holds: a mark per step, and a
    // flag when something inside needs the reader.
    strip: rollup ? h("span.step__strip", { "aria-hidden": "true" }) : null,
    flag: rollup ? h("span.step__flag", { hidden: true }) : null,
    policy: h("span.step__policy", { hidden: true }),
    usage: h("span.step__usage"),
    timing: h("span.step__timing"),
    // A call held for the user's permission: Allow / Decline, outside the head button.
    approval: h("div.step__approval", { hidden: true }),
  };
  parts.head = h(
    "button.step__head",
    { type: "button", "aria-expanded": "false" },
    parts.glyph,
    h("span.step__label", {}, parts.title, parts.subtitle),
    parts.strip,
    parts.flag,
    parts.usage,
    parts.policy,
    parts.timing,
    h("span.step__chevron", {}, icon(ICONS.chevron, { size: 14 })),
  );
  return parts;
}

/** The tokens a step's model responses spent, when it spent any. */
function applyUsage(usage, next) {
  usage.textContent = rowUsageText(next);
}

function applyPolicy(policy, next) {
  policy.hidden = !next.policy;
  policy.textContent = next.policy?.label || "";
  policy.title = next.policy?.title || "";
  policy.dataset.decision = next.policy?.decision || "";
}

/**
 * The answer a held call waits for (core/action_policy.py): shown while the
 * badge carries an approval id, gone once the server reports the outcome.
 */
function applyApproval(node, next) {
  const pending = next.policy?.approval_id;
  if (!pending) {
    if (!node.hidden) {
      node.hidden = true;
      replace(node);
      delete node.dataset.approvalId;
    }
    return;
  }
  if (node.dataset.approvalId === pending) return;
  node.dataset.approvalId = pending;
  node.hidden = false;
  const why = next.policy.title || "";
  if (next.policy.approvals === "operator") {
    replace(node, h("span.step__approvalNote", { text: "An operator decides on this call.", title: why }));
    return;
  }
  const answer = (approve, remember = false) => () => {
    for (const button of node.querySelectorAll("button")) button.disabled = true;
    document.dispatchEvent(new CustomEvent("policy-review", { detail: { approvalId: pending, approve, remember } }));
  };
  replace(
    node,
    h("span.step__approvalNote", { text: "The policy asks before this call.", title: why }),
    h("button.btn.btn--primary.btn--xs", { type: "button", on: { click: answer(true) } }, "Allow"),
    h("button.btn.btn--ghost.btn--xs", { type: "button", title: "Allow this tool for the rest of this turn", on: { click: answer(true, true) } }, "Allow for this turn"),
    h("button.btn.btn--ghost.btn--xs", { type: "button", on: { click: answer(false) } }, "Decline"),
  );
}

/**
 * Open/close state a reader can take over: once they click, auto-management stops.
 * `onOpen` runs whenever the row opens - rows build their hidden content then.
 */
function disclosure(root, head, onOpen = null) {
  let pinned = false;
  const setOpen = (open) => {
    root.classList.toggle("is-open", open);
    head.setAttribute("aria-expanded", String(open));
    if (open) onOpen?.();
  };
  head.addEventListener("click", () => {
    pinned = true;
    setOpen(!root.classList.contains("is-open"));
  });
  /** Open or close on the panel's behalf, unless the reader has decided. */
  const suggest = (open) => {
    if (!pinned) setOpen(open);
  };
  /** The reader's own choice, made from somewhere other than the head. */
  const choose = (open) => {
    pinned = true;
    setOpen(open);
  };
  return { setOpen, suggest, choose };
}

/**
 * One timeline row. Returns handles so the panel can patch it in place rather
 * than rebuilding the DOM every time the server re-sends the step.
 *
 * What a row hides until it is opened - rendered thinking, tool input and
 * result - is built when it opens: a stored chat holds hundreds of steps,
 * some with tens of thousands of characters, and nearly all stay closed.
 */
/**
 * A step that left its payloads on the server (``lazy``): fetch its whole
 * record the first time it is opened and show it through *apply*.
 *
 * *load* is a provider (``() => loader``), asked at that moment, not when the
 * row is built: a live step has no stored message to ask about until its turn
 * ends, and the frame that announced it carries only its identity, labels and
 * status. The provider answers null while there is no source at all.
 *
 * @returns a promise of success, or null when nothing can fetch the step yet -
 * the row then stays stale, so opening it again loads it.
 */
function loadOnOpen(load, step, apply, placeholder = null) {
  const fetch = load?.();
  if (typeof fetch !== "function") return null;
  // A block that shows no payload of its own (a parallel batch, the pre-model
  // block) has nowhere to put the placeholder: it loads silently, and its
  // calls say what is happening.
  if (placeholder) replace(placeholder, h("p.payload__empty", { text: "Loading…" }));
  return fetch(step.id)
    .then((full) => {
      apply({ ...step, ...full, lazy: false });
      return true;
    })
    .catch(() => {
      if (placeholder) replace(placeholder, h("p.payload__empty", { text: "Could not load this step's details." }));
      return false;
    });
}

function createStepRow(step, load = null) {
  const inlineBody = INLINE_BODY_KINDS.has(step.kind);
  const { head, title, subtitle, policy, usage, timing, glyph, approval } = stepHead(step);
  const detail = h("div.step__detail");
  const refs = h("div.step__refsSlot");
  const body = inlineBody ? h("div.step__prose") : null;
  let latest = step;
  let stale = true;
  const payloadState = { input: {}, result: {} };
  let loading = false;

  /** Build the hidden part from the latest step; once per change, only when open. */
  const fill = () => {
    if (!stale) return;
    if (latest.lazy) {
      // A fetch already on its way paints when it lands; with no source yet the
      // row stays stale, so opening it again - or the source arriving - loads it.
      if (loading) return;
      const pending = loadOnOpen(load, latest, update, detail);
      if (!pending) return;
      loading = true;
      pending.then((ok) => { if (!ok) { loading = false; stale = true; } });
      return;
    }
    stale = false;
    // Streaming thinking is appended as it arrives; it is rendered once it lands.
    if (body && latest.status !== "running") {
      body.classList.remove("is-streaming");
      body.innerHTML = renderMarkdown(latest.body);
      decorateMath(body);
    }
    replace(detail, [
      renderPayload("Input", latest.input_payload, latest.detail, { state: payloadState.input, tool: latest.tool }),
      inlineBody ? null : renderPayload(latest.status === "error" ? "Error" : "Result", latest.result_payload, latest.body, { state: payloadState.result, tool: latest.tool, markdown: latest.kind === "agent" }),
    ].filter(Boolean));
  };

  // Thinking is short prose that folds itself; the fold row is for what a tool returned.
  const fold = inlineBody ? null : createFoldBar();
  const root = h("li.step", { dataset: {
    kind: step.kind, status: step.status, tone: step.tone || "neutral",
    family: toolFamily(step.tool),
  } }, head, approval, refs, fold?.el, body, detail);
  const { suggest, choose } = disclosure(root, head, fill);
  fold?.el.addEventListener("click", () => {
    choose(false);
    head.scrollIntoView?.({ block: "nearest" });
  });

  /** Thinking stays open while it streams and folds away once it lands. */
  const settle = () => {
    if (body) body.classList.remove("is-streaming");
    if (inlineBody) suggest(false);
  };

  /** Live reasoning: append text without re-parsing what is already rendered. */
  const appendDelta = (delta) => {
    if (!body) return;
    body.classList.add("is-streaming");
    body.append(document.createTextNode(delta));
  };

  const update = (next) => {
    root.dataset.status = next.status;
    root.dataset.tone = next.tone || "neutral";
    root.dataset.family = toolFamily(next.tool);
    // The icon follows the family: a call that reveals its tool retrofits
    // the glyph in place rather than rebuilding the head.
    const path = familyIcon(next);
    if (glyph.dataset.path !== path) { glyph.dataset.path = path; replace(glyph, icon(path, { size: 14 })); }
    title.textContent = next.title;
    // Reasoning has no summary until it lands; a running call keeps its arguments.
    subtitle.textContent = inlineBody && next.status === "running" ? "" : next.subtitle || "";
    applyPolicy(policy, next);
    applyApproval(approval, next);
    applyUsage(usage, next);
    timing.textContent = next.duration_ms == null ? "" : duration(next.duration_ms);
    if (fold) {
      fold.label.textContent = outcomeText(next);
      fold.time.textContent = rowUsageText(next);
    }
    replace(refs, refsRow(next.refs));
    latest = next;
    stale = true;
    if (root.classList.contains("is-open")) fill();
    const hasBlocks = Boolean(next.lazy || next.detail || next.input_payload) || Boolean(!inlineBody && (next.body || next.result_payload));
    root.classList.toggle("has-detail", hasBlocks || Boolean(inlineBody && (next.status === "running" || next.body)));
    if (inlineBody) suggest(next.status === "running");
  };

  update(step);
  const own = () => (approval.dataset.approvalId ? "approval" : latest.status === "error" ? "error" : "");
  return {
    root,
    kind: step.kind,
    update,
    appendDelta,
    settle,
    /** Ask again for a lazy step's record (the panel's step source arrived). */
    retry: () => {
      if (root.classList.contains("is-open")) fill();
    },
    activity: () => title.textContent,
    tick() {},
    tool: () => latest.tool, step: () => latest,
    mark: () => ({ kind: latest.kind, family: toolFamily(latest.tool), status: latest.status }),
    attention: own,
  };
}

/**
 * A public message said mid-turn, as one line of the trace: the panel is asked
 * to show it (`showPublicMessages`), but the message itself is read in its own
 * words elsewhere, so the trace only marks that the turn spoke - the words on a
 * single ellipsised line, with no payload to open and no clock to read.
 */
function createMessageRow(step) {
  const glyph = h("span.step__icon", {}, icon(ICONS.message, { size: 12 }));
  const text = h("span.step__messageText");
  // Промежуточное сообщение — строка того же ответа: его shared-токены видны
  // здесь так же, как на reasoning/tool-строках этой генерации.
  const usage = h("span.step__usage");
  const root = h(
    "li.step.step--message",
    { dataset: { kind: "message", status: step.status || "done" } },
    h("div.step__message", {}, glyph, text, usage),
  );
  let latest = step;
  /** What the line says: the message's own words, its summary when it has none. */
  const line = (next) => next.body || next.subtitle || next.title || "";
  const update = (next) => {
    latest = next;
    root.dataset.status = next.status || "done";
    applyUsage(usage, next);
    write(text, line(next));
    // The full sentence stays reachable when the ellipsis cuts it.
    if (text.title !== line(next)) text.title = line(next);
  };
  update(step);
  return {
    root,
    kind: "message",
    update,
    /** A message streams like a thought: the line grows as the words arrive. */
    appendDelta: (delta) => update({ ...latest, body: `${latest.body ?? ""}${delta}` }),
    settle: () => {},
    retry: () => {},
    activity: () => text.textContent,
    tick() {},
    tool: () => "", step: () => latest,
    mark: () => ({ kind: "message", family: "", status: latest.status }),
    attention: () => (latest.status === "error" ? "error" : ""),
  };
}

/**
 * The rows directly inside one list - the panel's, or a sub-agent block's -
 * and what they add up to: the latest activity for a live headline, the step
 * count for a settled one.
 */
function createTimeline(list) {
  const rows = new Map();
  return {
    list,
    rows,
    get size() {
      return rows.size;
    },
    /** What is happening right now, reaching into a running sub-agent. */
    activity() {
      return [...rows.values()].at(-1)?.activity() || "";
    },
    /**
     * Read the rows in the order they ended: the call that finished last - or
     * never did - is the last one. Rows keep their place while they run and
     * are updated in place, so a settled list is reordered here.
     */
    order() {
      const sorted = [...rows.entries()].sort((a, b) => byEnd(a[1].step(), b[1].step()));
      const wanted = sorted.map(([, row]) => row.root);
      // The map and the list can disagree - a row is moved into a run's block
      // and the map keeps its own order - so what the list shows decides.
      const shown = [...list.childNodes].filter((node) => node.dataset && rows.has(node.dataset.id));
      if (wanted.length === shown.length && wanted.every((node, at) => shown[at] === node)) return;
      for (const [id, row] of sorted) { rows.delete(id); rows.set(id, row); }
      for (const [, row] of sorted) list.append(row.root);
    },
    tick(now) {
      for (const row of rows.values()) row.tick(now);
    },
    /** What inside needs the reader, at any depth: a held call outranks a failure. */
    attention() {
      let found = "";
      for (const row of rows.values()) {
        const need = row.attention();
        if (need === "approval") return need;
        found ||= need;
      }
      return found;
    },
  };
}

/** The most marks a closed block draws; more steps share marks. */
const MAX_MARKS = 24;

/** One mark per step of a block, a run of steps folded into one mark past the cap. */
function stripMarks(rows) {
  const marks = [...rows.values()].map((row) => row.mark());
  if (marks.length <= MAX_MARKS) return marks;
  const size = Math.ceil(marks.length / MAX_MARKS);
  const merged = [];
  for (let at = 0; at < marks.length; at += size) {
    const run = marks.slice(at, at + size);
    const status = run.some((m) => m.status === "error") ? "error" : run.some((m) => m.status === "running") ? "running" : run[0].status;
    merged.push({ ...run[0], status });
  }
  return merged;
}

/** A sub-agent is asked in words; show them, not the JSON envelope they came in. */
function taskText(detail) {
  try {
    const args = JSON.parse(detail);
    const values = Object.values(args ?? {});
    if (values.length === 1 && typeof values[0] === "string") return values[0];
    // Agent tools take `input`; orchestrate takes `task` beside its settings.
    for (const key of ["input", "task"]) if (typeof args?.[key] === "string") return args[key];
  } catch {
    // Not JSON: already plain text.
  }
  return detail;
}

/**
 * The parallel tool's block (tools/parallel_tools.py): a container of the
 * calls it runs side by side, not a sub-agent asked in words. Its task is the
 * JSON envelope of the batch and its report the JSON of the results, so the
 * block shows its inner calls and its own subtitle, and nothing else.
 */
const isParallelStep = (step) => step.tool === "parallel" || step.title === "Parallel calls";
/** A run of calls the panel gathered itself, by the same rules a parallel batch is shown. */
const isSequenceStep = (step) => step.tool === "sequence" || step.tool === "startup";
/** The block of calls the host ran before the model was asked (set-up). */
const isStartupStep = (step) => step.tool === "startup";
/** A block that holds calls and shows no task or report of its own. */
const isBatchStep = (step) => isParallelStep(step) || isSequenceStep(step);

/**
 * A sub-agent's run: a row whose detail is the sub-agent's own timeline, framed
 * by the task it was given and the report it returned.
 *
 * @param {() => number} turnStart - when the turn began, for a live duration.
 */
function createAgentRow(step, turnStart, load = null) {
  const { head, glyph, title, subtitle, policy, usage, timing, approval, strip, flag } = stepHead(step, { rollup: true });
  const timeline = createTimeline(h("ol.agent__steps"));
  const fold = createFoldBar();
  const foldBar = fold.el;
  const foldLabel = fold.label;
  const foldTime = fold.time;
  const task = h("div.agent__task");
  const report = h("div.agent__report");
  const refs = h("div.step__refsSlot");
  const root = h(
    "li.step.has-detail",
    { dataset: { kind: step.kind, status: step.status, tone: step.tone || "neutral" } },
    head,
    approval,
    refs,
    h("div.step__agent", {}, foldBar, task, timeline.list, report),
  );
  let current = step;
  let stale = true;
  const payloadState = { input: {}, result: {} };
  let loading = false;
  /** The task and the report, built from the latest step when the block is open. */
  const fill = () => {
    if (!stale) return;
    if (current.lazy) {
      // See createStepRow: no source yet keeps the block retryable.
      if (loading) return;
      // A batch or the pre-model block never shows a report: its own payloads
      // are not what the reader reads, so a placeholder there would be left
      // behind once the record arrives.
      const silent = isBatchStep(current) || current.kind === "prepare";
      const pending = loadOnOpen(load, current, update, silent ? null : report);
      if (!pending) return;
      loading = true;
      pending.then((ok) => { if (!ok) { loading = false; stale = true; } });
      return;
    }
    stale = false;
    // A parallel batch is its inner calls: no task above them, no report below.
    // A failed batch is an exception the reader has to see: its error shows in
    // the report's place, never the JSON envelope of the batch or its report.
    if (isBatchStep(current)) {
      if (current.status === "error") {
        replace(report, renderPayload("Error", current.result_payload, current.body, { markdown: false, state: payloadState.result }));
      }
      return;
    }
    // The pre-model block is its operation rows: it has no task or report of
    // its own, only the steps that ran before the model was asked.
    if (current.kind === "prepare") return;
    const asked = taskText(current.detail);
    replace(task, renderPayload("Task", current.input_payload, asked, { markdown: asked !== current.detail, state: payloadState.input }));
    replace(report, renderPayload(current.status === "error" ? "Error" : "Report", current.result_payload, current.body, { markdown: current.status !== "error", state: payloadState.result }));
  };
  const { suggest, setOpen, choose } = disclosure(root, head, fill);
  foldBar.addEventListener("click", () => {
    choose(false);
    head.scrollIntoView?.({ block: "nearest" });
  });

  /** The fold row: the live activity and clock while it runs, the outcome once it reports. */
  const renderFold = (now = Date.now()) => {
    if (current.status === "running") {
      foldLabel.textContent = timeline.activity() || "Working";
      const base = turnStart();
      // A stored (or detached) block has no live turn to measure from: only
      // the interval the server froze is known, and an unknown one stays blank.
      const elapsed = base == null ? null : now - base - (current.at_ms ?? 0);
      // Before an `attached` frame re-bases the clock, a step that began after
      // the page's idea of the turn shows no time at all - never a false zero.
      foldTime.textContent = current.duration_ms != null
        ? duration(current.duration_ms)
        : elapsed == null || elapsed < 0 ? "" : duration(elapsed);
      return;
    }
    const count = timeline.size ? ` · ${plural(timeline.size, "step")}` : "";
    const verb = current.status === "error" ? "Failed after" : "Worked for";
    foldLabel.textContent = current.duration_ms == null ? plural(timeline.size, "step") : `${verb} ${duration(current.duration_ms)}${count}`;
    // Settled fold: контейнер показывает subtree-итог с детьми, не только вызов.
    foldTime.textContent = rowUsageText(current);
  };

  /** The strip of marks and the flag a closed block wears; only a change touches the DOM. */
  let drawn = "";
  const renderRollup = () => {
    const marks = stripMarks(timeline.rows);
    const signature = marks.map((m) => `${m.kind}/${m.family}/${m.status}`).join(" ");
    if (signature !== drawn) {
      drawn = signature;
      replace(strip, marks.map((m) => h("span.step__mark", { dataset: { kind: m.kind, family: m.family, status: m.status } })));
    }
    const need = timeline.attention();
    flag.hidden = !need;
    flag.dataset.kind = need;
    flag.title = need === "approval" ? "A call inside waits for you" : need ? "A step inside failed" : "";
  };

  const renderSubtitle = () => {
    renderRollup();
    renderFold();
    // A parallel batch says what it runs in its own subtitle (tool_summaries);
    // the JSON envelope of the batch is not words.
    // A failed batch says what broke - the first line of its error - instead
    // of only the count of calls that never reported.
    const asked = isBatchStep(current)
      ? (current.status === "error" ? String(current.body || "").split("\n")[0].trim() : "") || current.subtitle || ""
      : taskText(current.detail || "").replace(/\s+/g, " ").trim() || current.subtitle;
    if (current.status === "running") {
      subtitle.textContent = timeline.activity() || asked || "Starting";
      return;
    }
    // A run of calls says what it holds once: "4 calls: read ×2, grep" is
    // already a count, so the step count would only repeat it.
    const count = timeline.size && !isSequenceStep(current) ? plural(timeline.size, "step") : "";
    subtitle.textContent = [count, asked].filter(Boolean).join(" · ");
  };

  /** A parallel batch: its calls are read in the order they ended, and its head says whether it runs agents. */
  const renderBatch = () => {
    if (!isBatchStep(current)) return;
    timeline.order();
    setGlyph(glyph, isStartupStep(current) ? ICONS.prepare : batchIcon(current, timeline.rows));
  };

  const update = (next) => {
    const wasRunning = current.status === "running";
    current = next;
    root.dataset.status = next.status;
    root.dataset.tone = next.tone || "neutral";
    title.textContent = next.title;
    applyPolicy(policy, next);
    applyApproval(approval, next);
    applyUsage(usage, next);
    if (next.duration_ms != null) timing.textContent = duration(next.duration_ms);
    replace(refs, refsRow(next.refs));
    stale = true;
    if (root.classList.contains("is-open")) fill();
    renderSubtitle();
    renderBatch();
    // A parallel batch opens while its calls run so the reader sees which tools
    // and agents they are, then folds out of the way once it reports. A
    // sub-agent's own block stays closed while it works; the reader opens it.
    if (isBatchStep(next)) {
      if (next.status === "running") suggest(true);
      else if (wasRunning) suggest(false);
    }
    // A run the panel gathered itself is opened for a failure inside it: the
    // reader did not ask for that call, so it must not be the one they miss.
    if (isSequenceStep(next) && next.status === "error") suggest(true);
    // The pre-model block is the active branch while the turn is starting: it
    // opens so the reader sees admission, routing and warm-up, then folds once
    // the model is asked - from then on only a click reopens it.
    if (next.kind === "prepare") {
      if (next.status === "running") suggest(true);
      else if (wasRunning) suggest(false);
    }
  };

  update(step);
  return {
    root,
    kind: step.kind,
    timeline,
    update,
    appendDelta() {},
    settle: () => suggest(false),
    /** Ask again for a lazy step's record (the panel's step source arrived). */
    retry: () => {
      if (root.classList.contains("is-open")) fill();
    },
    activity: () => {
      const inner = current.status === "running" ? timeline.activity() : "";
      return inner ? `${title.textContent} › ${inner}` : title.textContent;
    },
    tool: () => current.tool, step: () => current,
    /** Called on the panel's ticker: a running block keeps its clock moving. */
    tick(now) {
      if (current.status !== "running") return;
      const base = turnStart();
      const elapsed = base == null ? null : now - base - (current.at_ms ?? 0);
      write(timing, elapsed != null && elapsed >= 0 ? duration(elapsed) : "");
      renderSubtitle();
      timeline.tick(now);
    },
    /** A child changed: refresh what the collapsed head says about it. */
    refresh: () => { timeline.order(); renderBatch(); renderSubtitle(); },
    mark: () => ({ kind: current.kind || step.kind, family: toolFamily(current.tool), status: current.status }),
    attention: () => (approval.dataset.approvalId ? "approval" : timeline.attention() || (current.status === "error" ? "error" : "")),
    /** Open for a held call inside, whatever the reader had closed: they must see it. */
    reveal: () => setOpen(true),
  };
}

/**
 * @returns the panel's element plus the handles the transcript drives it with.
 */
export function createReasoningPanel({ showPublicMessages = false } = {}) {
  const top = createTimeline(h("ol.reasoning__steps"));
  // The plan is a step of the trace, but the reader follows it outside the
  // panel, which folds away once the turn ends (ui/plan-card.js).
  const plan = createPlanCard();
  // Every row at any depth, by step id, with the timeline that holds it.
  const index = new Map();
  // Parent id -> child step ids, so rehoming a subtree costs its own size,
  // not a scan of the whole panel per upsert (entries are validated against
  // the index on lookup, so stale registrations are harmless).
  const childrenOf = new Map();
  const registerChild = (id, parentId) => {
    if (!parentId) return;
    const key = String(parentId);
    let set = childrenOf.get(key);
    if (!set) childrenOf.set(key, (set = new Set()));
    set.add(id);
  };
  const headline = h("span.reasoning__headline", { text: "Thinking" });
  const timer = h("span.reasoning__timer");

  const toggle = h(
    "button.reasoning__toggle",
    { type: "button", "aria-expanded": "false" },
    h("span.reasoning__chevron", {}, icon(ICONS.chevron, { size: 14 })),
    headline,
    timer,
  );

  const root = h("section.reasoning", { hidden: true, dataset: { state: "idle" } }, toggle, top.list);

  let running = false;
  // The page's clock at the moment this segment began, and at the moment the
  // turn began. A stored or detached trace has neither: its time is whatever
  // was recorded, and an unknown time stays unknown rather than counting up
  // from the epoch.
  let startedAt = null;
  let turnStartedAt = null;
  let ticker = null;
  let lastTick = 0;
  let pinnedOpen = false; // the reader opened or closed it; stop auto-managing
  let totalMs = null;
  let totalUsage = null; // the turn's tokens (input, output), when it reported them

  const setExpanded = (expanded) => {
    root.classList.toggle("is-expanded", expanded);
    toggle.setAttribute("aria-expanded", String(expanded));
  };

  toggle.addEventListener("click", () => {
    pinnedOpen = true;
    setExpanded(!root.classList.contains("is-expanded"));
  });

  const renderHeadline = () => {
    if (running) {
      const now = Date.now();
      write(headline, top.activity() || "Thinking");
      write(timer, startedAt == null ? "" : duration(now - startedAt));
      top.tick(now);
      return;
    }
    // Sub-agent steps live inside their blocks; the headline counts what the
    // agent itself did, so a delegation reads as one step, not twenty.
    const count = top.size;
    if (!count) return;
    write(headline, totalMs == null ? plural(count, "step") : `Worked for ${duration(totalMs)}`);
    const trailing = [];
    if (totalMs != null) trailing.push(`· ${plural(count, "step")}`);
    if (totalUsage) {
      const text = usageText(totalUsage.tokensIn, totalUsage.tokensOut);
      // Partial итог: известные генерации посчитаны, unknown только помечены плюсом.
      if (text) trailing.push(`· ${text}${totalUsage.tokensMissing > 0 ? " +" : ""}`);
      else if (totalUsage.generationsKnown > 0) {
        // Честный ноль: usage известен, но все генерации нулевые — пустой
        // headline выглядел бы как «usage нет».
        trailing.push(`· ↑0 ↓0${totalUsage.tokensMissing > 0 ? " +" : ""}`);
      } else if (totalUsage.tokensMissing > 0) trailing.push("· usage unavailable");
    }
    write(timer, trailing.join(" "));
  };

  /**
   * The clock ticks with the frame, not on its own timer.
   *
   * Reading a duration is a DOM write only when the string actually changed
   * (a tick a second at most while the turn runs), so a quiet turn costs no
   * layout at all - and the numbers land in the same frame that paints the
   * step they describe rather than a timer's 200 ms later.
   */
  const TICK_MS = 200;
  const requestTick = globalThis.requestAnimationFrame
    ? (fn) => globalThis.requestAnimationFrame(fn)
    : (fn) => setTimeout(() => fn(Date.now()), 16);
  const cancelTick = globalThis.requestAnimationFrame
    ? (handle) => globalThis.cancelAnimationFrame(handle)
    : (handle) => clearTimeout(handle);
  const tick = (now) => {
    if (!running) return;
    ticker = requestTick(tick);
    if (now - lastTick < TICK_MS) return;
    lastTick = now;
    renderHeadline();
  };

  /** The block a step belongs in: its sub-agent's, or the top when unknown. */
  const timelineFor = (step) => index.get(step.parent_id)?.row.timeline ?? top;

  /** Every sub-agent block above a row, innermost first. */
  const ancestors = function* (id) {
    for (let entry = index.get(index.get(id)?.parentId); entry; entry = index.get(entry.parentId)) yield entry.row;
  };

  // Fetches a stored step's whole record (hydrate's ``loadStep``); null while live.
  let stepLoader = null;
  // Where a live turn's lazy steps come from (setStepSource): a provider, so a
  // row built before the turn knows its chat still finds its record later.
  let stepSource = null;
  const loadFor = () => stepSource?.() ?? stepLoader;
  // A public message said mid-turn is a line of the trace only when the panel is
  // asked to show it (the single execution block); the answer's own words show
  // it everywhere else, so the panel would repeat the same sentence.
  const isPublicMessage = (step) => showPublicMessages && step.kind === "message";
  const makeRow = (step) =>
    isContainerStep(step)
      ? createAgentRow(step, () => turnStartedAt, loadFor)
      : isPublicMessage(step)
        ? createMessageRow(step)
        : createStepRow(step, loadFor);

  /**
   * A run of calls the panel reads as one block, the way a parallel batch is.
   *
   * The server groups only what it started together: a `parallel` call and the
   * pre-model block come with children of their own, and everything else
   * arrives flat. Calls of one model response that never overlap - each
   * starts after the one before it ended - are the same thing to read: one
   * line that opens into its calls, not a list the reader scrolls past. The
   * response's id is the boundary: calls without one, or of another response,
   * never join. The calls the host ran before the model was asked
   * (`startup`) are set apart the same way: one block of their own, never
   * among the model's calls, and never a share of the model's usage.
   *
   * The grouping is one calculation over a list's steps (`groupRuns`), made
   * again whenever the list changes - a step added, updated or retracted, a
   * late `generation_id`, a call that ended - so a live turn and a stored
   * trace read the same. A run whose first call and kind are unchanged keeps
   * its block, and with it what the reader opened; a call that leaves a run
   * stands on its own again. The wire stays flat.
   */
  const runs = new Map();  // each list's runs, outermost order
  // Rebuild batching: while deferDepth > 0, upsert/remove only place rows;
  // regroup/order/headline run once at flush. Rebuilding a long turn then
  // costs O(n) placements instead of an O(n) regroup per upsert.
  let deferDepth = 0;
  const deferredTimelines = new Set();
  const regroupSoon = (timeline) => {
    if (!timeline) return;
    if (deferDepth > 0) deferredTimelines.add(timeline);
    else regroup(timeline);
  };
  const flushDeferred = () => {
    const timelines = [...deferredTimelines];
    deferredTimelines.clear();
    for (const timeline of timelines) regroup(timeline);
    for (const { row } of index.values()) if (row.timeline) row.refresh?.();
    renderHeadline();
  };
  // Steps the top list shows elsewhere (the plan card, a public message) and
  // that still part the runs around them, as any other step does.
  const planBarriers = new Map();
  const hiddenBarriers = new Map();
  const CALL_KINDS = new Set(["tool", "agent", "mcp"]);
  const STARTUP = "startup";
  /** A call the host ran before the model was asked (``step.startup``, web_chat/trace.py). */
  const isStartupCall = (step) => Boolean(step) && step.startup === true;
  /** The model response a call came from; a run holds only one response's calls. */
  const generationOf = (step) => {
    if (isStartupCall(step)) return STARTUP;
    const id = step?.generation_id;
    return typeof id === "string" && id.trim() ? id : null;
  };
  /**
   * A call that may join a run: not a batch, not a thought or a message, and
   * from a known model response (or a marked set-up call). Two calls next to
   * each other in time may be two responses; without a generation id nothing
   * says they are one, so they stay rows of their own.
   */
  const isCall = (step) => Boolean(step) && CALL_KINDS.has(step.kind)
    && !isBatchStep(step) && Boolean(generationOf(step));
  /** A call whose place in a run the trace states: one with a time. A set-up
   *  call is known by its mark, so it needs no time. */
  const timed = (call) => isStartupCall(call)
    || (Number(call?.at_ms) > 0 || call?.duration_ms != null);

  /**
   * The usage a run reports: one generation counts once, however many of its
   * calls the run holds - every call of one model response carries that
   * response's usage, so adding the calls would count one answer twice. A
   * streaming call may carry an earlier, smaller reading of that usage; the
   * latest one is the response's. A set-up call has no model usage of its
   * own (the server gives it none), so its block reports none.
   */
  const runUsage = (calls) => {
    const byGeneration = new Map();
    let tokensIn = 0;
    let tokensOut = 0;
    for (const step of calls) {
      const generation = generationOf(step);
      if (!generation) {
        tokensIn += Number(step.tokens_in) || 0;
        tokensOut += Number(step.tokens_out) || 0;
        continue;
      }
      const spent = byGeneration.get(generation) ?? { tokensIn: 0, tokensOut: 0 };
      spent.tokensIn = Math.max(spent.tokensIn, Number(step.tokens_in) || 0);
      spent.tokensOut = Math.max(spent.tokensOut, Number(step.tokens_out) || 0);
      byGeneration.set(generation, spent);
    }
    for (const spent of byGeneration.values()) {
      tokensIn += spent.tokensIn;
      tokensOut += spent.tokensOut;
    }
    return { tokensIn, tokensOut };
  };

  /** What a run's own line says: its calls, counted as a parallel batch counts them. */
  const callSummary = (calls) => {
    const names = calls.map((step) => step.title).filter(Boolean);
    const counted = names.map((name) => (names.filter((other) => other === name).length > 1
      ? `${name} ×${names.filter((other) => other === name).length}`
      : name));
    return `${calls.length} calls: ${[...new Set(counted)].join(", ")}`;
  };

  /** The block's own step, rebuilt from the calls it holds right now. */
  const runStep = (open) => {
    const calls = open.members.map((id) => index.get(id)?.row.step()).filter(Boolean);
    const at = Math.min(...calls.map((step) => Number(step.at_ms) || 0));
    const running = calls.some((step) => step.status === "running");
    const failed = calls.some((step) => step.status === "error");
    const end = Math.max(...calls.map((step) => (step.status === "running"
      ? Infinity
      : (Number(step.at_ms) || 0) + (Number(step.duration_ms) || 0))));
    const { tokensIn, tokensOut } = runUsage(calls);
    const distinct = distinctGenerationUsage(calls);
    return {
      id: open.id,
      kind: "agent",
      title: open.startup ? "Set-up calls" : "Sequential calls",
      tool: open.startup ? STARTUP : "sequence",
      status: running ? "running" : failed ? "error" : "done",
      subtitle: callSummary(calls),
      detail: "", body: "", refs: [],
      at_ms: at,
      duration_ms: running || !Number.isFinite(end) ? null : Math.max(end - at, 0),
      tone: failed ? "error" : "neutral",
      policy: null,
      parent_id: open.parentId,
      tokens_in: tokensIn,
      tokens_out: tokensOut,
      // Состояние запуска как у обычной строки: startup-батч — none,
      // запуск с одними unknown-генерациями — unknown, с нулями — known.
      usage_state: open.startup
        ? "none"
        : distinct.tokensMissing > 0 && !distinct.tokensIn && !distinct.tokensOut
          ? "unknown"
          : "known",
      tokens_missing: distinct.tokensMissing,
    };
  };

  /** Put a call inside the run's block, in place of its list. */
  const moveIntoRun = (open, id) => {
    const entry = index.get(id);
    if (!entry) return;
    entry.timeline.rows.delete(id);
    open.container.timeline.rows.set(id, entry.row);
    open.container.timeline.list.append(entry.row.root);
    entry.timeline = open.container.timeline;
    entry.parentId = open.id;
  };

  /** The run's block, standing where its first call stood. */
  const openRun = (open) => {
    const first = index.get(open.members[0]);
    open.id = `seq:${open.parentId ?? "top"}:${open.members[0]}`;
    const row = makeRow(runStep(open));
    first.row.root.replaceWith(row.root);
    open.origin.rows.delete(open.members[0]);
    open.origin.rows.set(open.id, row);
    index.set(open.id, { row, timeline: open.origin, home: open.origin, parentId: open.parentId, homeParent: open.parentId });
    open.container = row;
    for (const id of open.members) moveIntoRun(open, id);
    open.origin.order();
    // A failure inside a run the reader never opened is one they would miss.
    if (row.step().status === "error") row.reveal();
  };

  const refreshRun = (open) => {
    open.container.update(runStep(open));
    open.origin.order();
  };

  /** A run not yet shown. */
  const newRun = (first, home) => ({
    id: null,
    parentId: first.step.parent_id ?? null,
    startup: isStartupCall(first.step),
    container: null,
    members: [],
    origin: home,
  });

  /**
   * The overlap two calls of one run may still show, in milliseconds.
   *
   * A call's start and the previous call's end are stamped from different
   * events, so back-to-back calls leave a few tens of milliseconds of overlap
   * on the trace: two `beads_show` calls 78 ms apart read as overlapping by
   * 89 ms although they ran one after the other. That is the stamp, not
   * concurrency; a real overlap is seconds long.
   */
  const OVERLAP_SLACK_MS = 300;

  /**
   * Whether another step came or went between two calls.
   *
   * A run is one uninterrupted stretch of calls. Anything else of the list
   * that started or ended between the previous call's end and the next one's
   * start - a parallel batch, a sub-agent, a thought, a public message, the
   * plan - says the work moved on, and the next call is not their continuation.
   */
  const interruptedBetween = (others, members, from, to) => {
    if (!(to > from)) return false;
    for (const step of others) {
      if (!step || members.includes(step.id)) continue;
      // A call of a model response is read in its turn above: one that starts
      // between two calls ends the run there. One that only ended between
      // them ran beside the run's call, not between the two.
      if (isCall(step) && !isStartupCall(step)) continue;
      const start = Number(step.at_ms);
      if (!Number.isFinite(start)) continue;
      if (start > from && start < to) return true;
      if (step.status === "running" || step.duration_ms == null) continue;
      const ended = start + Number(step.duration_ms);
      if (ended > from && ended < to) return true;
    }
    return false;
  };

  /** Whether `item` continues the open run: one kind, one response, no real overlap, nothing between. */
  const continuesRun = (open, item, others) => {
    const first = open[0].step;
    const step = item.step;
    if (isStartupCall(first) || isStartupCall(step)) return isStartupCall(first) && isStartupCall(step);
    if (generationOf(first) !== generationOf(step)) return false;
    const last = open.at(-1).step;
    const endedAt = last.status !== "running" && last.duration_ms != null
      ? (Number(last.at_ms) || 0) + Number(last.duration_ms)
      : Infinity;
    const start = Number(step.at_ms) || 0;
    if (!(start + OVERLAP_SLACK_MS >= endedAt)) return false;
    return !interruptedBetween(others, [...open, item].map((member) => member.step.id), Math.min(endedAt, start), Math.max(endedAt, start));
  };

  /**
   * The runs a list's steps make: `{step}` items in the order they started,
   * and the steps the list shows elsewhere (`others`). Every call is read in
   * turn: one that continues the open run joins it, anything else ends it. A
   * run of one call is no run.
   */
  const groupRuns = (items, others = []) => {
    // Not the panel's own clock of the same name: a call's place in time.
    const callStart = (step) => Number(step.at_ms) || 0;
    const sorted = [...items, ...others.map((step) => ({ step }))]
      .sort((a, b) => callStart(a.step) - callStart(b.step));
    const found = [];
    let open = null;
    const flush = () => {
      if (open?.length > 1) found.push(open);
      open = null;
    };
    for (const item of sorted) {
      if (!isCall(item.step) || !timed(item.step)) {
        flush();
        continue;
      }
      if (open && continuesRun(open, item, sorted.map((other) => other.step))) {
        open.push(item);
        continue;
      }
      flush();
      open = [item];
    }
    flush();
    return found;
  };

  /**
   * Show a list's runs as they are now. A run whose first call and kind did
   * not change keeps its block (and the reader's folding of it) and takes or
   * gives up calls in place; any other run is built anew, and a run with
   * fewer than two calls left is gone, its call standing on its own again.
   */
  const regroup = (timeline) => {
    if (!timeline) return;
    const items = [];
    for (const [id, entry] of index) {
      if (entry.home !== timeline || isSequenceStep(entry.row.step())) continue;
      items.push({ id, entry, step: entry.row.step() });
    }
    const others = timeline === top ? [...planBarriers.values(), ...hiddenBarriers.values()] : [];
    const wanted = groupRuns(items, others);
    const previous = runs.get(timeline) ?? [];
    const placed = new Set(wanted.flat().map((member) => member.id));
    const next = [];
    const kept = new Set();
    for (const members of wanted) {
      const first = members[0];
      const old = previous.find((run) => !kept.has(run) && run.members[0] === first.id
        && Boolean(run.startup) === isStartupCall(first.step));
      const run = old ?? newRun(first, timeline);
      if (old) kept.add(old);
      run.members = members.map((member) => member.id);
      if (run.container) {
        for (const id of run.members) moveIntoRun(run, id);
        refreshRun(run);
      } else {
        openRun(run);
      }
      next.push(run);
    }
    // A call no run holds any more stands where it started.
    for (const run of previous) {
      for (const id of run.members) {
        if (placed.has(id)) continue;
        const entry = index.get(id);
        if (!entry || entry.home !== timeline) continue;
        entry.timeline.rows.delete(id);
        timeline.rows.set(id, entry.row);
        timeline.list.append(entry.row.root);
        entry.timeline = timeline;
        entry.parentId = entry.homeParent;
      }
    }
    for (const run of previous) {
      if (kept.has(run)) continue;
      run.container.root.remove();
      run.origin.rows.delete(run.id);
      index.delete(run.id);
    }
    if (next.length) runs.set(timeline, next); else runs.delete(timeline);
    timeline.order();
    for (const run of next) run.container.refresh();
  };

  return {
    el: root,
    planEl: plan.el,

    /** Whether this answer shows a plan card. */
    get hasPlan() {
      return plan.hasPlan;
    },

    /** Fold the plan card, or open it (ui/plan-card.js: the reader's choice stands). */
    setPlanCollapsed(collapsed) {
      plan.setCollapsed(collapsed);
    },

    /**
     * Where a live step's whole record comes from: a provider of a loader,
     * ``() => ((stepId) => Promise) | null``. A stored chat hands its loader to
     * `hydrate` instead; a live turn has no stored message id yet.
     */
    setStepSource(source) {
      stepSource = source;
      // A card the reader opened before its source existed loads now.
      for (const { row } of index.values()) row.retry?.();
    },

    /**
     * Show the plan a stored chat saved, when no plan step of this answer
     * already shows one. A saved plan may be an older turn's, so it shows as
     * the whole plan, never as this answer's request.
     */
    applyStoredPlan(stored) {
      if (plan.hasPlan) return;
      plan.update(stored, { scoped: false });
      plan.setCollapsed(false);
    },

    get isEmpty() {
      return index.size === 0;
    },

    /** A turn started (or, when reattaching, started `elapsedMs` ago): show it live and open. */
    start(elapsedMs = 0, turnElapsedMs = elapsedMs) {
      running = true;
      startedAt = Date.now() - elapsedMs;
      turnStartedAt = Date.now() - turnElapsedMs;
      totalMs = null;
      totalUsage = null;
      pinnedOpen = false;
      root.hidden = false;
      root.dataset.state = "running";
      setExpanded(true);
      renderHeadline();
      lastTick = 0;
      if (ticker != null) cancelTick(ticker);
      ticker = requestTick(tick);
    },

    /**
     * Re-base the live clocks on the server's own count of the running turn.
     *
     * A page that attaches reads the conversation first and the turn's
     * `attached` frame second; only the frame knows how long the turn has
     * really run. The segment keeps its own elapsed (`segmentElapsedMs`), its
     * rows keep measuring from the turn's start.
     */
    rebase(segmentElapsedMs = 0, turnElapsedMs = segmentElapsedMs) {
      if (!running) return;
      startedAt = Date.now() - Math.max(Number(segmentElapsedMs) || 0, 0);
      turnStartedAt = Date.now() - Math.max(Number(turnElapsedMs) || 0, 0);
      renderHeadline();
    },

    /** Create or patch a step, addressed by `step.id`, inside its sub-agent's block. */
    upsert(step) {
      if (step.kind === "plan") {
        // The plan is its own card, between what the agent did before it and
        // after: a run of calls never spans it.
        plan.update(step);
        planBarriers.set(step.id, step);
        regroupSoon(top);
        return;
      }
      // A top-level message is public communication, not process: the message
      // shows it in its own words (ui/activity.js), so the panel would be a
      // second copy of the same sentence - unless it was built to show public
      // messages (``showPublicMessages``), where the sentence is one compact line
      // in its chronological place. A nested message stays: it is part of the
      // sub-agent's report and never a message of this turn.
      if (step.kind === "message" && !step.parent_id && !showPublicMessages) {
        // The sentence is shown elsewhere, but it still ends the run of calls
        // it was said between.
        hiddenBarriers.set(step.id, step);
        regroupSoon(top);
        return;
      }
      root.hidden = false;
      const existing = index.get(step.id);
      // A terminal row never regresses: a running frame odometered before the
      // settled one (reordered delivery) must not reopen a finished step.
      if (existing && TERMINAL_STATUSES.has(existing.row.step().status) && step.status === "running") return;
      if (existing && isContainerStep(existing.row.step()) === isContainerStep(step)) {
        existing.row.update(step);
      } else {
        // A call becomes an agent block once its sub-agent starts: rebuild the
        // row in place, keeping its position.
        const row = makeRow(step);
        const timeline = existing?.timeline ?? timelineFor(step);
        if (existing) existing.row.root.replaceWith(row.root);
        else timeline.list.append(row.root);
        timeline.rows.set(step.id, row);
        index.set(step.id, { row, timeline, home: existing?.home ?? timeline,
          parentId: existing?.homeParent ?? step.parent_id, homeParent: existing?.homeParent ?? step.parent_id });
        registerChild(step.id, index.get(step.id).parentId);
      }
      // A child drawn before its parent arrived stands in an outer list as an
      // orphan; once the parent row (and the block timeline it holds) exists,
      // move the orphan into the block it belongs to, descendants included.
      {
        const parentTimeline = index.get(step.id).row.timeline;
        if (parentTimeline) {
          const queue = [step.id];
          const seen = new Set(queue);
          while (queue.length) {
            const parentId = queue.shift();
            const target = parentId === step.id ? parentTimeline : index.get(parentId)?.row.timeline;
            if (!target) continue;
            for (const childId of [...(childrenOf.get(parentId) ?? [])]) {
              if (seen.has(childId)) continue;
              const childEntry = index.get(childId);
              if (!childEntry || childEntry.parentId !== parentId) continue;
              seen.add(childId);
              queue.push(childId);
              if (childEntry.timeline === target) continue;
              const oldHome = childEntry.home;
              childEntry.timeline.rows.delete(childId);
              childEntry.timeline = target;
              childEntry.home = target;
              target.rows.set(childId, childEntry.row);
              target.list.append(childEntry.row.root);
              if (oldHome && oldHome !== target) {
                oldHome.rows.delete(childId);
                regroupSoon(oldHome);
              }
            }
          }
          regroupSoon(parentTimeline);
        }
      }
      // The list's runs are read again from its steps: a new call may join or
      // end one, an updated one may have ended, changed its generation or
      // its time - the run's own line follows what its calls did.
      regroupSoon(index.get(step.id).home);
      // Read in the order things ended: the call that finished last (or is
      // still running) is the last one, at every level of the panel.
      if (deferDepth > 0) deferredTimelines.add(index.get(step.id).timeline);
      else index.get(step.id).timeline.order();
      const held = index.get(step.id).row.attention() === "approval";
      for (const block of ancestors(step.id)) {
        if (deferDepth === 0) block.refresh();
        if (held) block.reveal();
      }
      if (deferDepth === 0) renderHeadline();
    },

    /** Begin a rebuild batch: row placements only, regroup deferred to the flush. */
    beginDefer() {
      deferDepth += 1;
    },

    /** End a rebuild batch; at depth zero regroup/order/headline run once. */
    endDefer() {
      if (deferDepth <= 0) return;
      deferDepth -= 1;
      if (deferDepth === 0) flushDeferred();
    },

    /** Drop a step the server retracted (an empty reasoning block). */
    remove(id) {
      const entry = index.get(id);
      if (!entry) return;
      // A call inside a run takes its leave from the run's own line: with one
      // call left the group is gone and that call stands on its own again.
      const home = entry.home;
      planBarriers.delete(id);
      hiddenBarriers.delete(id);
      entry.row.root.remove();
      entry.timeline.rows.delete(id);
      const parents = [...ancestors(id)];
      index.delete(id);
      regroupSoon(home);
      for (const block of parents) block.refresh();
      if (!index.size) root.hidden = true;
      if (deferDepth === 0) renderHeadline();
    },

    /** Stream a fragment into an open reasoning step, at any depth. */
    appendReasoning(id, delta) {
      index.get(id)?.row.appendDelta(delta);
    },

    /** The turn ended: settle the headline and step back out of the way.
     * Idempotent - both `done` and the socket closing settle the same turn. */
    finish(durationMs, autoCollapse = true, usage = null) {
      if (!running && totalMs != null) return;
      running = false;
      if (ticker != null) cancelTick(ticker);
      ticker = null;
      // `undefined` is a live turn settling: its own clock is the truth.
      // `null` is a stored trace with no recorded time: unknown, never invented.
      totalMs = durationMs === undefined
        ? (startedAt == null ? null : Date.now() - startedAt)
        : durationMs;
      // The server's own count of the turn's tokens, when it said them.
      // Частичный итог с одними unknown тоже usage: headline покажет недоступность.
      if (usage && (usage.tokensIn || usage.tokensOut || usage.tokensMissing)) totalUsage = usage;
      else if (usage && usage.generationsKnown > 0) totalUsage = usage;
      root.dataset.state = "idle";
      root.hidden = index.size === 0;
      for (const { row } of index.values()) row.settle();
      if (!pinnedOpen && autoCollapse) setExpanded(false);
      renderHeadline();
    },

    /**
     * Render a stored trace from a reloaded conversation, collapsed.
     * `loadStep(id)` fetches the whole record of a step stored as ``lazy``.
     */
    hydrate(steps, { loadStep = null, durationMs = null, tokensIn = null, tokensOut = null, tokensMissing = null, generationsKnown = null } = {}) {
      stepLoader = loadStep;
      // A stored answer's plan starts folded; the transcript opens the newest.
      plan.setCollapsed(true);
      steps = steps ?? [];
      if (!steps.length) return;
      // The plan is a step of the trace like any other: it is upserted (into
      // its card) so that it still parts the runs around it, as it does live.
      for (const step of steps) this.upsert(step);
      // Итог сохранённого хода: сначала серверный total из metadata сообщения
      // (сумма recorder по distinct генерациям при persist). Его нет у старых
      // trace — тогда distinct-сумма по всем шагам: shared-копии одной
      // генерации на reasoning/tool/message строках не складываются повторно,
      // а вложенные генерации субагентов не теряются за outermost-фильтром.
      const computed = distinctGenerationUsage(steps);
      const usage = tokensIn == null && tokensOut == null
        ? computed
        : {
            tokensIn: tokensIn || 0,
            tokensOut: tokensOut || 0,
            tokensMissing: tokensMissing || 0,
            generationsKnown: generationsKnown || 0,
          };
      // Only the stored turn's own duration is a total: summing step intervals
      // is wrong (parallel calls overlap), and without a total the time stays
      // unknown - the headline then counts steps instead of inventing it.
      this.finish(durationMs, true, usage);
      setExpanded(false);
    },
  };
}
