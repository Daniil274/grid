import { test } from "node:test";
import assert from "node:assert/strict";

import { installFakeDom } from "./fake_dom.mjs";
import { createReasoningPanel } from "../apps/web_chat/js/ui/reasoning.js";
import { ICONS } from "../apps/web_chat/js/ui/icons.js";

installFakeDom();

let clock = 0;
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

const rows = (list) => list.childrenWith("step");
const titles = (list) => rows(list).map((row) => row.find("step__title").textContent);
const topList = (panel) => panel.el.find("reasoning__steps");
const agentList = (row) => row.find("agent__steps");

test("a sub-agent's steps nest in its block, not in the caller's timeline", () => {
  const panel = createReasoningPanel();
  panel.hydrate([
    step("s1", { kind: "reasoning", title: "Thinking", body: "plan" }),
    step("s2", { kind: "agent", title: "coder", body: "All tests pass.", generation_id: "g1" }),
    step("s3", { title: "bash_tool", parent_id: "s2", generation_id: "g2" }),
    step("s4", { title: "read_file", parent_id: "s2", generation_id: "g2" }),
    step("s5", { title: "git.diff", generation_id: "g1" }),
  ], { durationMs: 5_000 });

  const top = topList(panel);
  // Two calls the agent made one after the other are one line to read.
  assert.deepEqual(titles(top), ["Thinking", "Sequential calls"]);
  const run = rows(top)[1];
  assert.equal(run.dataset.kind, "agent");
  assert.deepEqual(titles(agentList(run)), ["coder", "git.diff"]);
  const block = rows(agentList(run))[0];
  // The sub-agent's own calls nest in its block, not beside it.
  assert.deepEqual(titles(agentList(rows(agentList(block))[0])), ["bash_tool", "read_file"]);
  // The run says what it holds, and the headline counts it as one step.
  assert.match(run.find("step__subtitle").textContent, /2 calls: coder, git.diff/);
  assert.match(panel.el.find("reasoning__timer").textContent, /2 steps/);
});

test("the block ends with the sub-agent's report", () => {
  const panel = createReasoningPanel();
  panel.hydrate([step("s1", { kind: "agent", title: "coder", detail: "fix it", body: "Fixed." })]);
  panel.el.find("step__head").click();

  const labels = panel.el.findAll("payload__label").map((label) => label.textContent);
  assert.deepEqual(labels, ["Task", "Report"]);
});

test("the task reads as the words the sub-agent was given", () => {
  const panel = createReasoningPanel();
  panel.hydrate([step("s1", { kind: "agent", title: "coder", detail: '{\n  "input": "Fix **the** test"\n}' })]);
  panel.el.find("step__head").click();

  assert.match(panel.el.find("payload__body--prose").innerHTML, /Fix <strong>the<\/strong> test/);
});

test("a call turns into an agent block in place once its sub-agent starts", () => {
  const panel = createReasoningPanel();
  panel.upsert(step("s1", { title: "first", generation_id: "g1" }));
  panel.upsert(step("s2", { title: "Agent", status: "running", duration_ms: null, generation_id: "g1" }));
  panel.upsert(step("s3", { title: "last" }));
  panel.upsert(step("s2", { kind: "agent", title: "coder", status: "running", duration_ms: null, generation_id: "g1" }));
  panel.upsert(step("s4", { title: "bash_tool", parent_id: "s2", status: "running", duration_ms: null }));

  const top = topList(panel);
  // "last" без генерации не входит в блок, но и не рвёт вызовы одной генерации:
  // first и работающий coder — один Sequential calls, пока он не завершён.
  assert.deepEqual(titles(top), ["last", "Sequential calls"]);
  const run = rows(top)[1];
  assert.deepEqual(titles(agentList(run)), ["first", "coder"]);
  assert.deepEqual(titles(agentList(rows(agentList(run))[1])), ["bash_tool"]);
});

test("a running sub-agent's block stays out of the way until the reader opens it", () => {
  const panel = createReasoningPanel();
  panel.start();
  panel.upsert(step("s1", { kind: "agent", title: "coder", status: "running", duration_ms: null }));
  panel.upsert(step("s2", { title: "bash_tool", parent_id: "s1", status: "running", duration_ms: null }));

  const block = rows(topList(panel))[0];
  assert.ok(!block.classList.contains("is-open"), "a working sub-agent does not push its block open");
  assert.equal(block.find("step__subtitle").textContent, "bash_tool");
  assert.equal(panel.el.find("reasoning__headline").textContent, "coder › bash_tool");

  // The reader can still open it by hand, and it stays open across updates.
  block.find("step__head").click();
  assert.ok(block.classList.contains("is-open"));
  panel.upsert(step("s1", { kind: "agent", title: "coder", body: "done" }));
  assert.ok(block.classList.contains("is-open"));
  panel.finish(10);
});

test("the reader's opened sub-agent block stays open when the turn ends", () => {
  const panel = createReasoningPanel();
  panel.start();
  panel.upsert(step("s1", { kind: "agent", title: "coder", status: "running", duration_ms: null }));
  const block = rows(topList(panel))[0];
  block.find("step__head").click(); // the reader opens it
  block.find("step__head").click(); // and closes it again
  block.find("step__head").click(); // and opens it once more
  panel.upsert(step("s1", { kind: "agent", title: "coder" }));
  panel.finish(10);

  assert.ok(block.classList.contains("is-open"), "the reader's last choice stands");
});

test("a parallel batch opens while its calls run and folds away once done", () => {
  const panel = createReasoningPanel();
  panel.start();
  panel.upsert(step("p1", { kind: "agent", title: "Parallel calls", tool: "parallel", status: "running", duration_ms: null }));
  panel.upsert(step("p2", { title: "read_file", parent_id: "p1", status: "running", duration_ms: null }));
  panel.upsert(step("p3", { kind: "agent", title: "Agent", parent_id: "p1", status: "running", duration_ms: null }));
  panel.upsert(step("p4", { title: "bash_tool", parent_id: "p3", status: "running", duration_ms: null }));

  const batch = rows(topList(panel))[0];
  assert.ok(batch.classList.contains("is-open"), "a running batch opens to show its calls");
  assert.deepEqual(titles(agentList(batch)), ["read_file", "Agent"]);
  // A sub-agent nested in the batch does not push its own block open.
  assert.ok(!rows(agentList(batch))[1].classList.contains("is-open"));

  panel.upsert(step("p1", { kind: "agent", title: "Parallel calls", tool: "parallel", body: '{"results": []}' }));
  assert.ok(!batch.classList.contains("is-open"), "a finished batch folds away");
  panel.finish(10);
});

test("a parallel batch shows its calls, not the JSON task and report", () => {
  const panel = createReasoningPanel();
  panel.hydrate([
    step("p1", {
      kind: "agent", title: "Parallel calls", tool: "parallel", subtitle: "2 calls: read_file ×2",
      detail: '{"calls": [{"tool": "read_file"}, {"tool": "read_file"}]}',
      body: '{"results": [{"output": "text"}], "wall_seconds": 1.0}',
    }),
    step("p2", { title: "read_file", parent_id: "p1" }),
    step("p3", { title: "read_file", parent_id: "p1" }),
  ]);
  const batch = rows(topList(panel))[0];
  assert.ok(!batch.classList.contains("is-open"), "a stored batch renders collapsed");
  batch.find("step__head").click();

  assert.deepEqual(titles(agentList(batch)), ["read_file", "read_file"]);
  assert.deepEqual(panel.el.findAll("payload__label").map((label) => label.textContent), [], "no Task or Report payloads");
  assert.match(batch.find("step__subtitle").textContent, /2 calls: read_file ×2/);
  assert.ok(!batch.find("step__subtitle").textContent.includes('{"calls"'));
});

