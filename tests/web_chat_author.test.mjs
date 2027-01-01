/**
 * The author badge: a coloured chip whose colour comes from the executor's
 * stable identity. No identity at all hides the badge - never "Grid", and
 * never an invented "unknown author" label.
 *
 * Run with the rest of the UI tests: `node --test tests/*.test.mjs`.
 */

import { afterEach, test } from "node:test";
import assert from "node:assert/strict";

import { installFakeDom } from "./fake_dom.mjs";

installFakeDom();
document.addEventListener ??= () => {};
document.removeEventListener ??= () => {};

const { authorColors, paintAuthorBadge, resolveAuthor } = await import("../apps/web_chat/js/ui/author.js");
const { createMessage } = await import("../apps/web_chat/js/ui/message.js");
const { createActivityView } = await import("../apps/web_chat/js/ui/activity.js");
const { createTranscript } = await import("../apps/web_chat/js/ui/transcript.js");

const views = [];
afterEach(() => {
  for (const view of views.splice(0)) view.clear?.();
});

const activityMessage = (fields = {}) => ({
  v: 1,
  id: "e1",
  kind: "message",
  visibility: "public",
  author: "",
  author_key: "",
  content: "Working on it.",
  status: "done",
  at: null,
  at_ms: 0,
  turn_id: "t1",
  step_id: "s1",
  parent_id: null,
  ...fields,
});

test("the badge colour is stable for an identity and differs between identities", () => {
  assert.deepEqual(authorColors("grid/coder"), authorColors("grid/coder"));
  assert.notDeepEqual(authorColors("ctx-one"), authorColors("ctx-two"));
  assert.equal(authorColors(""), null);
  assert.equal(authorColors(null), null);
});

test("a renamed executor keeps its colour, and the colour never comes from the name", () => {
  const first = document.createElement("span");
  const renamed = document.createElement("span");
  const sameName = document.createElement("span");
  paintAuthorBadge(first, "Executor: routing", "ctx-abc");
  paintAuthorBadge(renamed, "Executor: something else entirely", "ctx-abc");
  paintAuthorBadge(sameName, "Executor: routing", "ctx-xyz");
  assert.equal(first.textContent, "Executor: routing");
  assert.equal(renamed.style.backgroundColor, first.style.backgroundColor);
  assert.equal(renamed.style.color, first.style.color);
  assert.notEqual(sameName.style.backgroundColor, first.style.backgroundColor);
  assert.equal(first.dataset.authorKey, "ctx-abc");
  assert.equal(first.dataset.authorState, "known");
});

test("a replica with no identity at all hides its badge, and carries no colour", () => {
  const message = createMessage({ role: "assistant", content: "No one recorded." });
  views.push(message.activity);
  const badge = message.el.find("msg__author");
  assert.equal(badge.textContent, "");
  assert.equal(badge.hidden, true);
  assert.equal(badge.dataset.authorState, "absent");
  assert.equal(badge.style.backgroundColor, "");
  // The signature at the final text hides with it: no identity, no plate.
  const signature = message.el.find("msg__finalAuthor");
  assert.equal(signature.hidden, true);
  assert.equal(signature.textContent, "");
  assert.deepEqual(resolveAuthor("Grid"), { name: "", key: "" });
  assert.deepEqual(resolveAuthor("assistant"), { name: "", key: "" });
  // A genuine agent called Grid keeps its name once it carries an identity.
  assert.deepEqual(resolveAuthor("Grid", "grid/main"), { name: "Grid", key: "grid/main" });
});

test("a stored answer replays its author badge in its identity colour", () => {
  const message = createMessage({ role: "assistant", content: "Done.", author: "Coder", authorKey: "grid/coder" });
  views.push(message.activity);
  const badge = message.el.find("msg__author");
  assert.equal(badge.textContent, "Coder");
  assert.equal(badge.dataset.authorKey, "grid/coder");
  assert.equal(badge.style.backgroundColor, authorColors("grid/coder").background);
});

