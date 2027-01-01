/**
 * Public agent messages alternate with full execution panels. A message closes
 * the panel before it; reasoning and calls after it form the next one. Stored
 * traces and typed events rebuild the same stream without duplicate statuses.
 *
 * Run with the rest of the UI tests: `node --test tests/*.test.mjs`.
 */

import { readFileSync } from "node:fs";
import { afterEach, test } from "node:test";
import assert from "node:assert/strict";

import { installFakeDom } from "./fake_dom.mjs";

installFakeDom();
document.addEventListener ??= () => {};
document.removeEventListener ??= () => {};

const { createActivityView, eventFromStep, isPublicCommunication, publicCommunications } = await import("../apps/web_chat/js/ui/activity.js");
const { createMessage } = await import("../apps/web_chat/js/ui/message.js");
const { createTranscript } = await import("../apps/web_chat/js/ui/transcript.js");
const { createReasoningPanel } = await import("../apps/web_chat/js/ui/reasoning.js");

let clock = 0;

// A started turn keeps its panels' clocks ticking until the view is cleared.
// Without requestAnimationFrame (the fake DOM) a tick is a 16 ms setTimeout, so
// a view left live at a test's end held the process open after every test had
// passed. Every view is cleared once its test is over.
const views = [];
afterEach(() => {
  for (const view of views.splice(0)) view.clear();
});

const createView = (options) => {
  const view = createActivityView(options);
  views.push(view);
  return view;
};

/** One step frame of a live turn, as web_chat/trace.py puts it on the wire. */
const step = (id, fields = {}) => ({
  id,
  kind: "tool",
  title: id,
  status: "done",
  subtitle: "",
  detail: "",
  body: "",
  refs: [],
  at_ms: clock++,
  duration_ms: 1,
  tone: "neutral",
  policy: null,
  parent_id: null,
  ...fields,
});

/** One typed event, as web_chat/observer.py serialises it. */
const event = (id, fields = {}) => ({
  v: 1,
  id,
  kind: "message",
  visibility: "public",
  author: "",
  author_key: "",
  content: "",
  status: "done",
  at: null,
  at_ms: 0,
  turn_id: "t1",
  message_id: "m2",
  step_id: null,
  parent_id: null,
  ...fields,
});

const transcript = () => createTranscript({
  container: document.createElement("div"),
  emptyState: document.createElement("div"),
  jumpButton: document.createElement("button"),
});

const timelineKinds = (view) => view.el.find("msg__activityTimeline").childNodes.map((node) => {
  if (node.classList.contains("msg__activityMessage")) return "message";
  if (node.classList.contains("msg__activityExecution")) return "execution";
  return "unknown";
});

const stepTitles = (root) => root.findAll("step").map((row) =>
  row.find("step__messageText")?.textContent ?? row.find("step__title")?.textContent ?? "");

test("only public messages and statuses reach the stream", () => {
  const view = createView();
  assert.equal(view.add(event("e1", { kind: "report", visibility: "internal", content: "think", step_id: "s1" })), false);
  assert.equal(view.add(event("e2", { kind: "status", visibility: "internal", content: "Read secrets.env", step_id: "s2" })), false);
  assert.equal(view.add({ kind: "message", visibility: "public" }), false);
  assert.equal(isPublicCommunication(null), false);
  assert.equal(view.size, 0);
  assert.equal(view.isEmpty, true);
  assert.equal(view.el.hidden, true);
});

test("narration is prose, work is the main panel, and the answer is not drawn twice", () => {
  const view = createView();
  view.apply([
    event("e1", { step_id: "s2", author: "coder", content: "Reading **the** diff." }),
    event("e2", { kind: "status", step_id: "s3", content: "Ran the tests" }),
    event("e3", { author: "coder", content: "All **green**." }),
  ]);

  assert.equal(view.size, 1);
  assert.equal(view.el.findAll("msg__activityMessage").length, 1);
  assert.match(view.el.find("msg__activityText").innerHTML, /<strong>the<\/strong> diff/);
  assert.equal(view.el.find("msg__activityAuthor").textContent, "coder");
  assert.equal(view.el.findAll("reasoning").length, 1);
  assert.deepEqual(stepTitles(view.el), ["Ran the tests"]);
  assert.equal(view.el.findAll("msg__activityWork").length, 0);
  assert.equal(view.el.findAll("msg__activityText").length, 1);
  assert.equal(view.el.hidden, false);
});

test("the activity view escapes what the agent wrote", () => {
  const view = createView();
  view.add(event("e1", { step_id: "s1", content: "<script>alert(1)</script>" }));
  const html = view.el.find("msg__activityText").innerHTML;
  assert.equal(html.includes("<script"), false);
  assert.match(html, /&lt;script&gt;/);
});

test("messages and full execution panels alternate, and late updates stay in their segment", () => {
  const view = createView();
  view.apply([
    event("e1", { step_id: "s1", content: "I will inspect the configuration." }),
    event("e2", { kind: "status", step_id: "s2", content: "Read config.yaml" }),
    event("e3", { kind: "status", step_id: "s3", content: "Ran tests" }),
    event("e4", { step_id: "s4", content: "The tests exposed a regression." }),
    event("e5", { kind: "status", step_id: "s5", content: "Checking the fix", status: "running" }),
  ]);

  assert.deepEqual(timelineKinds(view), ["message", "execution", "message", "execution"]);
  const executions = view.el.findAll("msg__activityExecution");
  assert.equal(executions.length, 2);
  assert.deepEqual(stepTitles(executions[0]), ["Read config.yaml", "Ran tests"]);
  assert.deepEqual(stepTitles(executions[1]), ["Checking the fix"]);
  assert.equal(view.el.findAll("msg__activityWork").length, 0);

  view.apply([event("e3-replay", { kind: "status", step_id: "s3", content: "Ran tests", status: "error" })]);
  assert.equal(executions[0].findAll("step")[1].dataset.status, "error");
  assert.equal(executions[1].find("step").dataset.status, "running");
  assert.equal(view.el.findAll("msg__activityExecution").length, 2);
});

test("each live message closes its execution panel and the next step opens another", () => {
  const view = createView();
  view.start();
  view.upsert(step("s1", { title: "Read config.yaml", status: "running" }));
  const first = view.el.find("reasoning");
  assert.equal(first.dataset.state, "running");
  assert.equal(first.find("reasoning__toggle").getAttribute("aria-expanded"), "true");

  view.upsert(step("m1", { kind: "message", body: "The config is loaded." }));
  assert.equal(first.dataset.state, "idle");
  assert.equal(first.find("reasoning__toggle").getAttribute("aria-expanded"), "false");

  view.upsert(step("s2", { title: "Run tests", status: "running" }));
  const panels = view.el.findAll("reasoning");
  assert.equal(panels.length, 2);
  const second = panels[1];
  assert.equal(second.dataset.state, "running");
  assert.equal(second.find("reasoning__toggle").getAttribute("aria-expanded"), "true");
  assert.deepEqual(timelineKinds(view), ["execution", "message", "execution"]);

  // A late frame patches the first panel; it does not reopen or move the step.
  view.upsert(step("s1", { title: "Read config.yaml", status: "error" }));
  assert.equal(first.find("step").dataset.status, "error");
  assert.equal(view.el.findAll("reasoning").length, 2);

  view.finish(1200, true);
  assert.equal(second.dataset.state, "idle");
  assert.equal(second.find("reasoning__toggle").getAttribute("aria-expanded"), "false");
});

test("a sub-agent's work after a message stays in its block, the sentence stands after it", () => {
  const view = createView();
  view.start();
  view.upsert(step("a1", { kind: "agent", title: "coder", status: "running" }));
  view.upsert(step("c1", { title: "Read app.py", parent_id: "a1" }));
  view.upsert(step("m1", { kind: "message", body: "The sub-agent is reading the code." }));

  // The sub-agent keeps working after the main agent has spoken. By parentage
  // its new steps belong to its own block, which stays whole above the
  // sentence; a fragment of orphan rows after the message is the bug this
  // ownership rule replaced.
  view.upsert(step("c2", { title: "Grep symbols", parent_id: "a1", status: "running" }));

  assert.deepEqual(timelineKinds(view), ["execution", "message"]);
  const [first] = view.el.findAll("msg__activityExecution");
  assert.deepEqual(stepTitles(first), ["coder", "Read app.py", "Grep symbols"]);

  // The same trace reloaded lays the stream out exactly the same way.
  const stored = createView();
  stored.hydrate([
    step("a1", { kind: "agent", title: "coder", at_ms: 0, status: "running" }),
    step("c1", { title: "Read app.py", parent_id: "a1", at_ms: 10 }),
    step("m1", { kind: "message", body: "The sub-agent is reading the code.", at_ms: 20 }),
    step("c2", { title: "Grep symbols", parent_id: "a1", at_ms: 30, status: "running" }),
  ]);
  assert.deepEqual(timelineKinds(stored), ["execution", "message"]);
  const storedExecutions = stored.el.findAll("msg__activityExecution");
  assert.deepEqual(stepTitles(storedExecutions[0]), ["coder", "Read app.py", "Grep symbols"]);
});