test("a failed parallel batch shows its error, still without the JSON task and report", () => {
  const panel = createReasoningPanel();
  panel.start();
  panel.upsert(step("p1", { kind: "agent", title: "Parallel calls", tool: "parallel", status: "running", duration_ms: null }));
  panel.upsert(step("p2", { title: "read_file", parent_id: "p1", status: "running", duration_ms: null }));
  panel.upsert(step("p1", {
    kind: "agent", title: "Parallel calls", tool: "parallel", status: "error", tone: "error",
    subtitle: "2 calls: read_file ×2", detail: '{"calls": [{"tool": "read_file"}, {"tool": "read_file"}]}',
    body: "ValueError: Calls 0 and 1 both write 'notes.md': run them in sequence.",
  }));
  panel.finish(10);

  const batch = rows(topList(panel))[0];
  // What broke is readable even before the batch is opened.
  assert.match(batch.find("step__subtitle").textContent, /ValueError: Calls 0 and 1 both write 'notes\.md'/);
  batch.find("step__head").click();
  assert.deepEqual(
    panel.el.findAll("payload__label").map((label) => label.textContent),
    ["Error"],
    "the batch's error shows; its task and report do not",
  );
  assert.match(batch.find("payload__body").textContent, /run them in sequence/);
  assert.ok(!batch.textContent.includes('{"calls"'), "the batch's JSON envelope never shows");
});

test("a tool row nested in a running batch never opens on its own", () => {
  const panel = createReasoningPanel();
  panel.start();
  panel.upsert(step("p1", { kind: "agent", title: "Parallel calls", tool: "parallel", status: "running", duration_ms: null }));
  panel.upsert(step("p2", { title: "read_file", parent_id: "p1", status: "running", duration_ms: null }));
  panel.upsert(step("p2", { title: "read_file", parent_id: "p1", detail: '{"path": "notes.md"}', body: "content" }));

  const batch = rows(topList(panel))[0];
  const inner = rows(agentList(batch))[0];
  assert.ok(batch.classList.contains("is-open"), "the batch itself opens while it runs");
  assert.ok(!inner.classList.contains("is-open"), "a tool row inside the batch stays closed");
  inner.find("step__head").click(); // the reader can still open it by hand
  assert.ok(inner.classList.contains("is-open"), "manual opening works");
  panel.finish(10);
});

test("thinking streams into a step inside a block", () => {
  const panel = createReasoningPanel();
  panel.upsert(step("s1", { kind: "agent", title: "coder", status: "running", duration_ms: null }));
  panel.upsert(step("s2", { kind: "reasoning", title: "Thinking", parent_id: "s1", status: "running", duration_ms: null }));
  panel.appendReasoning("s2", "checking ");
  panel.appendReasoning("s2", "the tests");

  assert.equal(panel.el.find("step__prose").textContent, "checking the tests");
});

test("a retracted step inside a block is removed from that block", () => {
  const panel = createReasoningPanel();
  panel.upsert(step("s1", { kind: "agent", title: "coder", status: "running", duration_ms: null }));
  panel.upsert(step("s2", { kind: "reasoning", title: "Thinking", parent_id: "s1", status: "running", duration_ms: null }));
  panel.remove("s2");

  assert.deepEqual(titles(agentList(rows(topList(panel))[0])), []);
  assert.equal(panel.isEmpty, false);
});

test("legacy traces with no generation id keep every call on its own row", () => {
  const panel = createReasoningPanel();
  const legacy = [step("s1", { title: "Agent" }), step("s2", { title: "general-purpose › bash_tool" })];
  for (const entry of legacy) delete entry.parent_id;
  panel.hydrate(legacy);

  const top = topList(panel);
  // Without a reliable generation boundary next to each other in time says
  // nothing about one model response: the calls stay rows, not one run.
  assert.deepEqual(titles(top), ["Agent", "general-purpose › bash_tool"]);
});

test("a step shows the tokens its own model responses spent", () => {
  const panel = createReasoningPanel();
  panel.hydrate([
    step("s1", { kind: "reasoning", title: "Thinking", tokens_in: 1200, tokens_out: 300 }),
    step("s2", { title: "read_file", tokens_in: 100, tokens_out: 0 }),
  ]);

  const [thinking, read] = rows(topList(panel));
  assert.equal(thinking.find("step__usage").textContent, "↑1.2k ↓300");
  // An output-only step hides the arrow it has nothing for.
  assert.equal(read.find("step__usage").textContent, "↑100");
});

test("a step that reported no tokens shows its usage state", () => {
  // Пустая строка не различала none/unknown/known-zero; теперь состояние видно:
  // шаг без генерации и без показаний — вызова модели за ним не было.
  const panel = createReasoningPanel();
  panel.hydrate([step("s1", { title: "read_file" })]);

  assert.equal(rows(topList(panel))[0].find("step__usage").textContent, "no model call");
});

test("the headline totals the tokens the turn spent", () => {
  const panel = createReasoningPanel();
  panel.hydrate([
    step("s1", { kind: "reasoning", title: "Thinking", tokens_in: 1000, tokens_out: 200 }),
    step("s2", { kind: "message", title: "Answer", tokens_in: 500, tokens_out: 100 }),
  ]);

  assert.match(panel.el.find("reasoning__timer").textContent, /↑1\.5k ↓300/);
});

test("the server's own turn total is used when the steps didn't report one", () => {
  const panel = createReasoningPanel();
  panel.upsert(step("s1", { kind: "reasoning", title: "Thinking", status: "running", duration_ms: null }));
  panel.finish(900, true, { tokensIn: 4200, tokensOut: 800 });

  assert.match(panel.el.find("reasoning__timer").textContent, /↑4\.2k ↓800/);
});

test("a closed step builds its thinking and payloads only when opened", () => {
  const panel = createReasoningPanel();
  panel.hydrate([
    step("s1", { kind: "reasoning", title: "Thinking", body: "**long** plan" }),
    step("s2", { title: "read_file", detail: '{"path": "a.md"}', body: "file text" }),
  ]);
  const [thinking, call] = rows(topList(panel));
  // Stored chats keep hundreds of these closed: nothing heavy is rendered yet.
  assert.equal(thinking.find("step__prose").innerHTML, "");
  assert.equal(panel.el.findAll("payload__label").length, 0);
  assert.ok(call.classList.contains("has-detail"));

  thinking.find("step__head").click();
  call.find("step__head").click();
  assert.match(thinking.find("step__prose").innerHTML, /<strong>long<\/strong> plan/);
  assert.deepEqual(panel.el.findAll("payload__label").map((label) => label.textContent), ["Input", "Result"]);
});

test("typed tool payloads render JSON safely and preserve empty typed results", () => {
  const panel = createReasoningPanel();
  panel.hydrate([step("s1", {
    input_payload: { version: 1, parts: [{ kind: "json", data: { ok: true, n: 0 } }], raw_text: '{"ok":true,"n":0}' },
    result_payload: { version: 1, parts: [], raw_text: "" },
  })]);
  const row = rows(topList(panel))[0];
  row.find("step__head").click();
  assert.deepEqual(panel.el.findAll("payload__label").map((label) => label.textContent), ["Input", "Result"]);
  assert.match(row.find("payload__typed").textContent, /"ok": true/);
  assert.equal(row.find("payload__typed").innerHTML.includes("<script>"), false);
});

test("typed markdown is rendered through the markdown renderer and truncation is visible", () => {
  const panel = createReasoningPanel();
  panel.hydrate([step("s1", { result_payload: { version: 1, parts: [{ kind: "markdown", data: "**safe** <script>bad</script>" }], raw_text: "raw", truncated: true, original_size: 40000 } })]);
  const row = rows(topList(panel))[0];
  row.find("step__head").click();
  assert.match(row.find("payload__body--prose").innerHTML, /<strong>safe<\/strong>/);
  assert.equal(row.find("payload__notice").textContent, "Truncated · original 40000 bytes");
});

test("a call held for the user offers Allow and Decline until the answer lands", () => {
  const answers = [];
  document.dispatchEvent = (event) => answers.push(event.detail);
  const panel = createReasoningPanel();
  const held = { decision: "review", label: "Waiting for you", title: "file_write · secret: .env", approval_id: "a1", approvals: "user" };
  panel.upsert(step("s1", { title: "file_write", status: "running", duration_ms: null, policy: held }));

  const approval = topList(panel).find("step__approval");
  assert.equal(approval.hidden, false);
  const buttons = approval.querySelectorAll("button");
  assert.deepEqual(buttons.map((button) => button.textContent), ["Allow", "Allow for this turn", "Decline"]);
  buttons[1].click();
  assert.deepEqual(answers, [{ approvalId: "a1", approve: true, remember: true }]);
  assert.ok(buttons.every((button) => button.disabled));

  // The server's next event for the call replaces the badge: the buttons go.
  panel.upsert(step("s1", { title: "file_write", policy: { decision: "allow", label: "Allowed by you", title: "" } }));
  assert.equal(approval.hidden, true);
  assert.equal(approval.querySelectorAll("button").length, 0);
});