test("user and system bubbles name their role, unkeyed", () => {
  const asked = createMessage({ role: "user", content: "Please." });
  assert.equal(asked.el.find("msg__author").textContent, "You");
  assert.equal(asked.el.find("msg__author").dataset.authorState, "unkeyed");
  const marker = createMessage({ role: "system", content: "Context was compacted." });
  assert.equal(marker.el.find("msg__author").textContent, "System");
  assert.equal(marker.el.find("msg__author").dataset.authorState, "unkeyed");
});

test("routing renames a waiting bubble, and adopt replaces the placeholder with the stored author", () => {
  const message = createMessage({ role: "assistant", content: "", author: "Routing…" });
  views.push(message.activity);
  const badge = message.el.find("msg__author");
  assert.equal(badge.textContent, "Routing…");
  message.setAuthor("Coder", "grid/coder");
  assert.equal(badge.textContent, "Coder");
  assert.equal(badge.dataset.authorKey, "grid/coder");
  // The signature at the final text follows the same definitive author.
  assert.equal(message.el.find("msg__finalAuthor").textContent, "Coder");
  assert.equal(message.el.find("msg__finalAuthor").dataset.authorKey, "grid/coder");
  const waiting = createMessage({ role: "assistant", content: "", author: "Routing…" });
  views.push(waiting.activity);
  waiting.adopt({ author: "Coder", authorKey: "grid/coder" });
  assert.equal(waiting.el.find("msg__author").textContent, "Coder");
  assert.equal(waiting.el.find("msg__author").dataset.authorKey, "grid/coder");
  assert.equal(waiting.el.find("msg__finalAuthor").textContent, "Coder");
});

test("in the stream, unattributed words take the turn author and a child's keep their own", () => {
  const view = createActivityView();
  views.push(view);
  view.setAuthor("Coder", "grid/coder");
  view.apply([activityMessage({ id: "e1", step_id: "s1", content: "On it." })]);
  view.apply([activityMessage({
    id: "e2", step_id: "s2", parent_id: "call-1", content: "Found it.",
    author: "Researcher", author_key: "ctx-res-1",
  })]);
  const badges = view.el.findAll("msg__activityAuthor");
  assert.equal(badges.length, 2);
  assert.equal(badges[0].textContent, "Coder");
  assert.equal(badges[0].dataset.authorKey, "grid/coder");
  assert.equal(badges[1].textContent, "Researcher");
  assert.equal(badges[1].dataset.authorKey, "ctx-res-1");
  assert.notEqual(badges[0].style.backgroundColor, badges[1].style.backgroundColor);
  // A later rename of the turn's author must not repaint the child's words.
  view.setAuthor("Renamed Coder", "grid/coder");
  assert.equal(badges[1].textContent, "Researcher");
  assert.equal(badges[1].dataset.authorKey, "ctx-res-1");
});

test("an unattributed stream replica with no fallback hides its badge, never Grid or system", () => {
  const view = createActivityView();
  views.push(view);
  view.apply([activityMessage({ id: "e1", step_id: "s1", content: "Who said this?" })]);
  const badge = view.el.find("msg__activityAuthor");
  assert.equal(badge.textContent, "");
  assert.equal(badge.hidden, true);
  assert.equal(badge.dataset.authorState, "absent");
  // The role word older builds wrote by fallback is unattributed too.
  const legacy = createActivityView();
  views.push(legacy);
  legacy.apply([activityMessage({ id: "e9", step_id: "s9", author: "system", content: "Legacy words." })]);
  const legacyBadge = legacy.el.find("msg__activityAuthor");
  assert.equal(legacyBadge.textContent, "");
  assert.equal(legacyBadge.hidden, true);
});