test("a message before a call survives the answer, final output and reconnect", () => {
  const first = event("e1", { step_id: "s2", author: "coder", content: "Let me check the diff." });
  const status = event("e2", { kind: "status", step_id: "s3", content: "Read app.py" });
  const final = event("e3", { author: "coder", content: "Done." });
  const stored = [first, status, final];

  const message = createMessage({ role: "assistant", content: "Done.", author: "coder", events: stored });
  assert.equal(message.activity.size, 1);
  assert.match(message.el.find("msg__activityText").innerHTML, /check the diff/);
  assert.deepEqual(stepTitles(message.el), ["Read app.py"]);

  message.setText("Done in 2s.");
  message.setWaiting(false);
  message.observeStep(step("s2", { kind: "message", body: "Let me check the diff." }));
  message.adopt({ id: "m2", versions: null, checkpoint: null, events: stored });

  assert.equal(message.el.findAll("msg__activityMessage").length, 1);
  assert.equal(message.el.findAll("reasoning").length, 1);
  assert.match(message.el.find("msg__activityText").innerHTML, /check the diff/);
  assert.equal(message.el.find("msg__activityAuthor").textContent, "coder");
});

test("live message steps and stored events share one prose block", () => {
  const view = createView();
  view.start();
  assert.equal(view.upsert(step("s2", { kind: "message", body: "Reading it now." })), true);
  assert.equal(view.observeStep(step("s2", { kind: "message", body: "Reading it now." })), true);
  view.apply([event("ev-1", { step_id: "s2", author: "coder", content: "Reading it now." })]);
  assert.equal(view.size, 1);
  assert.equal(view.el.findAll("msg__activityMessage").length, 1);
  assert.equal(view.el.find("msg__activityAuthor").textContent, "coder");
  view.finish();
});

test("narration without an author takes the agent the turn was routed to", () => {
  const message = createMessage({ role: "assistant", author: "Routing…" });
  message.observeStep(step("s2", { kind: "message", body: "On it." }));
  message.setAuthor("coder");
  assert.equal(message.el.find("msg__activityAuthor").textContent, "coder");
  assert.equal(message.el.find("msg__activityAuthor").hidden, false);
});

test("full trace prose is never replaced by a capped public event", () => {
  const full = `begin ${"x".repeat(20_100)} end`;
  const capped = full.slice(0, 20_000);
  const view = createView();
  view.start();
  view.upsert(step("m1", { kind: "message", body: full }));
  view.add(event("e1", { step_id: "m1", content: capped }));
  assert.ok(view.el.find("msg__activityText").innerHTML.includes(full));
  view.finish();

  const stored = createView();
  stored.apply([event("e1", { step_id: "m1", content: capped })]);
  stored.hydrate([step("m1", { kind: "message", body: full })]);
  assert.ok(stored.el.find("msg__activityText").innerHTML.includes(full));
});

test("plan updates after a message reuse the turn's one plan card", () => {
  const plan = (id, title) => step(id, {
    kind: "plan",
    title: "Plan",
    plan: { tasks: [{ id: "a", key: "", title, state: "ready", depends_on: [], turn: true }], total: 1 },
  });
  const view = createView();
  view.start();
  view.upsert(plan("p1", "Research"));
  view.upsert(step("s1", { title: "Read config.yaml" }));
  view.upsert(step("m1", { kind: "message", body: "The plan is underway." }));
  view.upsert(plan("p2", "Research updated"));

  assert.equal(view.el.findAll("planCard").length, 1);
  assert.equal(view.el.find("planCard__title").textContent, "Research updated");
  view.finish();
});

test("each live segment reports its own usage, not the whole turn's", () => {
  const view = createView();
  view.start();
  view.upsert(step("s1", { title: "First", tokens_in: 2, tokens_out: 1 }));
  view.upsert(step("m1", { kind: "message", body: "First stage done." }));
  view.upsert(step("s2", { title: "Second", tokens_in: 3, tokens_out: 4 }));
  view.finish(90_000, true, { tokensIn: 100, tokensOut: 100 });

  const timers = view.el.findAll("reasoning__timer").map((node) => node.textContent);
  assert.match(timers[0], /↑2.*↓1/);
  // Остаток серверного итога — генерации без своей строки (финальный ответ):
  // он относится к последнему сегменту, ход заканчивается вместе с ним.
  assert.match(timers[1], /↑98.*↓99/);
  assert.equal(timers[0].includes("↑100"), false);
});

test("one-block mode puts public messages in the full reasoning timeline", () => {
  const view = createView({ mode: "combined" });
  view.start();
  view.upsert(step("s1", { title: "Read config.yaml" }));
  view.upsert(step("m1", { kind: "message", title: "Narration", body: "Reading the config." }));
  view.add(event("e1", { step_id: "m1", content: "Reading the config." }));
  view.upsert(step("s2", { title: "Run tests" }));

  const panel = view.el.find("reasoning");
  assert.equal(view.el.findAll("reasoning").length, 1);
  assert.deepEqual(stepTitles(panel), ["Read config.yaml", "Reading the config.", "Run tests"]);
  assert.equal(view.el.findAll("msg__activityMessage").length, 0);
  assert.equal(view.mode, "combined");
  view.finish();
});

test("the transcript mode switch reprojects messages already on screen", () => {
  const t = transcript();
  const message = t.add({
    role: "assistant",
    content: "Done.",
    author: "coder",
    events: [event("e1", { step_id: "m1", content: "I will inspect the diff." })],
  });
  message.activity.upsert(step("s1", { title: "Read config.yaml" }));

  t.setExecutionMode("combined");
  assert.equal(message.el.findAll("reasoning").length, 1);
  assert.deepEqual(stepTitles(message.el.find("reasoning")), ["I will inspect the diff.", "Read config.yaml"]);
  assert.equal(message.el.findAll("msg__activityMessage").length, 0);

  t.setExecutionMode("segmented");
  assert.deepEqual(timelineKinds(message.activity), ["message", "execution"]);
  assert.equal(message.el.findAll("msg__activityMessage").length, 1);
});

test("execution mode control lives in the assistant message actions", () => {
  let toggled = 0;
  const message = createMessage({
    role: "assistant",
    content: "Done.",
    onExecutionModeToggle: () => { toggled += 1; },
  });
  const button = message.el.find("msgAction--executionMode");
  assert.ok(button);
  assert.equal(button.getAttribute("aria-label"), "Show work as one block");
  button.click();
  assert.equal(toggled, 1);

  message.setExecutionMode("combined");
  assert.equal(button.getAttribute("aria-label"), "Show work by messages");
  assert.equal(button.getAttribute("aria-pressed"), "true");
});

test("switching modes reprojects existing steps and the live turn", () => {
  const view = createView();
  view.start();
  view.upsert(step("s1", { title: "Read config.yaml" }));
  view.upsert(step("m1", { kind: "message", title: "Narration", body: "Reading the config." }));
  view.upsert(step("s2", { title: "Run tests" }));

  view.setMode("combined");
  assert.equal(view.el.findAll("reasoning").length, 1);
  assert.deepEqual(stepTitles(view.el.find("reasoning")), ["Read config.yaml", "Reading the config.", "Run tests"]);
  assert.equal(view.el.findAll("msg__activityMessage").length, 0);
  assert.equal(view.el.find("reasoning").dataset.state, "running");

  view.setMode("segmented");
  assert.deepEqual(timelineKinds(view), ["execution", "message", "execution"]);
  assert.equal(view.el.findAll("reasoning").length, 2);
  assert.deepEqual(stepTitles(view.el.findAll("msg__activityExecution")[0]), ["Read config.yaml"]);
  assert.deepEqual(stepTitles(view.el.findAll("msg__activityExecution")[1]), ["Run tests"]);
  assert.equal(view.el.findAll("msg__activityMessage").length, 1);
  view.finish();
});

test("stored trace and events rebuild one chronological stream without duplicates", () => {
  const view = createView();
  const replay = [
    event("e1", { step_id: "s2", author: "coder", content: "Read the config." }),
    event("e2", { kind: "status", step_id: "s1", content: "Read config.yaml" }),
    event("e3", { kind: "status", step_id: "s3", content: "Run tests" }),
  ];
  view.apply(replay);
  view.hydrate([
    step("s1", { title: "Read config.yaml", at_ms: 0 }),
    step("s2", { kind: "message", body: "Read the config.", at_ms: 1 }),
    step("s3", { title: "Run tests", at_ms: 2 }),
  ]);

  assert.deepEqual(timelineKinds(view), ["execution", "message", "execution"]);
  assert.equal(view.el.find("msg__activityAuthor").textContent, "coder");
  const executions = view.el.findAll("msg__activityExecution");
  assert.deepEqual(stepTitles(executions[0]), ["Read config.yaml"]);
  assert.deepEqual(stepTitles(executions[1]), ["Run tests"]);
  for (const panel of view.el.findAll("reasoning")) {
    assert.equal(panel.find("reasoning__toggle").getAttribute("aria-expanded"), "false");
  }

  view.apply(replay);
  assert.equal(view.el.findAll("msg__activityMessage").length, 1);
  assert.equal(view.el.findAll("msg__activityExecution").length, 2);
  assert.equal(view.el.findAll("step").length, 2);
});

test("the latest stored status wins without changing its stream position", () => {
  const view = createView();
  const replay = [
    event("running", { kind: "status", step_id: "s1", content: "Run tests", status: "running" }),
    event("error", { kind: "status", step_id: "s1", content: "Run tests", status: "error" }),
  ];
  view.apply(replay);
  view.hydrate([]);
  assert.equal(view.el.findAll("step").length, 1);
  assert.equal(view.el.find("step").dataset.status, "error");
});