test("a call held for the operator shows no buttons to the user", () => {
  const panel = createReasoningPanel();
  const held = { decision: "review", label: "Waiting for the operator", title: "", approval_id: "a2", approvals: "operator" };
  panel.upsert(step("s1", { title: "deploy", status: "running", duration_ms: null, policy: held }));
  const approval = topList(panel).find("step__approval");
  assert.equal(approval.hidden, false);
  assert.equal(approval.querySelectorAll("button").length, 0);
});

const planStep = (tasks, done) => step("p1", {
  kind: "plan",
  title: `Plan · ${done}/${tasks.length} done`,
  plan: {
    tasks,
    total: tasks.length,
    counts: tasks.reduce((counts, task) => ({ ...counts, [task.state]: (counts[task.state] ?? 0) + 1 }), {}),
  },
});

test("the plan shows as its own card, kept up to date, outside the timeline", () => {
  const panel = createReasoningPanel();
  panel.upsert(step("s1", { title: "beads_plan" }));
  panel.upsert(planStep([
    { id: "p-1", title: "Research", state: "ready", waits_for: [] },
    { id: "p-2", title: "Compare", state: "waiting", waits_for: ["research"] },
  ], 0));
  panel.upsert(planStep([
    { id: "p-1", title: "Research", state: "closed", waits_for: [] },
    { id: "p-2", title: "Compare", state: "in_progress", waits_for: [] },
  ], 1));

  assert.deepEqual(titles(topList(panel)), ["beads_plan"]);
  const card = panel.planEl;
  assert.equal(card.hidden, false);
  assert.equal(card.find("planCard__heading").textContent, "Plan · 1/2 done");
  assert.equal(card.find("planCard__summary").textContent, "1 in progress");
  const tasks = card.findAll("planCard__task");
  assert.deepEqual(tasks.map((task) => task.dataset.state), ["closed", "in_progress"]);
});

test("a stored plan is restored from the trace with the rest of the turn", () => {
  const panel = createReasoningPanel();
  panel.hydrate([
    step("s1", { title: "beads_plan" }),
    planStep([{ id: "p-1", title: "Research", state: "waiting", waits_for: ["setup"] }], 0),
  ]);
  assert.deepEqual(titles(topList(panel)), ["beads_plan"]);
  assert.match(panel.planEl.find("planCard__meta").textContent, /waits for setup/);
});

test("a lazy step fetches its payloads the first time it is opened", async () => {
  const panel = createReasoningPanel();
  const asked = [];
  const loadStep = async (id) => {
    asked.push(id);
    return step(id, { title: "read_file", detail: '{"path": "a.md"}', body: "file text" });
  };
  panel.hydrate([step("s1", { title: "read_file", detail: "", body: "", lazy: true })], { loadStep });
  const [call] = rows(topList(panel));
  assert.ok(call.classList.contains("has-detail"));
  assert.deepEqual(asked, []); // nothing fetched while the step is closed

  call.find("step__head").click();
  await new Promise((resolve) => setImmediate(resolve));
  assert.deepEqual(asked, ["s1"]);
  assert.deepEqual(panel.el.findAll("payload__label").map((label) => label.textContent), ["Input", "Result"]);

  call.find("step__head").click();
  call.find("step__head").click();
  assert.deepEqual(asked, ["s1"]); // fetched once
});

test("a stored answer's plan starts folded, and a saved plan never doubles it", () => {
  const panel = createReasoningPanel();
  const task = (id, turn) => ({ id, key: "", title: id, state: "ready", depends_on: [], turn });
  panel.hydrate([{ id: "p", kind: "plan", plan: { tasks: [task("a", true), task("b", false)], total: 2 } }]);
  assert.equal(panel.hasPlan, true);
  assert.ok(panel.planEl.classList.contains("is-collapsed"));

  panel.setPlanCollapsed(false);
  assert.equal(panel.planEl.classList.contains("is-collapsed"), false);
  // The answer's own plan step stays: the saved plan is not drawn over it.
  panel.applyStoredPlan({ tasks: [task("z", false)], total: 1 });
  assert.equal(panel.planEl.findAll("planCard__task").length, 1);
  assert.equal(panel.planEl.find("planCard__title").textContent, "a");
});

test("an answer without a plan step shows the saved plan open, as the whole plan", () => {
  const panel = createReasoningPanel();
  panel.hydrate([]);
  panel.applyStoredPlan({ tasks: [{ id: "a", title: "a", state: "ready", turn: true }, { id: "b", title: "b", state: "ready" }], total: 2 });
  assert.equal(panel.planEl.classList.contains("is-collapsed"), false);
  assert.equal(panel.planEl.findAll("planCard__task").length, 2);
});

test("a tracker id in a step's refs deep-links into the tracker", () => {
  const panel = createReasoningPanel();
  panel.hydrate([
    step("s1", {
      title: "beads_show",
      refs: [
        { kind: "task", label: "workspace-xiy", detail: "workspace-xiy" },
        { kind: "file", label: "a.py", detail: "/x/a.py" },
      ],
    }),
  ]);

  const chips = topList(panel).findAll("refChip");
  assert.equal(chips[0].getAttribute("href"), "/tasks?task=workspace-xiy");
  assert.match(chips[0].getAttribute("title"), /Open workspace-xiy in the tracker/);
  // A file ref is not a link: only a url or a tracker id carries an href.
  assert.equal(chips[1].tagName, "SPAN");
  assert.equal(chips[1].getAttribute("href"), null);
});

test("a closed block draws a mark per step and flags a failure inside", () => {
  const panel = createReasoningPanel();
  panel.hydrate([
    step("a", { kind: "agent", title: "coder" }),
    step("b", { title: "read_file", tool: "read_file", parent_id: "a", generation_id: "g1" }),
    step("c", { title: "bash_tool", status: "error", tone: "error", parent_id: "a", generation_id: "g1" }),
  ]);
  const block = rows(topList(panel))[0];
  // The two calls are one line inside the block, so the block wears one mark;
  // the run it holds wears a mark per call, and the failure is still flagged.
  assert.equal(block.find("step__strip").findAll("step__mark").length, 1);
  const run = rows(agentList(block))[0];
  const marks = run.find("step__strip").findAll("step__mark");
  assert.equal(marks.length, 2);
  assert.equal(marks[0].dataset.family, "read");
  assert.equal(marks[1].dataset.status, "error");
  const flag = block.find("step__flag");
  assert.equal(flag.hidden, false);
  assert.equal(flag.dataset.kind, "error");
});

test("a failure deep inside surfaces on every closed block above it", () => {
  const panel = createReasoningPanel();
  panel.hydrate([
    step("a", { kind: "agent", title: "outer" }),
    step("b", { kind: "agent", title: "inner", parent_id: "a" }),
    step("c", { title: "bash_tool", status: "error", tone: "error", parent_id: "b" }),
  ]);
  const outer = rows(topList(panel))[0];
  assert.equal(outer.find("step__flag").hidden, false);
  assert.equal(outer.find("step__strip").findAll("step__mark").length, 1);
});

test("a long block folds its marks into a capped strip", () => {
  const panel = createReasoningPanel();
  const kids = Array.from({ length: 60 }, (_, i) => step(`k${i}`, { parent_id: "a" }));
  panel.hydrate([step("a", { kind: "agent", title: "coder" }), ...kids]);
  const count = rows(topList(panel))[0].findAll("step__mark").length;
  assert.ok(count <= 24 && count > 1, `${count} marks`);
});

