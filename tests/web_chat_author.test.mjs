/**
 * The author badge: a coloured chip whose colour comes from the executor's
 * stable identity, and an unknown author shown as unknown - never "Grid".
 *
 * Run with the rest of the UI tests: `node --test tests/*.test.mjs`.
 */

import { afterEach, test } from "node:test";
import assert from "node:assert/strict";

import { installFakeDom } from "./fake_dom.mjs";

installFakeDom();
document.addEventListener ??= () => {};
document.removeEventListener ??= () => {};

const { authorColors, paintAuthorBadge, resolveAuthor, UNKNOWN_AUTHOR } = await import("../web_chat/js/ui/author.js");
const { createMessage } = await import("../web_chat/js/ui/message.js");
const { createActivityView } = await import("../web_chat/js/ui/activity.js");
const { createTranscript } = await import("../web_chat/js/ui/transcript.js");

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

test("an unnamed replica is an unknown author, not Grid, and carries no colour", () => {
  const message = createMessage({ role: "assistant", content: "No one recorded." });
  views.push(message.activity);
  const badge = message.el.find("msg__author");
  assert.equal(badge.textContent, UNKNOWN_AUTHOR);
  assert.equal(badge.dataset.authorState, "unknown");
  assert.equal(badge.style.backgroundColor, "");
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
  const waiting = createMessage({ role: "assistant", content: "", author: "Routing…" });
  views.push(waiting.activity);
  waiting.adopt({ author: "Coder", authorKey: "grid/coder" });
  assert.equal(waiting.el.find("msg__author").textContent, "Coder");
  assert.equal(waiting.el.find("msg__author").dataset.authorKey, "grid/coder");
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

test("an unattributed stream replica with no fallback is unknown, never Grid or system", () => {
  const view = createActivityView();
  views.push(view);
  view.apply([activityMessage({ id: "e1", step_id: "s1", content: "Who said this?" })]);
  const badge = view.el.find("msg__activityAuthor");
  assert.equal(badge.textContent, UNKNOWN_AUTHOR);
  assert.equal(badge.dataset.authorState, "unknown");
  // The role word older builds wrote by fallback is unattributed too.
  const legacy = createActivityView();
  views.push(legacy);
  legacy.apply([activityMessage({ id: "e9", step_id: "s9", author: "system", content: "Legacy words." })]);
  assert.equal(legacy.el.find("msg__activityAuthor").textContent, UNKNOWN_AUTHOR);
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
  assert.equal(badges.length, 2);
  assert.equal(badges[0].textContent, "Coder");
  assert.equal(badges[0].dataset.authorKey, "grid/coder");
  assert.equal(badges[0].style.backgroundColor, authorColors("grid/coder").background);
  assert.equal(badges[1].textContent, UNKNOWN_AUTHOR);
  assert.equal(badges[1].dataset.authorState, "unknown");
});