test("stored execution segments retain lazy payload loading", async () => {
  const view = createView();
  const loaded = [];
  view.hydrate([step("s1", { title: "Read app.py", lazy: true })], {
    loadStep: async (id) => {
      loaded.push(id);
      return { body: "file contents", lazy: false };
    },
  });

  const panel = view.el.find("reasoning");
  panel.find("reasoning__toggle").click();
  panel.find("step__head").click();
  await new Promise((resolve) => setImmediate(resolve));
  assert.deepEqual(loaded, ["s1"]);
});

test("what a sub-agent does silently stays out of the public stream", () => {
  assert.equal(eventFromStep(step("s1", { kind: "message", body: "I will fix it.", parent_id: "a1" })), null);
  assert.equal(eventFromStep(step("s2", { kind: "tool", title: "bash", parent_id: "a1" })), null);
  assert.equal(eventFromStep(step("s3", { kind: "reasoning", body: "hmm" })), null);
  assert.equal(eventFromStep(step("s4", { kind: "plan", title: "Plan" })).kind, "status");
  assert.equal(eventFromStep(step("s5", { kind: "error", title: "Bad tool", parent_id: "a1" })), null);
});

test("a public message is not a second row in the main execution panel", () => {
  const panel = createReasoningPanel();
  panel.upsert(step("s1", { kind: "message", body: "Let me look.", title: "Message" }));
  assert.equal(panel.isEmpty, true);
  panel.upsert(step("a1", { kind: "agent", title: "coder", status: "running", duration_ms: null }));
  panel.upsert(step("s2", { kind: "message", body: "Checking.", title: "Message", parent_id: "a1" }));
  assert.equal(panel.isEmpty, false);
});

test("a stored conversation renders its message and execution stream together", () => {
  const t = transcript();
  t.render([{
    id: "m2",
    role: "assistant",
    content: "Done.",
    timestamp: 1,
    events: [
      event("e1", { step_id: "s2", author: "coder", content: "Let me check the diff." }),
      event("e2", { kind: "status", step_id: "s3", content: "Ran the tests" }),
      event("e3", { author: "coder", content: "Done." }),
    ],
    trace: [
      step("s2", { kind: "message", body: "Let me check the diff.", at_ms: 0 }),
      step("s3", { title: "Ran the tests", at_ms: 1 }),
    ],
  }]);

  assert.match(t.lastAnswer().el.find("msg__activityText").innerHTML, /check the diff/);
  assert.deepEqual(stepTitles(t.lastAnswer().el), ["Ran the tests"]);
  assert.deepEqual(timelineKinds(t.lastAnswer().activity), ["message", "execution"]);

  assert.equal(t.adopt([{ id: "m2", role: "assistant", content: "Done.", events: [] }]), true);
  t.lastAnswer().activity.apply([event("e1", { step_id: "s2", author: "coder", content: "Let me check the diff." })]);
  assert.equal(t.lastAnswer().el.findAll("msg__activityMessage").length, 1);
  assert.equal(t.lastAnswer().el.findAll("reasoning").length, 1);
});

test("the public list keeps order and drops duplicates by step", () => {
  const list = publicCommunications([
    event("e1", { step_id: "s1", content: "first" }),
    event("e2", { kind: "status", step_id: "s2", content: "second" }),
    event("e3", { step_id: "s1", content: "first" }),
    event("e4", { kind: "report", visibility: "internal", content: "hidden" }),
  ]);
  assert.deepEqual(list.map((item) => item.content), ["first", "second"]);
});

test("a child's explicit public commentary keeps its author and is drawn once", () => {
  const view = createView();
  const live = event("child-1", {
    step_id: "s-child-1",
    author: "researcher",
    author_key: "researcher",
    parent_id: "call-1",
    turn_id: "run-1",
    content: "Checking the **router** now.",
  });
  assert.equal(view.add(live), true);
  assert.equal(view.size, 1);
  assert.equal(view.el.find("msg__activityAuthor").textContent, "researcher");
  assert.match(view.el.find("msg__activityText").innerHTML, /<strong>router<\/strong>/);
  view.apply([{ ...live }]);
  assert.equal(view.size, 1);
});

test("a child's public commentary does not also remain inside its execution report", () => {
  const commentary = event("child-1", {
    step_id: "m-child",
    parent_id: "a1",
    author: "researcher",
    content: "Checking the router.",
    at_ms: 1,
  });
  const view = createView();
  view.apply([commentary]);
  view.hydrate([
    step("a1", { kind: "agent", title: "researcher", at_ms: 0 }),
    step("m-child", { kind: "message", title: "Message", body: "Checking the router.", parent_id: "a1", at_ms: 1 }),
  ]);

  assert.equal(view.el.findAll("msg__activityMessage").length, 1);
  assert.deepEqual(stepTitles(view.el), ["researcher"]);
  assert.equal(view.el.findAll("step").length, 1);
});

test("a child's internal output, report and thinking are never public", () => {
  const view = createView();
  for (const internal of [
    { id: "r1", kind: "report", visibility: "internal", parent_id: "call-1", content: "private thinking" },
    { id: "r2", kind: "report", visibility: "internal", parent_id: "call-1", content: "sub-agent answer" },
    { id: "r3", kind: "status", visibility: "internal", parent_id: "call-1", content: "Ran a tool" },
  ]) assert.equal(view.add(event(internal.id, internal)), false);
  assert.equal(view.observeStep(step("s-nested", { kind: "message", body: "child prose", parent_id: "call-1" })), false);
  assert.equal(view.size, 0);
  assert.equal(view.isEmpty, true);
});

test("a reloaded trace of unfinished work never invents a segment time", () => {
  const work = () => [
    step("a1", { kind: "agent", title: "coder", status: "running", at_ms: 20_000, duration_ms: null }),
    step("s2", { title: "read_file", parent_id: "a1", status: "running", at_ms: 21_000, duration_ms: null }),
  ];

  const view = createView();
  view.hydrate(work(), {});
  const headline = view.el.find("reasoning__headline").textContent;
  assert.doesNotMatch(headline, /Worked for/);
  assert.match(headline, /1 step/);

  // Reading the same stored trace again (a second reload) changes nothing.
  view.hydrate(work(), {});
  assert.equal(view.el.find("reasoning__headline").textContent, headline);
});

test("a stored message shows the turn duration it recorded", () => {
  const view = createView();
  view.hydrate([step("s1", { at_ms: 0, duration_ms: 10_000 })], { durationMs: 90_000 });

  assert.equal(view.el.find("reasoning__headline").textContent, "Worked for 1m 30s");
});

test("a live message before any work leaves no empty segment behind", () => {
  const view = createView();
  view.start(80_000);
  view.upsert(step("m1", { kind: "message", body: "Stage two.", at_ms: 80_000 }));
  view.upsert(step("a1", { kind: "agent", title: "coder", status: "done", at_ms: 85_000, duration_ms: 5_000 }));

  const panels = view.el.findAll("reasoning");
  assert.equal(panels.length, 1, "the empty segment is not drawn");
  view.finish(90_000);
  // The segment began at the message (80 s) and the turn ended at 90 s.
  assert.equal(panels[0].find("reasoning__headline").textContent, "Worked for 10s");
});

test("live and reloaded history agree on a narration-first segment", () => {
  const realNow = Date.now;
  let now = 0;
  Date.now = () => now;
  try {
    const live = createView();
    live.start(0);
    now = 60_000;
    live.upsert(step("m1", { kind: "message", body: "On it.", at_ms: 60_000 }));
    live.upsert(step("a1", { kind: "agent", title: "coder", status: "done", at_ms: 60_000, duration_ms: 60_000 }));
    now = 120_000;
    live.finish(120_000);
    const liveHeadline = live.el.find("reasoning__headline").textContent;
    assert.equal(liveHeadline, "Worked for 1m");

    const stored = createView();
    stored.hydrate([
      step("m1", { kind: "message", body: "On it.", at_ms: 60_000, duration_ms: 0 }),
      step("a1", { kind: "agent", title: "coder", status: "done", at_ms: 60_000, duration_ms: 60_000 }),
    ], { durationMs: 120_000 });
    assert.equal(stored.el.find("reasoning__headline").textContent, liveHeadline);
  } finally {
    Date.now = realNow;
  }
});

test("live and reloaded history agree on every narrated segment", () => {
  const realNow = Date.now;
  let now = 0;
  Date.now = () => now;
  try {
    const live = createView();
    live.start(0);
    live.upsert(step("s1", { title: "first", at_ms: 0, duration_ms: 10_000 }));
    now = 10_000;
    live.upsert(step("m1", { kind: "message", body: "Middle.", at_ms: 10_000 }));
    now = 30_000;
    live.upsert(step("s2", { title: "second", at_ms: 30_000, duration_ms: 20_000 }));
    now = 120_000;
    live.finish(120_000);
    const liveHeadlines = live.el.findAll("reasoning__headline").map((node) => node.textContent);
    assert.deepEqual(liveHeadlines, ["Worked for 10s", "Worked for 1m 50s"]);

    const stored = createView();
    stored.hydrate([
      step("s1", { title: "first", at_ms: 0, duration_ms: 10_000 }),
      step("m1", { kind: "message", body: "Middle.", at_ms: 10_000, duration_ms: 0 }),
      step("s2", { title: "second", at_ms: 30_000, duration_ms: 20_000 }),
    ], { durationMs: 120_000 });
    const storedHeadlines = stored.el.findAll("reasoning__headline").map((node) => node.textContent);
    assert.deepEqual(storedHeadlines, liveHeadlines);
  } finally {
    Date.now = realNow;
  }
});