test("a call held inside a closed block opens the blocks above it", () => {
  const panel = createReasoningPanel();
  panel.upsert(step("a", { kind: "agent", title: "outer", status: "running", duration_ms: null }));
  panel.upsert(step("b", { kind: "agent", title: "inner", parent_id: "a", status: "running", duration_ms: null }));
  const held = { decision: "review", label: "Waiting for you", title: "file_write", approval_id: "a1", approvals: "user" };
  panel.upsert(step("c", { title: "file_write", parent_id: "b", status: "running", duration_ms: null, policy: held }));
  const outer = rows(topList(panel))[0];
  assert.ok(outer.classList.contains("is-open"));
  assert.ok(rows(agentList(outer))[0].classList.contains("is-open"));
  assert.equal(outer.find("step__flag").dataset.kind, "approval");
  // Once the call is answered the flag goes.
  panel.upsert(step("c", { title: "file_write", parent_id: "b", policy: { decision: "allow", label: "Allowed" } }));
  assert.equal(outer.find("step__flag").hidden, true);
});

test("an open block starts with a fold row that says what it did and folds it", () => {
  const panel = createReasoningPanel();
  panel.hydrate([
    step("a", { kind: "agent", title: "coder", duration_ms: 4200 }),
    step("b", { title: "read_file", parent_id: "a", generation_id: "g1" }),
    step("c", { title: "bash_tool", parent_id: "a", generation_id: "g1" }),
  ]);
  const block = rows(topList(panel))[0];
  block.find("step__head").click();
  assert.ok(block.classList.contains("is-open"));
  const fold = block.find("step__fold");
  assert.match(fold.find("step__foldLabel").textContent, /Worked for .*1 step/);
  fold.click();
  assert.ok(!block.classList.contains("is-open"));
  assert.equal(block.find("step__head").getAttribute("aria-expanded"), "false");
});

test("folding from the row is the reader's choice: the block stays folded when the turn ends", () => {
  const panel = createReasoningPanel();
  panel.upsert(step("a", { kind: "agent", title: "Parallel calls", tool: "parallel", status: "running", duration_ms: null }));
  const block = rows(topList(panel))[0];
  assert.ok(block.classList.contains("is-open"));
  block.find("step__fold").click();
  panel.upsert(step("a", { kind: "agent", title: "Parallel calls", tool: "parallel", body: "{}" }));
  assert.ok(!block.classList.contains("is-open"));
});

test("a failed block's fold row says it failed", () => {
  const panel = createReasoningPanel();
  panel.hydrate([step("a", { kind: "agent", title: "coder", status: "error", tone: "error", duration_ms: 900 })]);
  const label = rows(topList(panel))[0].find("step__foldLabel").textContent;
  assert.match(label, /^Failed after /);
});

test("an open tool row starts with a fold row that says how it ended and folds it", () => {
  const panel = createReasoningPanel();
  panel.hydrate([step("t", { title: "read_file", tool: "read_file", detail: "a.py", body: "text", duration_ms: 1500 })]);
  const row = rows(topList(panel))[0];
  row.find("step__head").click();
  assert.ok(row.classList.contains("is-open"));
  const fold = row.find("step__fold");
  assert.match(fold.find("step__foldLabel").textContent, /^Done in /);
  fold.click();
  assert.ok(!row.classList.contains("is-open"));
  assert.equal(row.find("step__head").getAttribute("aria-expanded"), "false");
});

test("a failed tool row's fold row says it failed; thinking has none", () => {
  const panel = createReasoningPanel();
  panel.hydrate([
    step("t", { title: "bash_tool", status: "error", tone: "error", body: "boom", duration_ms: 20 }),
    step("r", { kind: "reasoning", title: "Thinking", body: "plan" }),
  ]);
  const list = topList(panel);
  const byTitle = (title) => rows(list).find((row) => row.find("step__title").textContent === title);
  assert.match(byTitle("bash_tool").find("step__foldLabel").textContent, /^Failed after /);
  assert.equal(byTitle("Thinking").find("step__fold"), null);
});

test("a public message stays out of the trace unless the panel shows them", () => {
  const panel = createReasoningPanel();
  panel.upsert(step("s1", { title: "read_file" }));
  panel.upsert(step("m1", { kind: "message", title: "Looking", body: "Reading the config." }));
  panel.upsert(step("s2", { title: "git.diff" }));

  assert.deepEqual(titles(topList(panel)), ["read_file", "git.diff"]);
});

test("with showPublicMessages a public message is one compact line in its place", () => {
  const panel = createReasoningPanel({ showPublicMessages: true });
  const read = step("s1", { title: "read_file", generation_id: "g1" });
  const said = step("m1", { kind: "message", title: "Looking", body: "Reading the config." });
  panel.upsert(read);
  panel.upsert(said);
  panel.upsert(step("s2", { title: "git.diff", generation_id: "g1" }));

  const list = topList(panel);
  // Реплика без генерации не входит в блок вызовов g1 и стоит по времени до него.
  assert.equal(rows(list).length, 2);
  const message = rows(list)[0];
  assert.ok(message.classList.contains("step--message"));
  // The message speaks for itself: body as the line, the icon, and nothing
  // to open - no prose, no payloads, no head button, no clock.
  assert.equal(message.find("step__messageText").textContent, "Reading the config.");
  assert.equal(message.find("step__messageText").title, "Reading the config.");
  assert.equal(message.find("step__prose"), null);
  assert.equal(message.find("step__head"), null);
  assert.equal(message.find("step__timing"), null);
  assert.equal(message.find("payload__label"), null);
  assert.equal(message.find("icon").querySelector("path").getAttribute("d"), ICONS.message);

  // Повторная отправка реплики обновляет ту же строку и не рвёт блок вызовов.
  panel.upsert({ ...said, body: "Read it: all good." });
  assert.equal(rows(list).length, 2);
  assert.equal(message.find("step__messageText").textContent, "Read it: all good.");

  // A nested message is compact too, but stays inside its sub-agent block.
  panel.upsert(step("a1", { kind: "agent", title: "coder", generation_id: "g1" }));
  panel.upsert(step("m2", { kind: "message", title: "Note", body: "Fixed.", parent_id: "a1" }));
  const run = rows(list).find((row) => row.dataset.kind === "agent");
  const block = rows(agentList(run)).find((row) => row.find("step__title").textContent === "coder");
  const nested = rows(agentList(block))[0];
  assert.equal(nested.find("step__messageText").textContent, "Fixed.");
  assert.equal(nested.find("step__title"), null);
});

test("a stored block still running gets no clock invented from the epoch", () => {
  const panel = createReasoningPanel();
  const stored = () => [
    step("a", { kind: "agent", title: "coder", status: "running", at_ms: 20_000, duration_ms: null }),
    step("s", { title: "read_file", parent_id: "a", status: "running", at_ms: 21_000, duration_ms: null }),
  ];

  panel.hydrate(stored());
  const block = rows(topList(panel))[0];
  assert.equal(block.find("step__foldTime").textContent, "", "unknown time stays blank");

  // The same trace read again (a second reload) says exactly the same thing.
  panel.hydrate(stored());
  assert.equal(rows(topList(panel))[0].find("step__foldTime").textContent, "");
  assert.equal(panel.el.find("reasoning__headline").textContent, "1 step");
});

test("a block frozen while running keeps its recorded interval and its status", () => {
  const panel = createReasoningPanel();
  panel.hydrate([
    step("a", { kind: "agent", title: "coder", status: "running", at_ms: 20_000, duration_ms: 60_000 }),
  ]);

  const row = rows(topList(panel))[0];
  assert.equal(row.dataset.status, "running", "a step cut off mid-run was not a success");
  assert.equal(row.find("step__foldTime").textContent, "1m");
});

test("a stored turn shows the duration it recorded, not a sum of its steps", () => {
  const panel = createReasoningPanel();
  panel.hydrate([step("s1", { at_ms: 0, duration_ms: 10_000 })], { durationMs: 30_000 });

  assert.equal(panel.el.find("reasoning__headline").textContent, "Worked for 30s");
  assert.equal(panel.el.find("reasoning__timer").textContent, "· 1 step");
});

test("a stored trace with no recorded time counts steps instead of inventing one", () => {
  const panel = createReasoningPanel();
  panel.hydrate([step("t", { title: "read_file", at_ms: 20_000, duration_ms: null })]);

  assert.equal(panel.el.find("reasoning__headline").textContent, "1 step");
  assert.equal(panel.el.find("reasoning__timer").textContent, "");
});

