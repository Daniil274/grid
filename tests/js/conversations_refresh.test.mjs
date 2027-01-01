import { test } from "node:test";
import assert from "node:assert/strict";
import { createCoalescedRefresh } from "../../apps/web_chat/js/lib/coalesce.js";

/** A `fetch` whose answers are released one at a time, in the test's order. */
function controlledFetch() {
  const calls = [];
  const fetch = () =>
    new Promise((resolve, reject) => {
      calls.push({ resolve, reject });
    });
  return { calls, fetch };
}

const tick = () => new Promise((resolve) => setImmediate(resolve));

test("a page load that refreshes a dozen times sends two requests, not a dozen", async () => {
  const { calls, fetch } = controlledFetch();
  const applied = [];
  const refresh = createCoalescedRefresh(fetch, { apply: (value) => applied.push(value) });

  const waiters = Array.from({ length: 15 }, () => refresh());
  assert.equal(calls.length, 1, "one request is on the wire");

  calls[0].resolve(["old"]);
  await tick();
  assert.equal(calls.length, 2, "the burst left exactly one follow-up");
  assert.deepEqual(applied, [["old"]]);

  calls[1].resolve(["new"]);
  await Promise.all(waiters);
  assert.deepEqual(applied, [["old"], ["new"]]);
  assert.equal(calls.length, 2, "and no more: the follow-up is not repeated");
});

test("a refresh asked for after a mutation is not swallowed by the request already on the wire", async () => {
  const { calls, fetch } = controlledFetch();
  let list = ["chat-a"];
  const applied = [];
  const refresh = createCoalescedRefresh(fetch, { apply: (value) => applied.push(value) });

  const first = refresh();
  // The mutation lands while the pre-mutation request is still out.
  list = ["chat-a", "chat-b"];
  const second = refresh();

  calls[0].resolve(["chat-a"]);
  await tick();
  assert.equal(calls.length, 2, "the mutation's refresh got a request of its own");
  calls[1].resolve(list);

  await Promise.all([first, second]);
  assert.deepEqual(applied, [["chat-a"], ["chat-a", "chat-b"]], "the rail ends on the mutated list");
});

test("a restart's refresh reaches the server even when the page is already listing", async () => {
  const { calls, fetch } = controlledFetch();
  let instance = "before";
  const seen = [];
  const errors = [];
  const refresh = createCoalescedRefresh(
    () => { seen.push(instance); return fetch(); },
    { apply: () => {}, onError: (error) => errors.push(error.message) },
  );

  const boot = refresh();
  instance = "after-restart";
  const restart = refresh(); // chat.reconnectAfterRestart

  calls[0].reject(new Error("connection refused"));
  await tick();
  assert.deepEqual(seen, ["before", "after-restart"]);
  assert.deepEqual(errors, ["connection refused"], "the boot's failure is reported, not thrown at the page");
  calls[1].resolve(["chat-a"]);
  await Promise.all([boot, restart]);
});

test("answers are applied in the order they were asked for, never out of order", async () => {
  const order = [];
  let n = 0;
  const refresh = createCoalescedRefresh(async () => n++, { apply: (value) => order.push(value) });

  await refresh();
  await refresh();
  await refresh();
  assert.deepEqual(order, [0, 1, 2]);
});

test("an answer for another account is dropped, and the next refresh is not", async () => {
  const { calls, fetch } = controlledFetch();
  let user = "alice";
  const applied = [];
  const refresh = createCoalescedRefresh(fetch, {
    apply: (value) => applied.push(value),
    scope: () => user,
  });

  const alices = refresh();
  user = "bob";
  calls[0].resolve(["alice-chat"]);
  await alices;
  assert.deepEqual(applied, [], "the previous account's rail is not painted");

  const bobs = refresh();
  calls[1].resolve(["bob-chat"]);
  await bobs;
  assert.deepEqual(applied, [["bob-chat"]]);
});

test("a failed request is reported and does not block the next one", async () => {
  const { calls, fetch } = controlledFetch();
  const errors = [];
  const applied = [];
  const refresh = createCoalescedRefresh(fetch, {
    apply: (value) => applied.push(value),
    onError: (error) => errors.push(error.message),
  });

  const failed = refresh();
  calls[0].reject(new Error("lock timeout"));
  await failed;
  assert.deepEqual(errors, ["lock timeout"]);

  const next = refresh();
  assert.equal(calls.length, 2);
  calls[1].resolve(["chat-a"]);
  await next;
  assert.deepEqual(applied, [["chat-a"]]);
});