test("overlapping calls are timed by their segment, not by a sum", () => {
  const view = createView();
  view.hydrate([
    step("t1", { title: "first", at_ms: 0, duration_ms: 30_000 }),
    step("t2", { title: "second", at_ms: 10_000, duration_ms: 30_000 }),
    step("m1", { kind: "message", body: "Done.", at_ms: 40_000, duration_ms: 0 }),
  ], { durationMs: 40_000 });

  // Both calls ran from 0 to 40 s: a sum would claim 60 s.
  assert.equal(view.el.find("reasoning__headline").textContent, "Worked for 40s");
});

test("a step that began after the page's elapsed shows no false zero before attached", () => {
  const view = createView();
  view.start(10_000);
  view.upsert(step("a1", { kind: "agent", title: "coder", status: "running", at_ms: 40_000, duration_ms: null }));
  assert.equal(view.el.find("step__foldTime").textContent, "");

  view.setElapsed(90_000);
  assert.equal(view.el.find("step__foldTime").textContent, "50s");
  view.finish(95_000);
});

test("a legacy message without a real at_ms never zeroes the segment before it", () => {
  const view = createView();
  view.hydrate([
    step("t", { title: "read_file", at_ms: 5_000, duration_ms: 1_000 }),
    step("m", { kind: "message", body: "Done.", at_ms: 0, duration_ms: 0 }),
  ], { durationMs: null });

  // No trustworthy total and no trustworthy boundary: the time stays unknown.
  assert.equal(view.el.find("reasoning__headline").textContent, "1 step");
  assert.equal(view.el.find("reasoning__timer").textContent, "");
});

test("a stopped segment keeps the interval it ran and its failure", () => {
  const view = createView();
  view.hydrate([
    step("t", { title: "bash_tool", status: "error", tone: "error", at_ms: 0, duration_ms: 1_000 }),
    step("m", { kind: "message", body: "Stopped.", at_ms: 1_000, duration_ms: 0 }),
  ], { durationMs: 2_000 });

  assert.equal(view.el.find("reasoning__headline").textContent, "Worked for 1.0s");
  const row = view.el.find("step");
  assert.equal(row.dataset.status, "error");
  assert.match(row.find("step__foldLabel").textContent, /^Failed after 1\.0s/);
});

test("a sub-agent's public message stays in its block when child messages are kept inside, event first", () => {
  const view = createView({ childMessagesOutside: false });
  view.start();
  view.upsert(step("a1", { kind: "agent", title: "researcher", status: "running", at_ms: 0 }));
  view.upsert(step("c1", { title: "Read app.py", parent_id: "a1", at_ms: 1 }));
  // The typed event lands before its trace frame.
  view.add(event("child-1", {
    step_id: "m-child", parent_id: "a1", author: "researcher", content: "Checking the router.", at_ms: 2,
  }));
  assert.equal(view.el.findAll("msg__activityMessage").length, 0);
  assert.equal(view.size, 0);
  assert.deepEqual(stepTitles(view.el), ["researcher", "Read app.py", "Checking the router."]);

  // The real frame then patches the same row instead of adding a second one.
  view.upsert(step("m-child", {
    kind: "message", title: "Message", subtitle: "Checking the router.", body: "Checking the router.", parent_id: "a1", at_ms: 2,
  }));
  assert.equal(view.el.findAll("msg__activityMessage").length, 0);
  assert.equal(view.el.findAll("step").length, 3);
  assert.deepEqual(stepTitles(view.el), ["researcher", "Read app.py", "Message"]);
  assert.ok(view.el.findAll("step__subtitle").some((node) => node.textContent === "Checking the router."));
  assert.deepEqual(timelineKinds(view), ["execution"]);
  view.finish();
});

test("a sub-agent's public message stays in its block when child messages are kept inside, step first", () => {
  const view = createView({ childMessagesOutside: false });
  view.start();
  view.upsert(step("a1", { kind: "agent", title: "researcher", status: "running", at_ms: 0 }));
  view.upsert(step("m-child", {
    kind: "message", title: "Message", subtitle: "Checking the router.", body: "Checking the router.", parent_id: "a1", at_ms: 1,
  }));
  // The typed event for a step already drawn is not a second copy of it, and
  // the child's sentence does not close the segment the way top prose does.
  view.add(event("child-1", {
    step_id: "m-child", parent_id: "a1", author: "researcher", content: "Checking the router.", at_ms: 1,
  }));
  assert.equal(view.el.findAll("msg__activityMessage").length, 0);
  assert.equal(view.size, 0);
  assert.deepEqual(stepTitles(view.el), ["researcher", "Message"]);
  assert.ok(view.el.findAll("step__subtitle").some((node) => node.textContent === "Checking the router."));

  view.upsert(step("m-top", { kind: "message", title: "Message", body: "Main narration.", at_ms: 2 }));
  assert.equal(view.el.findAll("msg__activityMessage").length, 1, "top-level narration still draws as prose");
  assert.match(view.el.find("msg__activityText").innerHTML, /Main narration/);
  view.finish();
});

test("stored history keeps a sub-agent's public message inside its block when kept inside", () => {
  const commentary = event("child-1", {
    step_id: "m-child", parent_id: "a1", author: "researcher", content: "Checking the router.", at_ms: 2,
  });
  const view = createView({ childMessagesOutside: false });
  view.apply([commentary]);
  view.hydrate([
    step("a1", { kind: "agent", title: "researcher", at_ms: 0 }),
    step("c1", { title: "Read app.py", parent_id: "a1", at_ms: 1 }),
    step("m-child", {
      kind: "message", title: "Message", subtitle: "Checking the router.", body: "Checking the router.", parent_id: "a1", at_ms: 2,
    }),
  ]);
  assert.equal(view.el.findAll("msg__activityMessage").length, 0);
  assert.deepEqual(stepTitles(view.el), ["researcher", "Read app.py", "Message"]);
  assert.equal(view.el.findAll("step").length, 3);
  assert.deepEqual(timelineKinds(view), ["execution"]);

  // An event-only history has no trace step to draw: the event itself is the row.
  const eventOnly = createView({ childMessagesOutside: false });
  eventOnly.apply([commentary]);
  eventOnly.hydrate([]);
  assert.equal(eventOnly.el.findAll("msg__activityMessage").length, 0);
  assert.deepEqual(stepTitles(eventOnly.el), ["Checking the router."]);
  assert.equal(eventOnly.el.findAll("step").length, 1);
});

test("switching child messages outside off and on reprojects without duplicates", () => {
  const view = createView();
  assert.equal(view.childMessagesOutside, true);
  view.start();
  view.upsert(step("a1", { kind: "agent", title: "researcher", status: "running", at_ms: 0 }));
  view.upsert(step("c1", { title: "Read app.py", parent_id: "a1", at_ms: 1 }));
  view.add(event("child-1", {
    step_id: "m-child", parent_id: "a1", author: "researcher", content: "Checking the router.", at_ms: 2,
  }));
  view.upsert(step("m-child", {
    kind: "message", title: "Message", subtitle: "Checking the router.", body: "Checking the router.", parent_id: "a1", at_ms: 2,
  }));
  assert.equal(view.el.findAll("msg__activityMessage").length, 1);
  assert.equal(view.el.findAll("step").length, 2);

  view.setChildMessagesOutside(false);
  assert.equal(view.childMessagesOutside, false);
  assert.equal(view.el.findAll("msg__activityMessage").length, 0);
  assert.equal(view.el.findAll("step").length, 3);
  assert.deepEqual(stepTitles(view.el), ["researcher", "Read app.py", "Message"]);
  assert.equal(view.el.findAll("reasoning").length, 1);
  assert.equal(view.el.find("reasoning").dataset.state, "running");

  view.setChildMessagesOutside(true);
  assert.equal(view.el.findAll("msg__activityMessage").length, 1);
  assert.equal(view.el.findAll("step").length, 2);
  assert.deepEqual(stepTitles(view.el), ["researcher", "Read app.py"]);
  assert.deepEqual(timelineKinds(view), ["execution", "message"]);

  view.setChildMessagesOutside(false);
  assert.equal(view.el.findAll("msg__activityMessage").length, 0);
  assert.equal(view.el.findAll("step").length, 3);
  // Re-applying the same value is a no-op, not another rebuild.
  view.setChildMessagesOutside(false);
  assert.equal(view.el.findAll("step").length, 3);
  view.finish();
});

test("the combined mode is unchanged by the child-messages preference", () => {
  for (const outside of [true, false]) {
    const view = createView({ mode: "combined", childMessagesOutside: outside });
    view.start();
    view.upsert(step("a1", { kind: "agent", title: "researcher", status: "running", at_ms: 0 }));
    view.upsert(step("m-child", {
      kind: "message", title: "Message", body: "Checking the router.", parent_id: "a1", at_ms: 1,
    }));
    view.add(event("child-1", {
      step_id: "m-child", parent_id: "a1", author: "researcher", content: "Checking the router.", at_ms: 1,
    }));
    assert.equal(view.el.findAll("reasoning").length, 1);
    assert.equal(view.el.findAll("msg__activityMessage").length, 0);
    assert.equal(view.el.findAll("step").length, 2);
    assert.deepEqual(view.el.findAll("step__messageText").map((node) => node.textContent), ["Checking the router."]);
    view.setChildMessagesOutside(!outside);
    assert.equal(view.el.findAll("msg__activityMessage").length, 0);
    assert.equal(view.el.findAll("step").length, 2);
    assert.deepEqual(view.el.findAll("step__messageText").map((node) => node.textContent), ["Checking the router."]);
    view.finish();
  }
});