test("a reattached panel measures its rows from the turn's start", () => {
  const panel = createReasoningPanel();
  panel.start(80_000, 80_000); // the page attached 80 s into the turn
  panel.upsert(step("a", { kind: "agent", title: "coder", status: "running", at_ms: 40_000, duration_ms: null }));

  const row = rows(topList(panel))[0];
  assert.equal(row.find("step__foldTime").textContent, "40s");
  panel.finish(80_000);
});

test("the attached frame re-bases the live clock on the server's elapsed", () => {
  const panel = createReasoningPanel();
  panel.start(10_000, 10_000);
  panel.upsert(step("a", { kind: "agent", title: "coder", status: "running", at_ms: 5_000, duration_ms: null }));

  panel.rebase(40_000, 40_000);

  assert.equal(panel.el.find("reasoning__timer").textContent, "40s");
  assert.equal(rows(topList(panel))[0].find("step__foldTime").textContent, "35s");
  panel.finish(40_000);
});


test("a parallel batch wears the agents icon only when one of its calls delegates to an agent", () => {
  const panel = createReasoningPanel();
  panel.hydrate([
    step("p1", { kind: "agent", title: "Parallel calls", tool: "parallel", detail: '{"calls": [{"tool": "read_file"}]}' }),
    step("p2", { title: "read_file", parent_id: "p1" }),
    step("q1", { kind: "agent", title: "Parallel calls", tool: "parallel", detail: '{"calls": [{"tool": "bash_tool"}, {"tool": "orchestrate"}]}' }),
    step("q2", { title: "bash_tool", parent_id: "q1" }),
    step("q3", { kind: "agent", title: "orchestrate", parent_id: "q1" }),
  ]);
  const [tools, agents] = rows(topList(panel));
  assert.equal(tools.find("step__icon").dataset.path, ICONS.tool, "plain tools: the tool icon");
  assert.equal(agents.find("step__icon").dataset.path, ICONS.users, "a delegation inside: the agents icon");
});

test("a parallel batch lists its calls in the order they ended, the unfinished one last", () => {
  const panel = createReasoningPanel();
  const batch = () => rows(topList(panel))[0];
  panel.upsert(step("p1", { kind: "agent", title: "Parallel calls", tool: "parallel", status: "running", duration_ms: null }));
  panel.upsert(step("a", { title: "a", parent_id: "p1", at_ms: 0, status: "running", duration_ms: null }));
  panel.upsert(step("b", { title: "b", parent_id: "p1", at_ms: 1, status: "running", duration_ms: null }));
  panel.upsert(step("c", { title: "c", parent_id: "p1", at_ms: 2, status: "running", duration_ms: null }));
  assert.deepEqual(titles(agentList(batch())), ["a", "b", "c"], "in order of start while all run");

  panel.upsert(step("b", { parent_id: "p1", at_ms: 1, duration_ms: 50 }));
  assert.deepEqual(titles(agentList(batch())), ["b", "a", "c"], "the one that finished goes before those still running");
  panel.upsert(step("c", { parent_id: "p1", at_ms: 2, duration_ms: 10 }));
  panel.upsert(step("a", { parent_id: "p1", at_ms: 0, duration_ms: 100 }));
  assert.deepEqual(titles(agentList(batch())), ["c", "b", "a"], "ended earliest first, ended last last");
});

test("the panel reads top-level tools in the order they ended, the unfinished one last", () => {
  const panel = createReasoningPanel();
  panel.start();
  panel.upsert(step("p1", { kind: "agent", title: "Parallel calls", tool: "parallel", at_ms: 1, status: "running", duration_ms: null }));
  panel.upsert(step("a", { title: "Show bead a", parent_id: "p1", at_ms: 2, status: "running", duration_ms: null }));
  panel.upsert(step("b", { title: "Show bead b", parent_id: "p1", at_ms: 3, status: "running", duration_ms: null }));
  panel.upsert(step("s1", { title: "Show bead 1", at_ms: 4, status: "running", duration_ms: null }));
  panel.upsert(step("s2", { title: "Update bead 2", at_ms: 5, status: "running", duration_ms: null }));
  panel.upsert(step("s3", { title: "Show bead 3", at_ms: 6, status: "running", duration_ms: null }));

  // The running batch and calls sort by their start for as long as nothing ended.
  assert.deepEqual(titles(topList(panel)), ["Parallel calls", "Show bead 1", "Update bead 2", "Show bead 3"]);

  panel.upsert(step("s3", { at_ms: 6, duration_ms: 10 }));
  panel.upsert(step("s1", { at_ms: 4, duration_ms: 30 }));
  // Settled calls first, by when they ended; the ones still running keep their start order after them.
  assert.deepEqual(titles(topList(panel)), ["s3", "s1", "Parallel calls", "Update bead 2"]);
  panel.finish(100);
});

test("the pre-model block nests admission and warm-up as one tree", () => {
  const panel = createReasoningPanel();
  panel.hydrate([
    step("prep", { kind: "prepare", title: "Preparing this turn", at_ms: 0, duration_ms: 90 }),
    step("adm", { kind: "prepare", title: "Admission", parent_id: "prep", at_ms: 0, duration_ms: 20 }),
    step("hist", { kind: "prepare", title: "History loaded", parent_id: "prep", at_ms: 20, duration_ms: 0 }),
    step("warm", { kind: "prepare", title: "Warming the runtime", parent_id: "prep", at_ms: 30, duration_ms: 50 }),
    step("ask", { kind: "tool", title: "Search", at_ms: 100, duration_ms: 10 }),
  ]);

  const top = rows(topList(panel));
  assert.deepEqual(titles(topList(panel)), ["Preparing this turn", "Search"]);
  assert.deepEqual(titles(agentList(top[0])), ["Admission", "History loaded", "Warming the runtime"]);
});

test("the prepare block is the active branch while it runs, then folds", () => {
  const panel = createReasoningPanel();
  panel.start();
  panel.upsert(step("prep", { kind: "prepare", status: "running", title: "Preparing this turn", at_ms: 0, duration_ms: null }));
  const block = rows(topList(panel))[0];
  assert.ok(block.classList.contains("is-open"), "the running pre-model block is open");

  panel.upsert(step("adm", { kind: "prepare", status: "running", title: "Admission", parent_id: "prep", at_ms: 0, duration_ms: null }));
  assert.deepEqual(titles(agentList(block)), ["Admission"]);

  panel.finish(120);
  panel.upsert(step("adm", { kind: "prepare", status: "done", title: "Admission", parent_id: "prep", at_ms: 0, duration_ms: 20 }));
  panel.upsert(step("prep", { kind: "prepare", status: "done", title: "Preparing this turn", at_ms: 0, duration_ms: 20 }));
  assert.ok(!block.classList.contains("is-open"), "a finished branch folds; a click reopens it");
});

test("a lazy parallel batch loads its record without leaving a placeholder behind", async () => {
  const panel = createReasoningPanel();
  const asked = [];
  const loadStep = async (id) => {
    asked.push(id);
    return step(id, { kind: "agent", title: "Parallel calls", tool: "parallel", body: '{"results": []}' });
  };
  panel.hydrate([
    step("p1", { kind: "agent", title: "Parallel calls", tool: "parallel", lazy: true, detail: "", body: "" }),
    step("p2", { title: "read_file", parent_id: "p1" }),
  ], { loadStep });
  const batch = rows(topList(panel))[0];
  batch.find("step__head").click();
  await new Promise((resolve) => setImmediate(resolve));

  assert.deepEqual(asked, ["p1"]);
  // The batch shows its calls, never a payload of its own: no "Loading…" left
  // hanging under the block once the record arrives.
  assert.deepEqual(batch.findAll("payload__empty").map((node) => node.textContent), []);
});