test("history rendering passes the stored author and key to the badge", () => {
  const container = document.createElement("div");
  const transcript = createTranscript({
    container,
    emptyState: document.createElement("div"),
    jumpButton: document.createElement("button"),
  });
  transcript.render([
    { id: "m1", role: "assistant", content: "Done.", timestamp: 1, author: "Coder", author_key: "grid/coder", events: [], trace: [] },
    { id: "m2", role: "assistant", content: "Again.", timestamp: 2, events: [], trace: [] },
  ]);
  const badges = container.findAll("msg__author");
  // Each assistant answer carries the header badge and the signature at its
  // final text, both painted from the stored author.
  assert.equal(badges.length, 4);
  assert.equal(badges[0].textContent, "Coder");
  assert.equal(badges[0].dataset.authorKey, "grid/coder");
  assert.equal(badges[0].style.backgroundColor, authorColors("grid/coder").background);
  assert.equal(badges[1].textContent, "Coder");
  assert.equal(badges[1].dataset.authorKey, "grid/coder");
  assert.equal(badges[1].style.backgroundColor, authorColors("grid/coder").background);
  // The stored answer with no recorded author hides both plates.
  assert.equal(badges[2].textContent, "");
  assert.equal(badges[2].hidden, true);
  assert.equal(badges[2].dataset.authorState, "absent");
  assert.equal(badges[3].textContent, "");
  assert.equal(badges[3].hidden, true);
  assert.equal(badges[3].dataset.authorState, "absent");
});

test("the signature directly above the final text is the main agent's, after an external replica", () => {
  const message = createMessage({ role: "assistant", content: "Final answer.", author: "Coder", authorKey: "grid/coder" });
  views.push(message.activity);
  message.applyEvent(activityMessage({
    id: "child-1", step_id: "s-child", parent_id: "call-1",
    author: "Researcher", author_key: "ctx-res-1", content: "Found the route.",
  }));
  // The child's replica keeps its own badge in the activity stream...
  assert.equal(message.el.find("msg__activityAuthor").textContent, "Researcher");
  assert.equal(message.el.find("msg__activityAuthor").dataset.authorKey, "ctx-res-1");
  // ...and the signature immediately before the final text is the main
  // agent's, in the main agent's identity colour - never the child's.
  const signature = message.el.find("msg__finalAuthor");
  assert.equal(signature.hidden, false);
  assert.equal(signature.textContent, "Coder");
  assert.equal(signature.dataset.authorKey, "grid/coder");
  assert.equal(signature.style.backgroundColor, authorColors("grid/coder").background);
  assert.equal(signature.style.backgroundColor, message.el.find("msg__author").style.backgroundColor);
  // Бейдж автора теперь живёт в обёртке подписи (там же фактическая модель
  // хода): обёртка целиком — непосредственно перед финальным текстом.
  const siblings = [...message.el.childNodes];
  const body = message.el.find("msg__body");
  const sign = signature.parentNode;
  assert.equal(sign.classList.contains("msg__finalSign"), true);
  assert.equal(siblings[siblings.indexOf(sign) + 1], body);
});

test("an unattributed child replica never takes the main agent's badge, before or after routing", () => {
  const unattributedChild = activityMessage({
    id: "child-x", step_id: "m-child", parent_id: "call-1", author: "", author_key: "", content: "Child words.",
  });
  const unattributedTop = activityMessage({
    id: "top-x", step_id: "m-top", content: "Top words.",
  });

  // Routing already known when the replicas arrive: the child still hides.
  const routed = createActivityView();
  views.push(routed);
  routed.setAuthor("Coder", "grid/coder");
  routed.apply([unattributedChild, unattributedTop]);
  let badges = routed.el.findAll("msg__activityAuthor");
  assert.equal(badges.length, 2);
  assert.equal(badges[0].hidden, true);
  assert.equal(badges[0].textContent, "");
  assert.equal(badges[0].dataset.authorState, "absent");
  assert.equal(badges[0].style.backgroundColor, "");
  assert.equal(badges[0].dataset.authorKey, undefined);
  // The top-level replica with the same missing identity does fall back.
  assert.equal(badges[1].hidden, false);
  assert.equal(badges[1].textContent, "Coder");
  assert.equal(badges[1].dataset.authorKey, "grid/coder");
  assert.equal(badges[1].style.backgroundColor, authorColors("grid/coder").background);

  // Routing arrives late: it repaints the top-level block only.
  const late = createActivityView();
  views.push(late);
  late.apply([unattributedChild, unattributedTop]);
  badges = late.el.findAll("msg__activityAuthor");
  assert.equal(badges[0].hidden, true);
  assert.equal(badges[1].textContent, "");
  late.setAuthor("Coder", "grid/coder");
  assert.equal(badges[0].hidden, true);
  assert.equal(badges[0].textContent, "");
  assert.equal(badges[0].style.backgroundColor, "");
  assert.equal(badges[1].textContent, "Coder");
  assert.equal(badges[1].dataset.authorKey, "grid/coder");
});