test("child-messages control lives in the assistant actions and switches every handle", () => {
  let toggled = 0;
  const message = createMessage({
    role: "assistant",
    content: "Done.",
    onChildMessagesOutsideToggle: () => { toggled += 1; },
  });
  const button = message.el.find("msgAction--childMessagesOutside");
  assert.ok(button);
  assert.equal(button.getAttribute("aria-label"), "Keep sub-agent messages in the work block");
  assert.equal(button.getAttribute("aria-pressed"), "true");
  assert.equal(message.activity.childMessagesOutside, true);
  button.click();
  assert.equal(toggled, 1);

  message.setChildMessagesOutside(false);
  assert.equal(button.getAttribute("aria-label"), "Show sub-agent messages outside the work block");
  assert.equal(button.getAttribute("aria-pressed"), "false");
  assert.equal(message.activity.childMessagesOutside, false);

  // No control without the callback, and never on a user message.
  assert.equal(createMessage({ role: "assistant", content: "x" }).el.find("msgAction--childMessagesOutside"), null);
  assert.equal(
    createMessage({ role: "user", content: "hi", onChildMessagesOutsideToggle: () => {} }).el.find("msgAction--childMessagesOutside"),
    null,
  );

  const t = createTranscript({
    container: document.createElement("div"),
    emptyState: document.createElement("div"),
    jumpButton: document.createElement("button"),
    childMessagesOutside: false,
    onChildMessagesOutsideToggle: () => { toggled += 1; },
  });
  const first = t.add({ role: "assistant", content: "Done." });
  const second = t.add({ role: "assistant", content: "Later." });
  assert.equal(first.activity.childMessagesOutside, false);
  assert.equal(first.el.find("msgAction--childMessagesOutside").getAttribute("aria-pressed"), "false");
  t.setChildMessagesOutside(true);
  for (const handle of [first, second]) {
    assert.equal(handle.activity.childMessagesOutside, true);
    assert.equal(handle.el.find("msgAction--childMessagesOutside").getAttribute("aria-pressed"), "true");
    assert.equal(handle.el.find("msgAction--childMessagesOutside").getAttribute("aria-label"), "Keep sub-agent messages in the work block");
  }
  // A message created after the switch starts from the switched preference.
  const third = t.add({ role: "assistant", content: "Newest." });
  assert.equal(third.activity.childMessagesOutside, true);
});

test("the child-messages choice is remembered in localStorage by both entry points", () => {
  for (const file of ["../apps/web_chat/js/main.js", "../apps/web_chat/js/share.js"]) {
    const source = readFileSync(new URL(file, import.meta.url), "utf8");
    assert.match(source, /grid\.chat\.child-messages-outside/, `${file} names the preference key`);
    assert.match(source, /getItem\(CHILD_MESSAGES_OUTSIDE_KEY\) !== "0"/, `${file} reads it at startup, default on`);
    assert.match(source, /setItem\(CHILD_MESSAGES_OUTSIDE_KEY, childMessagesOutside \? "1" : "0"\)/, `${file} writes it on toggle`);
    assert.match(source, /setChildMessagesOutside\(childMessagesOutside\)/, `${file} applies it to the transcript`);
  }

  const stored = new Map();
  const KEY = "grid.chat.child-messages-outside";
  globalThis.localStorage = {
    getItem: (key) => (stored.has(key) ? stored.get(key) : null),
    setItem: (key, value) => stored.set(key, String(value)),
  };
  try {
    // Wired the way main.js wires it: the button flips the preference, the
    // callback remembers it and applies it to every handle.
    let pref = globalThis.localStorage.getItem(KEY) !== "0";
    assert.equal(pref, true, "no remembered choice means outside, as before");
    const t = createTranscript({
      container: document.createElement("div"),
      emptyState: document.createElement("div"),
      jumpButton: document.createElement("button"),
      childMessagesOutside: pref,
      onChildMessagesOutsideToggle: () => {
        pref = !pref;
        globalThis.localStorage.setItem(KEY, pref ? "1" : "0");
        t.setChildMessagesOutside(pref);
      },
    });
    const handle = t.add({ role: "assistant", content: "Done." });
    handle.el.find("msgAction--childMessagesOutside").click();
    assert.equal(globalThis.localStorage.getItem(KEY), "0");
    assert.equal(handle.activity.childMessagesOutside, false);

    // A reload reads the same key back and starts from the remembered choice.
    const restored = globalThis.localStorage.getItem(KEY) !== "0";
    assert.equal(restored, false);
    const reopened = createTranscript({
      container: document.createElement("div"),
      emptyState: document.createElement("div"),
      jumpButton: document.createElement("button"),
      childMessagesOutside: restored,
      onChildMessagesOutsideToggle: () => {},
    });
    const again = reopened.add({ role: "assistant", content: "Again." });
    assert.equal(again.activity.childMessagesOutside, false);
    assert.equal(again.el.find("msgAction--childMessagesOutside").getAttribute("aria-pressed"), "false");
  } finally {
    delete globalThis.localStorage;
  }
});

test("launching and ending silent sub-agent calls never cuts the panel", () => {
  const view = createView();
  view.start();
  view.upsert(step("t0", { title: "Read config", at_ms: 0 }));
  view.upsert(step("a1", { kind: "agent", title: "first", status: "running", at_ms: 1 }));
  view.upsert(step("c1", { title: "Read a.py", parent_id: "a1", at_ms: 2 }));
  view.upsert(step("a1", { kind: "agent", title: "first", status: "done", at_ms: 1 }));
  // A second call that never speaks, and the main agent's own step after it
  // returns, all stay in the one panel: only an outside public message cuts.
  view.upsert(step("a2", { kind: "agent", title: "second", status: "running", at_ms: 3 }));
  view.upsert(step("c2", { title: "Read b.py", parent_id: "a2", at_ms: 4 }));
  view.upsert(step("a2", { kind: "agent", title: "second", status: "done", at_ms: 3 }));
  view.upsert(step("t1", { title: "Ran tests", at_ms: 5 }));
  view.finish();

  assert.deepEqual(timelineKinds(view), ["execution"]);
  const panels = view.el.findAll("reasoning");
  assert.equal(panels.length, 1);
  assert.deepEqual(stepTitles(panels[0]),
    ["Read config", "first", "Read a.py", "second", "Read b.py", "Ran tests"]);
});

test("a sub-agent's public message stands after its block, and its later work stays inside it", () => {
  const view = createView();
  view.start();
  view.upsert(step("a1", { kind: "agent", title: "researcher", status: "running", at_ms: 0 }));
  view.upsert(step("c1", { title: "Read app.py", parent_id: "a1", at_ms: 1 }));
  view.add(event("child-1", {
    step_id: "m-child", parent_id: "a1", author: "researcher", content: "Checking the router.", at_ms: 2,
  }));
  view.upsert(step("c2", { title: "Read routes.py", parent_id: "a1", at_ms: 3 }));
  view.upsert(step("a1", { kind: "agent", title: "researcher", status: "done", at_ms: 0 }));
  view.upsert(step("t1", { title: "Ran tests", at_ms: 4 }));
  // A late step of the earlier call, stamped after the sentence (at_ms 3 > 2)
  // and arriving after the main agent resumed, still belongs to its parent
  // block by ownership: it patches the researcher's panel, never the newer
  // main-agent block, and never an orphan segment of its own.
  view.upsert(step("c-late", { title: "Late grep", parent_id: "a1", at_ms: 3 }));
  view.finish();

  assert.deepEqual(timelineKinds(view), ["execution", "message", "execution"]);
  const panels = view.el.findAll("reasoning");
  assert.equal(panels.length, 2);
  assert.deepEqual(stepTitles(panels[0]), ["researcher", "Read app.py", "Read routes.py", "Late grep"]);
  assert.deepEqual(stepTitles(panels[1]), ["Ran tests"]);
  // The block's headline counts only its own top-level rows.
  assert.match(panels[0].find("reasoning__headline").textContent, /Worked for/);
  assert.doesNotMatch(panels[0].find("reasoning__headline").textContent, /2 steps/);
  assert.match(view.el.find("msg__activityText").innerHTML, /Checking the router/);
});

test("stored history cuts at the same replicas as the live stream, and silent calls stay whole", () => {
  const commentary = event("child-1", {
    step_id: "m-child", parent_id: "a1", author: "researcher", content: "Checking the router.", at_ms: 2,
  });
  const view = createView();
  view.apply([commentary]);
  view.hydrate([
    step("a1", { kind: "agent", title: "researcher", at_ms: 0 }),
    step("c1", { title: "Read app.py", parent_id: "a1", at_ms: 1 }),
    step("m-child", {
      kind: "message", title: "Message", subtitle: "Checking the router.", body: "Checking the router.", parent_id: "a1", at_ms: 2,
    }),
    step("c2", { title: "Read routes.py", parent_id: "a1", at_ms: 3 }),
    step("t1", { title: "Ran tests", at_ms: 4 }),
  ]);

  assert.deepEqual(timelineKinds(view), ["execution", "message", "execution"]);
  assert.equal(view.el.findAll("reasoning").length, 2);
  assert.equal(view.el.findAll("msg__activityMessage").length, 1);
});