test("calls made one after another read as one line, a single call does not", () => {
  const panel = createReasoningPanel();
  panel.hydrate([
    step("a", { title: "read_file", at_ms: 100, duration_ms: 50, generation_id: "g1" }),
    step("b", { title: "read_file", at_ms: 200, duration_ms: 50, generation_id: "g1" }),
    step("c", { title: "grep", at_ms: 300, duration_ms: 50, generation_id: "g1" }),
    step("d", { title: "bash_tool", at_ms: 400, duration_ms: 50, generation_id: "g1" }),
  ]);
  const top = topList(panel);
  assert.deepEqual(titles(top), ["Sequential calls"]);
  const run = rows(top)[0];
  assert.match(run.find("step__subtitle").textContent, /^4 calls: read_file ×2, grep, bash_tool$/);
  assert.deepEqual(titles(agentList(run)), ["read_file", "read_file", "grep", "bash_tool"]);

  const single = createReasoningPanel();
  single.hydrate([step("one", { title: "read_file", at_ms: 100, duration_ms: 50 })]);
  assert.deepEqual(titles(topList(single)), ["read_file"], "one call is not a group");
});

test("overlapping calls of one generation still form one run", () => {
  const panel = createReasoningPanel();
  panel.hydrate([
    step("a", { title: "slow", at_ms: 100, duration_ms: 500, generation_id: "g1" }),
    step("b", { title: "overlapping", at_ms: 200, duration_ms: 50, generation_id: "g1" }),
    step("c", { title: "after", at_ms: 1000, duration_ms: 50, generation_id: "g1" }),
  ]);
  const top = topList(panel);
  assert.deepEqual(titles(top), ["Sequential calls"]);
  assert.deepEqual(titles(agentList(rows(top)[0])), ["overlapping", "slow", "after"]);
});

test("calls stamped a few milliseconds into each other still form one run", () => {
  // Real trace: four bookkeeping calls 78, 13 and 9 ms apart. Each starts
  // before the one before it ended, because start and end are stamped from
  // different events - not because they overlapped.
  const panel = createReasoningPanel();
  panel.hydrate([
    step("a", { title: "Show bead", at_ms: 35_021, duration_ms: 94, generation_id: "g1" }),
    step("b", { title: "Show bead", at_ms: 35_103, duration_ms: 21, generation_id: "g1" }),
    step("c", { title: "Update bead", at_ms: 35_116, duration_ms: 79, generation_id: "g1" }),
    step("d", { title: "Update bead", at_ms: 35_125, duration_ms: 131, generation_id: "g1" }),
  ]);
  const top = topList(panel);
  assert.deepEqual(titles(top), ["Sequential calls"], "one run, not four rows");
  assert.match(rows(top)[0].find("step__subtitle").textContent, /^4 calls: Show bead ×2, Update bead ×2$/);
});

test("a parallel batch between calls does not split their run and stays apart", () => {
  // Real trace: Show bead, параллельный батч, затем Find callers и Symbol.
  // Вставка батча не рвёт вызовы одной генерации; сам parallel — свой блок.
  const panel = createReasoningPanel();
  panel.hydrate([
    step("show", { title: "Show bead", at_ms: 35_021, duration_ms: 94, generation_id: "g1" }),
    step("batch", { kind: "agent", title: "Parallel calls", tool: "parallel", at_ms: 19_404, duration_ms: 402_102 }),
    step("find", { title: "Find callers", at_ms: 425_349, duration_ms: 233, generation_id: "g1" }),
    step("symbol", { title: "Symbol details", at_ms: 428_413, duration_ms: 218, generation_id: "g1" }),
  ]);
  const top = topList(panel);
  assert.deepEqual(titles(top), ["Parallel calls", "Sequential calls"]);
  assert.deepEqual(titles(agentList(rows(top)[1])), ["Show bead", "Find callers", "Symbol details"]);
});

test("a thought or a spoken line between calls does not split the run", () => {
  const like = (id, f = {}) => step(id, { at_ms: 100, duration_ms: 50, generation_id: "g1", ...f });
  const thought = createReasoningPanel();
  thought.hydrate([
    like("a", { title: "read_file" }),
    like("b", { title: "read_file", at_ms: 200 }),
    like("t", { kind: "reasoning", title: "Thinking", at_ms: 300, duration_ms: 500 }),
    like("c", { title: "read_file", at_ms: 900 }),
    like("d", { title: "read_file", at_ms: 1000 }),
  ]);
  // Текст своей генерации читается до её вызовов, а вызовы — один блок.
  assert.deepEqual(titles(topList(thought)), ["Thinking", "Sequential calls"]);
  assert.equal(rows(agentList(rows(topList(thought))[1])).length, 4);

  const spoken = createReasoningPanel({ showPublicMessages: true });
  spoken.hydrate([
    like("a", { title: "read_file" }),
    like("b", { title: "read_file", at_ms: 200 }),
    like("m", { kind: "message", title: "Said", body: "Looking", at_ms: 300, duration_ms: 10 }),
    like("c", { title: "read_file", at_ms: 900 }),
    like("d", { title: "read_file", at_ms: 1000 }),
  ]);
  // A message row has no title of its own: it says its words.
  const lines = rows(topList(spoken)).map((row) => row.find("step__title") ?? row.find("step__messageText"));
  assert.deepEqual(lines.map((node) => node.textContent), ["Looking", "Sequential calls"]);
});

test("a run that loses its second call is a call again", () => {
  const panel = createReasoningPanel();
  panel.hydrate([
    step("a", { title: "read_file", at_ms: 100, duration_ms: 50, generation_id: "g1" }),
    step("b", { title: "grep", at_ms: 200, duration_ms: 50, generation_id: "g1" }),
  ]);
  const run = rows(topList(panel))[0];
  assert.equal(run.find("step__title").textContent, "Sequential calls");

  panel.remove("b");
  assert.deepEqual(titles(topList(panel)), ["read_file"], "one call left: no group");
});

test("a run with a failure inside opens itself while the turn runs", () => {
  const panel = createReasoningPanel();
  panel.start();
  panel.upsert(step("a", { title: "read_file", at_ms: 100, generation_id: "g1" }));
  panel.upsert(step("b", { title: "bash_tool", status: "error", tone: "error", at_ms: 200, duration_ms: 5, generation_id: "g1" }));
  const run = rows(topList(panel))[0];
  assert.equal(run.find("step__title").textContent, "Sequential calls");
  assert.ok(run.classList.contains("is-open"), "the failure is not hidden behind a fold");
  assert.equal(run.find("step__flag").dataset.kind, "error", "the run wears the failure itself");
  panel.finish(300);
});


test("a generation's calls form one run and its usage counts once", () => {
  const panel = createReasoningPanel();
  // One model response streams two calls: each row carries that response's
  // usage, so the run's own line says it once instead of adding the copies.
  // The later copy holds the response's final reading, not a partial one.
  panel.hydrate([
    step("a", { title: "Search text", at_ms: 100, duration_ms: 50, generation_id: "g1", tokens_in: 113_000, tokens_out: 212 }),
    step("b", { title: "Read file", at_ms: 200, duration_ms: 50, generation_id: "g1", tokens_in: 115_000, tokens_out: 220 }),
  ]);
  const run = rows(topList(panel))[0];
  assert.equal(run.find("step__title").textContent, "Sequential calls");
  assert.match(run.find("step__subtitle").textContent, /^2 calls: Search text, Read file$/);
  assert.equal(run.find("step__usage").textContent, "↑115k ↓220");
});

test("calls of different generations never form one run", () => {
  const panel = createReasoningPanel();
  panel.hydrate([
    step("a", { title: "first answer", at_ms: 100, duration_ms: 50, generation_id: "g1" }),
    step("b", { title: "second answer", at_ms: 200, duration_ms: 50, generation_id: "g2" }),
    step("c", { title: "second answer again", at_ms: 300, duration_ms: 50, generation_id: "g2" }),
  ]);
  // The first call is a response of its own; the two after it are the next one.
  const top = topList(panel);
  assert.deepEqual(titles(top), ["first answer", "Sequential calls"]);
  assert.deepEqual(titles(agentList(rows(top)[1])), ["second answer", "second answer again"]);
});

test("a call with no generation id neither joins a run nor splits its calls", () => {
  const panel = createReasoningPanel();
  panel.hydrate([
    step("a", { title: "read_file", at_ms: 100, duration_ms: 50, generation_id: "g1" }),
    step("unknown", { title: "legacy call", at_ms: 200, duration_ms: 50 }),
    step("b", { title: "grep", at_ms: 300, duration_ms: 50, generation_id: "g1" }),
  ]);
  // Вызов без генерации остаётся отдельной строкой, а вызовы g1 вокруг него — один блок.
  const top = topList(panel);
  assert.deepEqual(titles(top), ["legacy call", "Sequential calls"]);
  assert.deepEqual(titles(agentList(rows(top)[1])), ["read_file", "grep"]);
});