test("hydration keeps an unattributed child replica badgeless while the top-level reply falls back", () => {
  const view = createActivityView();
  views.push(view);
  view.setAuthor("Coder", "grid/coder");
  view.apply([
    activityMessage({ id: "child-h", step_id: "m-child", parent_id: "call-1", author: "", author_key: "", content: "Child words.", at_ms: 1 }),
    activityMessage({ id: "top-h", step_id: "m-top", content: "Top words.", at_ms: 2 }),
  ]);
  view.hydrate([
    { id: "m-child", kind: "message", title: "Message", body: "Child words.", parent_id: "call-1", at_ms: 1 },
    { id: "m-top", kind: "message", title: "Message", body: "Top words.", at_ms: 2 },
  ]);
  const badges = view.el.findAll("msg__activityAuthor");
  assert.equal(badges.length, 2);
  assert.equal(badges[0].hidden, true);
  assert.equal(badges[0].textContent, "");
  assert.equal(badges[0].dataset.authorState, "absent");
  assert.equal(badges[1].hidden, false);
  assert.equal(badges[1].textContent, "Coder");
  assert.equal(badges[1].dataset.authorKey, "grid/coder");
});

test("the final signature appears only above an actual final text, never in waiting or on an empty answer", () => {
  const waiting = createMessage({ role: "assistant", content: "", author: "Coder", authorKey: "grid/coder" });
  views.push(waiting.activity);
  const signature = waiting.el.find("msg__finalAuthor");
  // Painted with the routing guess, but hidden while there is no text.
  assert.equal(signature.textContent, "Coder");
  assert.equal(signature.hidden, true);
  globalThis.requestAnimationFrame ??= (callback) => callback(0);
  globalThis.cancelAnimationFrame ??= () => {};
  waiting.appendText("Answer begins");
  assert.equal(signature.hidden, false);
  waiting.setText("");
  assert.equal(signature.hidden, true);
  waiting.setText("Final answer.");
  assert.equal(signature.hidden, false);
  assert.equal(signature.dataset.authorKey, "grid/coder");
  assert.equal(signature.style.backgroundColor, authorColors("grid/coder").background);

  const empty = createMessage({ role: "assistant", content: "", author: "Coder", authorKey: "grid/coder" });
  views.push(empty.activity);
  assert.equal(empty.el.find("msg__finalAuthor").hidden, true);

  // Stored history: the text is there from the start, so is the signature.
  const stored = createMessage({ role: "assistant", content: "Stored answer.", author: "Coder", authorKey: "grid/coder" });
  views.push(stored.activity);
  assert.equal(stored.el.find("msg__finalAuthor").hidden, false);
});