test("a visible batch sibling replica separates the main agent's next steps, while siblings keep their panel", () => {
  const view = createView();
  view.start();
  view.upsert(step("b1", { kind: "agent", tool: "parallel", title: "Parallel calls", status: "running", at_ms: 0 }));
  view.upsert(step("x1", { kind: "agent", title: "one", status: "running", parent_id: "b1", at_ms: 1 }));
  view.upsert(step("x2", { kind: "agent", title: "two", status: "running", parent_id: "b1", at_ms: 2 }));
  // One sibling speaks while the other still runs: the batch block stays
  // open for both, the sentence lands after it, nothing is split apart.
  view.add(event("child-x", {
    step_id: "m-x", parent_id: "x1", author: "one", content: "First route checked.", at_ms: 3,
  }));
  view.upsert(step("cx", { title: "Read x.py", parent_id: "x1", at_ms: 4 }));
  view.upsert(step("cy", { title: "Read y.py", parent_id: "x2", at_ms: 5 }));
  view.upsert(step("b1", { kind: "agent", tool: "parallel", title: "Parallel calls", status: "done", at_ms: 0 }));
  // The main agent's next top-level step after the visible replica opens the
  // segment after the sentence - it is not drawn inside the batch panel.
  view.upsert(step("t1", { title: "Ran tests", at_ms: 6 }));
  // A late step of a batch sibling, whenever its frame arrives, belongs to
  // the batch panel through its parent chain - never to the main agent's
  // newer block. (Stored replay sorts it the same way: after the pending
  // cut at t1 the sibling step still patches its own panel.)
  view.upsert(step("cy2", { title: "Late grep y.py", parent_id: "x2", at_ms: 7 }));
  view.finish();

  assert.deepEqual(timelineKinds(view), ["execution", "message", "execution"]);
  const panels = view.el.findAll("reasoning");
  assert.equal(panels.length, 2);
  assert.deepEqual(stepTitles(panels[1]), ["Ran tests"]);
  assert.ok(stepTitles(panels[0]).includes("Read x.py"));
  assert.ok(stepTitles(panels[0]).includes("Read y.py"));
  assert.ok(stepTitles(panels[0]).includes("Late grep y.py"));
  assert.match(view.el.find("msg__activityText").innerHTML, /First route checked/);
});

test("a silent parallel batch creates no boundary at all", () => {
  const view = createView();
  view.start();
  view.upsert(step("b1", { kind: "agent", tool: "parallel", title: "Parallel calls", status: "running", at_ms: 0 }));
  view.upsert(step("x1", { kind: "agent", title: "one", status: "running", parent_id: "b1", at_ms: 1 }));
  view.upsert(step("x2", { kind: "agent", title: "two", status: "running", parent_id: "b1", at_ms: 2 }));
  view.upsert(step("cx", { title: "Read x.py", parent_id: "x1", at_ms: 3 }));
  view.upsert(step("cy", { title: "Read y.py", parent_id: "x2", at_ms: 4 }));
  view.upsert(step("b1", { kind: "agent", tool: "parallel", title: "Parallel calls", status: "done", at_ms: 0 }));
  view.upsert(step("t1", { title: "Ran tests", at_ms: 5 }));
  view.finish();

  assert.deepEqual(timelineKinds(view), ["execution"]);
  assert.equal(view.el.findAll("reasoning").length, 1);
});

test("keeping child messages inside never cuts between calls", () => {
  const view = createView({ childMessagesOutside: false });
  view.start();
  view.upsert(step("t0", { title: "Read config", at_ms: 0 }));
  view.upsert(step("a1", { kind: "agent", title: "first", status: "running", at_ms: 1 }));
  view.upsert(step("c1", { title: "Read a.py", parent_id: "a1", at_ms: 2 }));
  view.add(event("child-1", {
    step_id: "m-child", parent_id: "a1", author: "first", content: "Halfway.", at_ms: 3,
  }));
  view.upsert(step("c2", { title: "Read b.py", parent_id: "a1", at_ms: 4 }));
  view.upsert(step("a2", { kind: "agent", title: "second", status: "running", at_ms: 5 }));
  view.finish();

  assert.deepEqual(timelineKinds(view), ["execution"]);
  assert.equal(view.el.findAll("reasoning").length, 1);
  assert.equal(view.el.findAll("msg__activityMessage").length, 0);
});

test("stored history separates the main agent's steps after a visible batch replica, as live does", () => {
  const view = createView();
  view.apply([event("child-x", {
    step_id: "m-x", parent_id: "x1", author: "one", content: "First route checked.", at_ms: 3,
  })]);
  view.hydrate([
    step("b1", { kind: "agent", tool: "parallel", title: "Parallel calls", at_ms: 0 }),
    step("x1", { kind: "agent", title: "one", parent_id: "b1", at_ms: 1 }),
    step("x2", { kind: "agent", title: "two", parent_id: "b1", at_ms: 2 }),
    step("m-x", {
      kind: "message", title: "Message", subtitle: "First route checked.", body: "First route checked.", parent_id: "x1", at_ms: 3,
    }),
    step("cx", { title: "Read x.py", parent_id: "x1", at_ms: 4 }),
    step("t1", { title: "Ran tests", at_ms: 6 }),
  ]);

  assert.deepEqual(timelineKinds(view), ["execution", "message", "execution"]);
  const panels = view.el.findAll("reasoning");
  assert.equal(panels.length, 2);
  assert.deepEqual(stepTitles(panels[1]), ["Ran tests"]);
  assert.ok(stepTitles(panels[0]).includes("Read x.py"));
  assert.equal(view.el.findAll("msg__activityMessage").length, 1);
});

/** A batch/sub-agent replica as the wire carries it: step frames, then the typed event. */
const replicaFrames = (view, id, parentId, author, text, atMs) => {
  const fields = { kind: "message", title: "Message", subtitle: text, body: text, parent_id: parentId, at_ms: atMs };
  view.upsert(step(id, { ...fields, status: "running" }));
  view.upsert(step(id, { ...fields, status: "done" }));
  view.add(event(`e-${id}`, { step_id: id, parent_id: parentId, author, content: text, at_ms: atMs }));
};
const replicaStep = (id, parentId, text, atMs) => step(id, {
  kind: "message", title: "Message", subtitle: text, body: text, parent_id: parentId, at_ms: atMs,
});
const replicaEvent = (id, parentId, author, text, atMs) => event(`e-${id}`, {
  step_id: id, parent_id: parentId, author, content: text, at_ms: atMs,
});

test("a sub-agent step stamped after the main message stays in its block, live and stored alike", () => {
  const live = createView();
  live.start();
  live.upsert(step("a1", { kind: "agent", title: "Kid", status: "running", at_ms: 0 }));
  live.upsert(step("c1", { title: "read", parent_id: "a1", at_ms: 10 }));
  replicaFrames(live, "mc1", "a1", "kid", "kid-1", 20);
  live.upsert(step("c2", { title: "more", parent_id: "a1", at_ms: 30 }));
  replicaFrames(live, "mt1", null, "main", "main-1", 40);
  live.upsert(step("s2", { title: "after", at_ms: 50 }));
  live.upsert(step("c3", { title: "kid-late", parent_id: "a1", at_ms: 60 }));
  live.upsert(step("a1", { kind: "agent", title: "Kid", status: "done", at_ms: 0 }));
  live.finish();

  const stored = createView();
  stored.apply([replicaEvent("mc1", "a1", "kid", "kid-1", 20), replicaEvent("mt1", null, "main", "main-1", 40)]);
  stored.hydrate([
    step("a1", { kind: "agent", title: "Kid", at_ms: 0 }),
    step("c1", { title: "read", parent_id: "a1", at_ms: 10 }),
    replicaStep("mc1", "a1", "kid-1", 20),
    step("c2", { title: "more", parent_id: "a1", at_ms: 30 }),
    replicaStep("mt1", null, "main-1", 40),
    step("s2", { title: "after", at_ms: 50 }),
    step("c3", { title: "kid-late", parent_id: "a1", at_ms: 60 }),
  ]);

  for (const view of [live, stored]) {
    assert.deepEqual(timelineKinds(view), ["execution", "message", "message", "execution"]);
    const executions = view.el.findAll("msg__activityExecution");
    assert.deepEqual(stepTitles(executions[0]), ["Kid", "read", "more", "kid-late"]);
    assert.deepEqual(stepTitles(executions[1]), ["after"]);
  }
});

test("a genuinely early sub-agent step arriving late still patches its own panel", () => {
  const view = createView();
  view.start();
  view.upsert(step("a1", { kind: "agent", title: "Kid", status: "running", at_ms: 0 }));
  view.upsert(step("c1", { title: "read", parent_id: "a1", at_ms: 10 }));
  replicaFrames(view, "mc1", "a1", "kid", "kid-1", 20);
  view.upsert(step("c2", { title: "more", parent_id: "a1", at_ms: 30 }));
  replicaFrames(view, "mt1", null, "main", "main-1", 40);
  view.upsert(step("s2", { title: "after", at_ms: 50 }));
  // Stamped before the sentence that closed the Kid block (15 < 20): the step
  // happened before the announcement, so its row belongs in that panel.
  view.upsert(step("c0", { title: "kid-early", parent_id: "a1", at_ms: 15 }));
  view.finish();

  assert.deepEqual(timelineKinds(view), ["execution", "message", "message", "execution"]);
  const executions = view.el.findAll("msg__activityExecution");
  assert.ok(stepTitles(executions[0]).includes("kid-early"));
  assert.ok(stepTitles(executions[0]).includes("more"));
  assert.deepEqual(stepTitles(executions[1]), ["after"]);
});