test("a live turn groups each generation apart, across another generation", () => {
  const panel = createReasoningPanel();
  panel.start();
  panel.upsert(step("a", { title: "read_file", at_ms: 100, duration_ms: 50, generation_id: "g1" }));
  panel.upsert(step("b", { title: "grep", at_ms: 200, duration_ms: 50, generation_id: "g2" }));
  panel.upsert(step("c", { title: "bash_tool", at_ms: 300, duration_ms: 50, generation_id: "g1" }));
  // Вызовы g1 объединены через вставку g2, а g2 остаётся отдельной строкой.
  const top = topList(panel);
  assert.deepEqual(titles(top), ["grep", "Sequential calls"]);
  assert.deepEqual(titles(agentList(rows(top)[1])), ["read_file", "bash_tool"]);
  panel.finish(400);
});

// -- one grouping for a live turn and a stored trace ----------------------

const stored = (steps) => {
  const panel = createReasoningPanel();
  panel.hydrate(steps, { durationMs: 1_000 });
  return panel;
};
const calls = () => [
  step("a", { title: "read_file", at_ms: 100, duration_ms: 50, generation_id: "g1", tokens_in: 100, tokens_out: 5 }),
  step("b", { title: "grep", at_ms: 200, duration_ms: 50, generation_id: "g1", tokens_in: 100, tokens_out: 5 }),
];

test("a live turn and the stored trace group the same calls the same way", () => {
  const live = createReasoningPanel();
  live.start();
  for (const next of calls()) live.upsert(next);
  live.finish(400);
  const history = stored(calls());
  assert.deepEqual(titles(topList(live)), ["Sequential calls"]);
  assert.deepEqual(titles(topList(history)), ["Sequential calls"]);
  assert.equal(rows(agentList(rows(topList(live))[0])).length, 2);
  assert.equal(rows(agentList(rows(topList(history))[0])).length, 2);
  assert.equal(rows(topList(history))[0].find("step__subtitle").textContent, "2 calls: read_file, grep");
});

test("a generation known late still groups its calls", () => {
  const panel = createReasoningPanel();
  panel.start();
  const [a, b] = calls();
  // The first call's row is written before the response confirms its id.
  panel.upsert({ ...a, generation_id: null });
  panel.upsert(b);
  assert.deepEqual(titles(topList(panel)), ["read_file", "grep"]);
  panel.upsert(a);
  assert.deepEqual(titles(topList(panel)), ["Sequential calls"]);
  assert.equal(rows(agentList(rows(topList(panel))[0])).length, 2);
  panel.finish(400);
});

test("running calls of one generation are grouped before they settle", () => {
  const panel = createReasoningPanel();
  panel.start();
  const [a, b] = calls();
  panel.upsert({ ...a, status: "running", duration_ms: null });
  panel.upsert({ ...b, status: "running", duration_ms: null });
  // Пока оба выполняются, они уже один блок из той же генерации.
  assert.deepEqual(titles(topList(panel)), ["Sequential calls"]);
  assert.equal(rows(topList(panel))[0].dataset.status, "running");
  panel.upsert(a);
  assert.deepEqual(titles(topList(panel)), ["Sequential calls"]);
  assert.equal(rows(topList(panel))[0].dataset.status, "running");
  panel.upsert(b);
  const run = rows(topList(panel))[0];
  assert.equal(run.dataset.status, "done");
  assert.equal(run.find("step__timing").textContent, "150ms");
  panel.finish(400);
});

test("a run keeps what the reader opened while its calls change", () => {
  const panel = createReasoningPanel();
  panel.start();
  const [a, b] = calls();
  panel.upsert(a);
  panel.upsert(b);
  const run = rows(topList(panel))[0];
  run.find("step__head").click();
  assert.ok(run.classList.contains("is-open"));
  panel.upsert({ ...b, status: "error", tone: "error" });
  // The same run, the same block: still open, now saying what failed.
  assert.equal(rows(topList(panel))[0], run);
  assert.ok(run.classList.contains("is-open"));
  assert.equal(run.dataset.status, "error");
  panel.finish(400);
});

test("the plan does not split a generation's calls live or stored", () => {
  const [a, b] = calls();
  const plan = step("p", { kind: "plan", title: "Update plan", at_ms: 150, duration_ms: 10, plan: { tasks: [] } });
  const history = stored([a, plan, b]);
  assert.deepEqual(titles(topList(history)), ["Sequential calls"]);
  const live = createReasoningPanel();
  live.start();
  for (const next of [a, plan, b]) live.upsert(next);
  assert.deepEqual(titles(topList(live)), ["Sequential calls"]);
  live.finish(400);
});

test("calls of one generation without times still form one run", () => {
  const panel = createReasoningPanel();
  panel.hydrate([
    step("a", { title: "read_file", at_ms: null, duration_ms: null, generation_id: "g1" }),
    step("b", { title: "grep", at_ms: null, duration_ms: null, generation_id: "g1" }),
  ]);
  const top = topList(panel);
  assert.deepEqual(titles(top), ["Sequential calls"]);
  assert.deepEqual(titles(agentList(rows(top)[0])), ["read_file", "grep"]);
});

test("a run keeps its block when an earlier call of the generation arrives", () => {
  const panel = createReasoningPanel();
  panel.start();
  const [a, b] = calls();
  panel.upsert(a);
  panel.upsert(b);
  const run = rows(topList(panel))[0];
  run.find("step__head").click();
  assert.ok(run.classList.contains("is-open"));
  // Запоздавший вызов той же генерации с более ранним временем входит в тот же блок.
  panel.upsert(step("z", { title: "early", at_ms: 50, duration_ms: 50, generation_id: "g1" }));
  assert.equal(rows(topList(panel))[0], run);
  assert.ok(run.classList.contains("is-open"));
  assert.deepEqual(titles(agentList(run)), ["early", "read_file", "grep"]);
  panel.finish(400);
});

test("a late intro text of a generation is read before its calls even after finish", () => {
  const panel = createReasoningPanel({ showPublicMessages: true });
  panel.start();
  const [a, b] = calls();
  panel.upsert(a);
  panel.upsert(b);
  panel.finish(400);
  // В combined запоздавшие вводные текст и реплика той же генерации приходят
  // после завершения хода; они всё равно встают перед блоком вызовов.
  panel.upsert(step("m", { kind: "message", title: "", body: "Intro", generation_id: "g1", at_ms: 600, duration_ms: 10 }));
  panel.upsert(step("t", { kind: "reasoning", title: "Thinking", body: "Plan", generation_id: "g1", at_ms: 700, duration_ms: 10 }));
  const lines = rows(topList(panel)).map((row) => row.find("step__title") ?? row.find("step__messageText"));
  assert.deepEqual(lines.map((node) => node.textContent), ["Intro", "Thinking", "Sequential calls"]);
});

// -- the host's own calls (start-up) ---------------------------------------

test("the host's set-up calls are a block of their own, apart from the model's", () => {
  const setup = [
    step("u1", { title: "Load workspace", at_ms: 10, duration_ms: 5, startup: true }),
    step("u2", { title: "Warm agent", at_ms: 20, duration_ms: 5, startup: true }),
  ];
  const history = stored([...setup, ...calls()]);
  const top = rows(topList(history));
  assert.deepEqual(titles(topList(history)), ["Set-up calls", "Sequential calls"]);
  assert.equal(top[0].dataset.tool, undefined);
  assert.equal(top[0].find("step__icon").dataset.path, ICONS.prepare);
  assert.deepEqual(titles(agentList(top[0])), ["Load workspace", "Warm agent"]);
  assert.match(top[0].find("step__subtitle").textContent, /2 calls: Load workspace, Warm agent/);
  // Only the model's response is usage; set-up block честно говорит, что модели не было.
  assert.equal(top[0].find("step__usage").textContent, "no model call");
  assert.equal(top[1].find("step__usage").textContent, "↑100 ↓5");
  // No set-up call stands beside its block as well.
  assert.equal(top.length, 2);
  const live = createReasoningPanel();
  live.start();
  for (const next of [...setup, ...calls()]) live.upsert(next);
  assert.deepEqual(titles(topList(live)), ["Set-up calls", "Sequential calls"]);
  live.finish(400);
});