test("the turn plan is one card below the final text, updated in place across toggle replay", () => {
  const message = createMessage({ role: "assistant", content: "Working on it.", author: "Coder", authorKey: "grid/coder" });
  views.push(message.activity);
  const planStep = (id, title) => ({
    id, kind: "plan", title: "Plan", at_ms: 1,
    plan: { tasks: [{ id: "a", key: "", title, state: "ready", depends_on: [], turn: true }], total: 1 },
  });
  const placement = () => {
    const siblings = [...message.el.childNodes];
    const body = message.el.find("msg__body");
    const slot = message.el.find("msg__planSlot");
    assert.ok(slot, "plan slot exists");
    assert.ok(siblings.indexOf(slot) > siblings.indexOf(body), "plan slot is below the final text");
    const cards = message.el.findAll("planCard");
    assert.equal(cards.length, 1);
    assert.equal(cards[0].hidden, false);
    assert.ok(slot.childNodes.includes(cards[0]), "the one card lives in the slot");
    return cards[0];
  };

  message.activity.upsert(planStep("p1", "Research"));
  placement();
  assert.equal(message.el.find("planCard__title").textContent, "Research");

  // Same plan step re-emitted: updated in place, still the one card below.
  const first = placement();
  message.activity.upsert(planStep("p1", "Research updated"));
  assert.equal(placement(), first);
  assert.equal(message.el.find("planCard__title").textContent, "Research updated");

  // Toggle off/on replays through hydrate: still one card, in the same
  // place below the final text, with the same content (a fresh panel's card
  // takes the slot; the stale one is evicted, never duplicated).
  message.setChildMessagesOutside(false);
  placement();
  assert.equal(message.el.find("planCard__title").textContent, "Research updated");
  message.setChildMessagesOutside(true);
  placement();
  assert.equal(message.el.find("planCard__title").textContent, "Research updated");
});

test("keyed message badges are marked as the main agent, whatever the name", () => {
  const message = createMessage({ role: "assistant", content: "Done.", author: "Coder", authorKey: "grid/coder" });
  views.push(message.activity);
  const header = message.el.find("msg__author");
  const signature = message.el.find("msg__finalAuthor");
  assert.equal(header.dataset.mainAgent, "true");
  assert.equal(signature.dataset.mainAgent, "true");
  // The mark follows the identity, not the display name: a rename under the
  // same key keeps both plates marked, and losing the identity clears it.
  message.setAuthor("Someone Else", "grid/coder");
  assert.equal(header.textContent, "Someone Else");
  assert.equal(header.dataset.mainAgent, "true");
  assert.equal(signature.dataset.mainAgent, "true");
  message.setAuthor("", "");
  assert.equal(header.dataset.mainAgent, undefined);
  assert.equal(signature.dataset.mainAgent, undefined);
  // A named but unkeyed assistant plate is not marked either.
  const legacy = createMessage({ role: "assistant", content: "Done.", author: "Coder" });
  views.push(legacy.activity);
  assert.equal(legacy.el.find("msg__author").dataset.authorState, "unkeyed");
  assert.equal(legacy.el.find("msg__author").dataset.mainAgent, undefined);
});

test("role plates and child badges are never marked as the main agent", () => {
  const asked = createMessage({ role: "user", content: "Please." });
  assert.equal(asked.el.find("msg__author").dataset.mainAgent, undefined);
  const marker = createMessage({ role: "system", content: "Context was compacted." });
  assert.equal(marker.el.find("msg__author").dataset.mainAgent, undefined);

  // The activity view owns the mark on stream badges; a repaint through
  // paintAuthorBadge neither sets it for a child nor clears one it set.
  const plate = document.createElement("span");
  plate.classList?.add?.("msg__activityAuthor");
  paintAuthorBadge(plate, "Researcher", "ctx-res-1");
  assert.equal(plate.dataset.mainAgent, undefined);
  plate.dataset.mainAgent = "true";
  paintAuthorBadge(plate, "Researcher", "ctx-res-1");
  assert.equal(plate.dataset.mainAgent, "true");

  // In the stream itself a child's plate stays unmarked and keeps its own
  // identity colour; only the top-level plate may carry the main mark.
  const view = createActivityView();
  views.push(view);
  view.setAuthor("Coder", "grid/coder");
  view.apply([activityMessage({
    id: "e-child", step_id: "s-child", parent_id: "call-1",
    author: "Researcher", author_key: "ctx-res-1", content: "Found it.",
  })]);
  const child = view.el.find("msg__activityAuthor");
  assert.equal(child.dataset.authorKey, "ctx-res-1");
  assert.equal(child.dataset.mainAgent, undefined);
  assert.equal(child.style.backgroundColor, authorColors("ctx-res-1").background);
});