test("several public replicas of a finished sub-agent precede the main agent's steps, live and stored alike", () => {
  const live = createView();
  live.start();
  live.upsert(step("a1", { kind: "agent", title: "Kid", status: "running", at_ms: 0 }));
  live.upsert(step("c1", { title: "read", parent_id: "a1", at_ms: 10 }));
  replicaFrames(live, "mc1", "a1", "kid", "kid-1", 20);
  replicaFrames(live, "mc2", "a1", "kid", "kid-2", 30);
  replicaFrames(live, "mc3", "a1", "kid", "kid-3", 40);
  live.upsert(step("a1", { kind: "agent", title: "Kid", status: "done", at_ms: 0 }));
  live.upsert(step("t1", { title: "main-1", at_ms: 50 }));
  live.finish();

  const stored = createView();
  stored.apply([
    replicaEvent("mc1", "a1", "kid", "kid-1", 20),
    replicaEvent("mc2", "a1", "kid", "kid-2", 30),
    replicaEvent("mc3", "a1", "kid", "kid-3", 40),
  ]);
  stored.hydrate([
    step("a1", { kind: "agent", title: "Kid", at_ms: 0 }),
    step("c1", { title: "read", parent_id: "a1", at_ms: 10 }),
    replicaStep("mc1", "a1", "kid-1", 20),
    replicaStep("mc2", "a1", "kid-2", 30),
    replicaStep("mc3", "a1", "kid-3", 40),
    step("t1", { title: "main-1", at_ms: 50 }),
  ]);

  for (const view of [live, stored]) {
    assert.deepEqual(timelineKinds(view), ["execution", "message", "message", "message", "execution"]);
    const executions = view.el.findAll("msg__activityExecution");
    assert.deepEqual(stepTitles(executions[0]), ["Kid", "read"]);
    assert.deepEqual(stepTitles(executions[1]), ["main-1"]);
  }
});

test("several public replicas of a finished batch executor precede the main agent's steps, live and stored alike", () => {
  const live = createView();
  live.start();
  live.upsert(step("b1", { kind: "agent", tool: "parallel", title: "Batch", status: "running", at_ms: 0 }));
  live.upsert(step("x1", { kind: "agent", title: "one", status: "running", parent_id: "b1", at_ms: 10 }));
  live.upsert(step("x2", { kind: "agent", title: "two", status: "running", parent_id: "b1", at_ms: 20 }));
  live.upsert(step("cx1", { title: "read-x", parent_id: "x1", at_ms: 30 }));
  live.upsert(step("cy1", { title: "read-y", parent_id: "x2", at_ms: 40 }));
  live.upsert(step("x1", { kind: "agent", title: "one", status: "done", parent_id: "b1", at_ms: 10 }));
  replicaFrames(live, "mc1", "x1", "one", "one-1", 50);
  replicaFrames(live, "mc2", "x1", "one", "one-2", 60);
  replicaFrames(live, "mc3", "x1", "one", "one-3", 70);
  live.upsert(step("cy2", { title: "read-y2", parent_id: "x2", at_ms: 80 }));
  live.upsert(step("x2", { kind: "agent", title: "two", status: "done", parent_id: "b1", at_ms: 20 }));
  live.upsert(step("b1", { kind: "agent", tool: "parallel", title: "Batch", status: "done", at_ms: 0 }));
  live.upsert(step("t1", { title: "main-1", at_ms: 90 }));
  live.upsert(step("t2", { title: "main-2", at_ms: 100 }));
  live.finish();

  const stored = createView();
  stored.apply([
    replicaEvent("mc1", "x1", "one", "one-1", 50),
    replicaEvent("mc2", "x1", "one", "one-2", 60),
    replicaEvent("mc3", "x1", "one", "one-3", 70),
  ]);
  stored.hydrate([
    step("b1", { kind: "agent", tool: "parallel", title: "Batch", at_ms: 0 }),
    step("x1", { kind: "agent", title: "one", parent_id: "b1", at_ms: 10 }),
    step("x2", { kind: "agent", title: "two", parent_id: "b1", at_ms: 20 }),
    step("cx1", { title: "read-x", parent_id: "x1", at_ms: 30 }),
    step("cy1", { title: "read-y", parent_id: "x2", at_ms: 40 }),
    replicaStep("mc1", "x1", "one-1", 50),
    replicaStep("mc2", "x1", "one-2", 60),
    replicaStep("mc3", "x1", "one-3", 70),
    step("cy2", { title: "read-y2", parent_id: "x2", at_ms: 80 }),
    step("t1", { title: "main-1", at_ms: 90 }),
    step("t2", { title: "main-2", at_ms: 100 }),
  ]);

  for (const view of [live, stored]) {
    assert.deepEqual(timelineKinds(view), ["execution", "message", "message", "message", "execution"]);
    const executions = view.el.findAll("msg__activityExecution");
    assert.ok(stepTitles(executions[0]).includes("read-x"));
    assert.ok(stepTitles(executions[0]).includes("read-y2"));
    assert.ok(!stepTitles(executions[0]).includes("main-1"));
    assert.deepEqual(stepTitles(executions[1]), ["main-1", "main-2"]);
  }
});

test("batch replicas whose events arrive after the main step still land before it", () => {
  const view = createView();
  view.start();
  view.upsert(step("b1", { kind: "agent", tool: "parallel", title: "Batch", status: "running", at_ms: 0 }));
  view.upsert(step("x1", { kind: "agent", title: "one", status: "running", parent_id: "b1", at_ms: 10 }));
  view.upsert(step("x2", { kind: "agent", title: "two", status: "running", parent_id: "b1", at_ms: 20 }));
  // The replica step frames arrive on time; their typed events lag behind the
  // main agent's next step (a reconnect replaying the turn log, say).
  view.upsert(replicaStep("mc1", "x1", "one-1", 30));
  view.upsert(replicaStep("mc2", "x1", "one-2", 40));
  view.upsert(step("b1", { kind: "agent", tool: "parallel", title: "Batch", status: "done", at_ms: 0 }));
  view.upsert(step("t1", { title: "main-1", at_ms: 50 }));
  view.add(replicaEvent("mc1", "x1", "one", "one-1", 30));
  view.add(replicaEvent("mc2", "x1", "one", "one-2", 40));
  view.finish();

  assert.deepEqual(timelineKinds(view), ["execution", "message", "message", "execution"]);
  const executions = view.el.findAll("msg__activityExecution");
  assert.ok(!stepTitles(executions[0]).includes("main-1"));
  assert.deepEqual(stepTitles(executions[1]), ["main-1"]);
});

test("a main status event ahead of its step frame opens the segment after batch replicas", () => {
  const live = createView();
  live.start();
  live.upsert(step("b1", { kind: "agent", tool: "parallel", title: "Batch", status: "running", at_ms: 0 }));
  live.upsert(step("x1", { kind: "agent", title: "one", status: "running", parent_id: "b1", at_ms: 10 }));
  live.upsert(step("x2", { kind: "agent", title: "two", status: "running", parent_id: "b1", at_ms: 20 }));
  replicaFrames(live, "mc1", "x1", "one", "one-1", 30);
  replicaFrames(live, "mc2", "x1", "one", "one-2", 40);
  // The event-only status reaches the page before the step frame it names.
  live.add(event("e-t1", { kind: "status", step_id: "t1", content: "main-1", at_ms: 50 }));
  live.upsert(step("t1", { title: "main-1", at_ms: 50 }));
  live.upsert(step("t2", { title: "main-2", at_ms: 60 }));
  live.finish();

  const stored = createView();
  stored.apply([
    replicaEvent("mc1", "x1", "one", "one-1", 30),
    replicaEvent("mc2", "x1", "one", "one-2", 40),
    event("e-t1", { kind: "status", step_id: "t1", content: "main-1", at_ms: 50 }),
  ]);
  stored.hydrate([
    step("b1", { kind: "agent", tool: "parallel", title: "Batch", at_ms: 0 }),
    step("x1", { kind: "agent", title: "one", parent_id: "b1", at_ms: 10 }),
    step("x2", { kind: "agent", title: "two", parent_id: "b1", at_ms: 20 }),
    replicaStep("mc1", "x1", "one-1", 30),
    replicaStep("mc2", "x1", "one-2", 40),
    step("t1", { title: "main-1", at_ms: 50 }),
    step("t2", { title: "main-2", at_ms: 60 }),
  ]);

  for (const view of [live, stored]) {
    assert.deepEqual(timelineKinds(view), ["execution", "message", "message", "execution"]);
    const executions = view.el.findAll("msg__activityExecution");
    assert.ok(!stepTitles(executions[0]).includes("main-1"));
    assert.deepEqual(stepTitles(executions[1]), ["main-1", "main-2"]);
  }
});

test("a segment counts a shared generation once, children included", () => {
  // Reasoning и два вызова одного ответа — одна генерация: segmented headline
  // не умножает её на число строк, а генерацию субагента внутри не теряет.
  const view = createView();
  view.start();
  view.upsert(step("s1", { kind: "reasoning", title: "Thinking", generation_id: "g1", usage_state: "known", tokens_in: 1200, tokens_out: 150 }));
  view.upsert(step("s2", { title: "read_file", generation_id: "g1", usage_state: "known", tokens_in: 1200, tokens_out: 150 }));
  view.upsert(step("a1", { kind: "agent", title: "coder", generation_id: "g1", usage_state: "known", tokens_in: 1200, tokens_out: 150 }));
  view.upsert(step("s3", { title: "bash_tool", parent_id: "a1", generation_id: "g2", usage_state: "known", tokens_in: 40, tokens_out: 9 }));
  view.finish(90_000);

  const timers = view.el.findAll("reasoning__timer").map((node) => node.textContent);
  assert.match(timers[0], /↑1\.2k ↓159/);
});