test("a lone set-up call is a row of its own until a second one comes", () => {
  const panel = createReasoningPanel();
  panel.start();
  panel.upsert(step("u1", { title: "Warm agent", at_ms: 10, duration_ms: 5, startup: true }));
  assert.deepEqual(titles(topList(panel)), ["Warm agent"]);
  panel.upsert(step("u2", { title: "Load workspace", at_ms: 20, duration_ms: 5, startup: true }));
  assert.deepEqual(titles(topList(panel)), ["Set-up calls"]);
  panel.remove("u2");
  assert.deepEqual(titles(topList(panel)), ["Warm agent"]);
  panel.finish(400);
});

test("a public message row shows its generation's tokens", () => {
  // Промежуточное сообщение — строка того же ответа: shared-токены видны и здесь.
  const panel = createReasoningPanel({ showPublicMessages: true });
  panel.upsert(step("m1", {
    kind: "message", title: "", body: "Stage one is done.",
    generation_id: "g1", usage_state: "known", tokens_in: 1200, tokens_out: 150,
  }));

  const row = rows(topList(panel))[0];
  assert.equal(row.find("step__usage").textContent, "↑1.2k ↓150");
});

test("hydrate deduplicates shared generations and keeps nested ones", () => {
  // Reasoning и tool-вызовы одного ответа несут одни shared-цифры: сумма по
  // строкам удвоила бы генерацию. Дочерняя генерация субагента при этом не
  // теряется, а unknown-генерация помечает итог частичным (+).
  const panel = createReasoningPanel();
  panel.hydrate([
    step("s1", { kind: "reasoning", title: "Thinking", generation_id: "g1", usage_state: "known", tokens_in: 1200, tokens_out: 150 }),
    step("s2", { title: "read_file", generation_id: "g1", usage_state: "known", tokens_in: 1200, tokens_out: 150 }),
    step("s3", { kind: "agent", title: "coder", generation_id: "g1", usage_state: "known", tokens_in: 1200, tokens_out: 150 }),
    step("s4", { title: "bash_tool", parent_id: "s3", generation_id: "g2", usage_state: "known", tokens_in: 40, tokens_out: 9 }),
    step("s5", { title: "silent_call", parent_id: "s3", generation_id: "g3", usage_state: "unknown", tokens_in: 0, tokens_out: 0 }),
  ], { durationMs: 5_000 });

  assert.match(panel.el.find("reasoning__timer").textContent, /↑1\.2k ↓159 \+/);
});

test("hydrate prefers the stored server turn total over recomputing", () => {
  // Metadata сообщения несёт итог recorder'а: reload показывает ту же цифру,
  // что live done, даже если по шагам видна только часть генераций.
  const panel = createReasoningPanel();
  panel.hydrate([
    step("s1", { kind: "reasoning", title: "Thinking", generation_id: "g1", usage_state: "known", tokens_in: 100, tokens_out: 10 }),
  ], { durationMs: 5_000, tokensIn: 5000, tokensOut: 600, tokensMissing: 2 });

  assert.match(panel.el.find("reasoning__timer").textContent, /↑5\.0k ↓600 \+/);
});

test("an agent row separates the delegating generation from the delegate's spend", () => {
  const panel = createReasoningPanel();
  panel.hydrate([
    step("a1", {
      kind: "agent", title: "coder", generation_id: "g1", usage_state: "known",
      tokens_in: 100, tokens_out: 10, subtree_tokens_in: 140, subtree_tokens_out: 19, subtree_missing: 1,
    }),
  ], { durationMs: 5_000 });

  const row = rows(topList(panel))[0];
  // Породившая генерация — отдельно, расход внутри блока — отдельно, unknown в нём — плюсом.
  assert.equal(row.find("step__usage").textContent, "↑100 ↓10 · delegate ↑40 ↓9 +");
});

test("every row kind shows a visible usage state", () => {
  // Матрица состояний × разновидностей строк: known-zero виден нулём,
  // unknown — недоступностью, none — отсутствием вызова модели.
  const shown = (fields, options) => {
    const panel = createReasoningPanel(options);
    panel.hydrate([step("s1", fields)], { durationMs: 100 });
    return rows(topList(panel))[0].find("step__usage").textContent;
  };

  // Обычная строка шага (tool).
  assert.equal(shown({ title: "read_file", generation_id: "g1", usage_state: "known", tokens_in: 0, tokens_out: 0 }), "↑0 ↓0");
  assert.equal(shown({ title: "read_file", generation_id: "g1", usage_state: "unknown", tokens_in: 0, tokens_out: 0 }), "usage unavailable");
  assert.equal(shown({ title: "read_file", usage_state: "none" }), "no model call");

  // Reasoning-строка.
  assert.equal(shown({ kind: "reasoning", title: "Thinking", generation_id: "g1", usage_state: "unknown" }), "usage unavailable");

  // Промежуточное сообщение в combined-панели.
  assert.equal(
    shown({ kind: "message", title: "", body: "Stage done.", generation_id: "g1", usage_state: "unknown" }, { showPublicMessages: true }),
    "usage unavailable",
  );
  assert.equal(
    shown({ kind: "message", title: "", body: "Stage done.", usage_state: "none" }, { showPublicMessages: true }),
    "no model call",
  );
  assert.equal(
    shown({ kind: "message", title: "", body: "Stage done.", generation_id: "g1", usage_state: "known", tokens_in: 0, tokens_out: 0 }, { showPublicMessages: true }),
    "↑0 ↓0",
  );

  // Контейнер prepare без модели.
  assert.equal(shown({ kind: "prepare", title: "Checking the workspace", usage_state: "none" }), "no model call");

  // Agent-lane внутри parallel: своей генерации нет, делегат внутри считан.
  assert.equal(
    shown({
      kind: "agent", title: "coder", usage_state: "none",
      tokens_in: 0, tokens_out: 0, subtree_tokens_in: 40, subtree_tokens_out: 9, subtree_missing: 0,
    }),
    "no model call · delegate ↑40 ↓9",
  );

  // Делегат целиком unknown: своя генерация видна, внутри — недоступность.
  assert.equal(
    shown({
      kind: "agent", title: "coder", generation_id: "g1", usage_state: "known",
      tokens_in: 100, tokens_out: 10, subtree_tokens_in: 100, subtree_tokens_out: 10, subtree_missing: 1,
    }),
    "↑100 ↓10 · delegate usage unavailable",
  );
});

test("a known-zero delegate shows delegate ↑0 ↓0 instead of vanishing", () => {
  const panel = createReasoningPanel();
  panel.hydrate([
    step("s1", {
      kind: "agent", title: "coder", generation_id: "g1",
      tokens_in: 100, tokens_out: 10, usage_state: "known",
      subtree_tokens_in: 100, subtree_tokens_out: 10, subtree_missing: 0,
      delegate_generations: 1, delegate_tokens_in: 0, delegate_tokens_out: 0, delegate_missing: 0,
    }),
  ]);
  const row = rows(topList(panel))[0];
  assert.equal(row.find("step__usage").textContent, "↑100 ↓10 · delegate ↑0 ↓0");
});

test("a known-zero turn shows ↑0 ↓0 in the headline after finish", () => {
  const panel = createReasoningPanel();
  panel.hydrate([step("s1", { kind: "media", title: "Read image" })]);
  panel.finish(900, true, { tokensIn: 0, tokensOut: 0, tokensMissing: 0, generationsKnown: 2 });
  assert.match(panel.el.find("reasoning__timer").textContent, /↑0 ↓0/);
});

test("a known-zero stored turn shows ↑0 ↓0 from hydrate totals", () => {
  const panel = createReasoningPanel();
  panel.hydrate([step("s1")], {
    durationMs: 900, tokensIn: 0, tokensOut: 0, tokensMissing: 0, generationsKnown: 1,
  });
  assert.match(panel.el.find("reasoning__timer").textContent, /↑0 ↓0/);
});