test("an intermediate message outside the panel carries its tokens", () => {
  const view = createView();
  view.start();
  view.upsert(step("s1", { kind: "reasoning", title: "Thinking", generation_id: "g1", usage_state: "known", tokens_in: 1200, tokens_out: 150 }));
  view.upsert(step("m1", { kind: "message", body: "Stage one is done.", generation_id: "g1", usage_state: "known", tokens_in: 1200, tokens_out: 150 }));

  const caption = view.el.find("msg__activityUsage");
  assert.equal(caption.textContent, "↑1.2k ↓150");
});

test("an outside message shows each usage state, not only numbers", () => {
  const captionFor = (fields) => {
    const view = createView();
    view.start();
    view.upsert(step("m1", { kind: "message", body: "Stage done.", ...fields }));
    return view.el.find("msg__activityUsage").textContent;
  };

  assert.equal(captionFor({ generation_id: "g1", usage_state: "known", tokens_in: 0, tokens_out: 0 }), "↑0 ↓0");
  assert.equal(captionFor({ generation_id: "g1", usage_state: "unknown", tokens_in: 0, tokens_out: 0 }), "usage unavailable");
  assert.equal(captionFor({ usage_state: "none" }), "no model call");
});

test("a late sentence of a generation goes before its first call and keeps its group", () => {
  const view = createView();
  view.start();
  view.upsert(step("s1", { title: "git commit", generation_id: "g1", at_ms: 0 }));
  view.upsert(step("s2", { title: "git worktree add", generation_id: "g2", status: "running", at_ms: 10 }));
  // Реплика g2 приходит после кадра первого вызова.
  view.upsert(step("m2", { kind: "message", body: "Коммит 2 готов. Проверяю дерево.", generation_id: "g2", at_ms: 12 }));
  // Ещё один вызов той же генерации встаёт в её группу, а не в прежнюю работу
  // и не по другую сторону реплики.
  view.upsert(step("s3", { title: "pytest", generation_id: "g2", status: "running", at_ms: 20 }));

  assert.deepEqual(timelineKinds(view), ["execution", "message", "execution"]);
  const executions = view.el.findAll("msg__activityExecution");
  assert.deepEqual(stepTitles(executions[0]), ["git commit"]);
  assert.deepEqual(stepTitles(executions[1]), ["Sequential calls", "git worktree add", "pytest"]);
  assert.match(view.el.find("msg__activityText").innerHTML, /Коммит 2 готов/);
  assert.equal(view.el.findAll("msg__activityMessage").length, 1);
  assert.equal(executions[1].find("reasoning").dataset.state, "running");
});

test("a call of the sentence's generation stays in its group even with an early stamp", () => {
  const view = createView();
  view.start();
  view.upsert(step("s1", { title: "git commit", generation_id: "g1", at_ms: 0 }));
  view.upsert(step("s2", { title: "git worktree add", generation_id: "g2", status: "running", at_ms: 10 }));
  view.upsert(step("m2", { kind: "message", body: "Коммит 2 готов.", generation_id: "g2", at_ms: 12 }));
  view.upsert(step("s3", { title: "pytest", generation_id: "g2", status: "running", at_ms: 9 }));

  assert.deepEqual(timelineKinds(view), ["execution", "message", "execution"]);
  const executions = view.el.findAll("msg__activityExecution");
  assert.deepEqual(stepTitles(executions[0]), ["git commit"]);
  assert.deepEqual(stepTitles(executions[1]).sort(), ["Sequential calls", "git worktree add", "pytest"].sort());
});

test("stored history puts a late-generation sentence before its first call", () => {
  const view = createView();
  const replay = [
    event("e1", { step_id: "m2", content: "Коммит 2 готов." }),
  ];
  view.apply(replay);
  view.hydrate([
    step("s1", { title: "git commit", generation_id: "g1", at_ms: 0 }),
    step("s2", { title: "git worktree add", generation_id: "g2", at_ms: 10 }),
    step("m2", { kind: "message", body: "Коммит 2 готов.", generation_id: "g2", at_ms: 12 }),
    step("s3", { title: "pytest", generation_id: "g2", at_ms: 20 }),
  ]);

  assert.deepEqual(timelineKinds(view), ["execution", "message", "execution"]);
  const executions = view.el.findAll("msg__activityExecution");
  assert.deepEqual(stepTitles(executions[0]), ["git commit"]);
  assert.deepEqual(stepTitles(executions[1]), ["Sequential calls", "git worktree add", "pytest"]);
  assert.equal(view.el.findAll("msg__activityMessage").length, 1);
  assert.equal(view.el.findAll("step").length, 4);
});

test("switching modes keeps the late sentence before the generation's first call", () => {
  const view = createView({ mode: "combined" });
  view.start();
  view.upsert(step("s1", { title: "git commit", generation_id: "g1", at_ms: 0 }));
  view.upsert(step("s2", { title: "git worktree add", generation_id: "g2", status: "running", at_ms: 10 }));
  view.upsert(step("m2", { kind: "message", body: "Коммит 2 готов.", generation_id: "g2", at_ms: 12 }));
  view.upsert(step("s3", { title: "pytest", generation_id: "g2", status: "running", at_ms: 20 }));

  view.setMode("segmented");
  assert.deepEqual(timelineKinds(view), ["execution", "message", "execution"]);
  const executions = view.el.findAll("msg__activityExecution");
  assert.deepEqual(stepTitles(executions[0]), ["git commit"]);
  assert.deepEqual(stepTitles(executions[1]), ["Sequential calls", "git worktree add", "pytest"]);
  assert.equal(view.el.findAll("msg__activityMessage").length, 1);

  view.setMode("combined");
  assert.equal(view.el.findAll("reasoning").length, 1);
  view.setMode("segmented");
  assert.deepEqual(timelineKinds(view), ["execution", "message", "execution"]);
  assert.equal(view.el.findAll("step").length, 4);
});

test("a typed sentence event takes its generation placement from its step frame", () => {
  const view = createView();
  view.start();
  view.upsert(step("s1", { title: "git commit", generation_id: "g1", at_ms: 0 }));
  view.upsert(step("s2", { title: "git worktree add", generation_id: "g2", status: "running", at_ms: 10 }));
  view.add(event("e2", { step_id: "m2", content: "Коммит 2 готов.", at_ms: 12 }));
  view.upsert(step("m2", { kind: "message", body: "Коммит 2 готов.", generation_id: "g2", at_ms: 12 }));
  view.upsert(step("s3", { title: "pytest", generation_id: "g2", status: "running", at_ms: 20 }));

  assert.deepEqual(timelineKinds(view), ["execution", "message", "execution"]);
  const executions = view.el.findAll("msg__activityExecution");
  assert.deepEqual(stepTitles(executions[0]), ["git commit"]);
  assert.deepEqual(stepTitles(executions[1]), ["Sequential calls", "git worktree add", "pytest"]);
  assert.equal(view.el.findAll("msg__activityMessage").length, 1);
});

test("a late sentence of an older generation splits only its own segment", () => {
  const view = createView();
  view.start();
  view.upsert(step("s1", { title: "git add", generation_id: "g1", at_ms: 0 }));
  view.upsert(step("m2", { kind: "message", body: "Commit 2 ready.", generation_id: "g2", at_ms: 10 }));
  view.upsert(step("s2", { title: "git worktree add", generation_id: "g2", status: "running", at_ms: 12 }));
  view.upsert(step("s3", { title: "pytest", generation_id: "g2", status: "running", at_ms: 14 }));
  // Вводная реплика g1 приходит, когда g2 уже работает: она не закрывает живую группу.
  view.upsert(step("m1", { kind: "message", body: "Commit 1 ready.", generation_id: "g1", at_ms: 20 }));

  assert.deepEqual(timelineKinds(view), ["message", "execution", "message", "execution"]);
  const executions = view.el.findAll("msg__activityExecution");
  assert.deepEqual(stepTitles(executions[0]), ["git add"]);
  assert.deepEqual(stepTitles(executions[1]), ["Sequential calls", "git worktree add", "pytest"]);
  const texts = view.el.findAll("msg__activityText").map((node) => node.innerHTML);
  assert.match(texts[0], /Commit 1 ready/);
  assert.match(texts[1], /Commit 2 ready/);
  const panels = view.el.findAll("reasoning");
  assert.equal(panels[1].dataset.state, "running");
});

test("a late sentence moves a nested block whole and leaves prior work before it", () => {
  const view = createView();
  view.start();
  view.upsert(step("s1", { title: "previous", generation_id: "g0", at_ms: 0 }));
  view.upsert(step("a1", { kind: "agent", title: "coder", generation_id: "g1", status: "running", at_ms: 10 }));
  view.upsert(step("c1", { title: "read", parent_id: "a1", generation_id: "g2", at_ms: 4 }));
  view.upsert(step("m1", { kind: "message", body: "Starting the coder.", generation_id: "g1", at_ms: 12 }));

  assert.deepEqual(timelineKinds(view), ["execution", "message", "execution"]);
  const executions = view.el.findAll("msg__activityExecution");
  assert.deepEqual(stepTitles(executions[0]), ["previous"]);
  assert.deepEqual(stepTitles(executions[1]), ["coder", "read"]);
});
