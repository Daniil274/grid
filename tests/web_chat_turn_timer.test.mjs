/**
 * The turn clock on an answer: from the send to the final answer.
 *
 * The clock starts when the turn is sent, is re-anchored to the server's
 * elapsed count when a page attaches to a turn already running (a reload, a
 * reopened tab), and stops only at the turn's end — the server's total from
 * its done frame, or the total stored with the message. Intermediate steps
 * and tokens never freeze it, and a user's own message carries no clock.
 */

import { test } from "node:test";
import assert from "node:assert/strict";

import { installFakeDom } from "./fake_dom.mjs";
import { createMessage } from "../apps/web_chat/js/ui/message.js";

installFakeDom();

const timer = (message) => message.el.find("msg__duration");

// A clock the test steers: `advance` moves the mocked Date.now, the real
// interval still fires on real time.
const withClock = async (run) => {
  const realNow = Date.now;
  let now = 1_800_000_000_000;
  Date.now = () => now;
  try {
    await run((ms) => { now += ms; });
  } finally {
    Date.now = realNow;
  }
};

test("a stored turn shows its recorded total without ticking", () => {
  const message = createMessage({ role: "assistant", content: "done", durationMs: 45_000 });
  const node = timer(message);

  assert.ok(node, "the clock is in the message");
  assert.equal(node.tagName, "SPAN");
  assert.equal(message.el.find("msg__meta").childNodes.includes(node), true, "it sits in the meta row");
  assert.equal(node.hidden, false);
  assert.equal(node.textContent, "45s");

  // Already settled: a late start cannot restart a stored total.
  message.startTurnTimer(5000);
  assert.equal(node.textContent, "45s");
});

test("without a stored total, the clock stays hidden until the turn starts", () => {
  for (const value of [undefined, null, -5, Number.NaN, ""]) {
    const message = createMessage({ role: "assistant", content: "done", durationMs: value });
    const node = timer(message);
    assert.ok(node, `the node exists for ${String(value)}`);
    assert.equal(node.hidden, true, `hidden for ${String(value)}`);
    assert.equal(node.textContent, "", `no text for ${String(value)}`);
  }
});

test("the user's own and system messages never carry a turn clock", () => {
  for (const role of ["user", "system"]) {
    const message = createMessage({ role, content: "hi", durationMs: 4096 });
    assert.equal(timer(message), null, `${role} has no clock`);
  }
});

test("the clock starts at the send and stops at the server's total on done", async () => {
  await withClock((advance) => {
    const message = createMessage({ role: "assistant", content: "" });
    const node = timer(message);

    message.startTurnTimer();
    assert.equal(node.hidden, false);
    assert.equal(node.textContent, "0ms");

    advance(5200);
    // The done frame's total wins over the page's own count.
    message.finishTurnTimer(9000);
    assert.equal(node.textContent, "9.0s");

    // A settle afterwards without a total keeps the server's number.
    advance(60_000);
    message.finishTurnTimer(undefined);
    assert.equal(node.textContent, "9.0s");
  });
});

test("settling without a server total freezes the page's own count", async () => {
  await withClock((advance) => {
    const message = createMessage({ role: "assistant", content: "" });
    const node = timer(message);

    message.startTurnTimer();
    advance(5200);
    message.finishTurnTimer(undefined);
    assert.equal(node.textContent, "5.2s");

    // Frozen: neither time passing nor a late start moves it again.
    advance(60_000);
    message.startTurnTimer(99_000);
    message.finishTurnTimer(undefined);
    assert.equal(node.textContent, "5.2s");
  });
});

test("the running clock keeps ticking between frames", async () => {
  await withClock(async (advance) => {
    const message = createMessage({ role: "assistant", content: "working" });
    const node = timer(message);

    message.startTurnTimer();
    assert.equal(node.textContent, "0ms");

    advance(3000);
    // One real interval pass (the ticker runs every 250ms).
    await new Promise((resolve) => setTimeout(resolve, 300));
    assert.equal(node.textContent, "3.0s");

    message.finishTurnTimer(3000);
    assert.equal(node.textContent, "3.0s");
  });
});

test("attaching to a running turn re-anchors the clock to the server's elapsed", async () => {
  await withClock((advance) => {
    const message = createMessage({ role: "assistant", content: "" });
    const node = timer(message);

    // The page found the turn already running for 20s (a reload, a reopened
    // tab): its clock starts from the server's count, not from zero.
    message.startTurnTimer();
    advance(1000);
    message.startTurnTimer(20_000);
    assert.equal(node.textContent, "20s");

    advance(1000);
    message.finishTurnTimer(undefined);
    assert.equal(node.textContent, "21s");
  });
});

test("a loaded message adopts the stored total without a redraw", () => {
  const message = createMessage({ role: "assistant", content: "answer" });
  const node = timer(message);
  assert.equal(node.hidden, true);

  message.adopt({ id: "m1", durationMs: 5200 });

  assert.equal(timer(message), node);
  assert.equal(node.hidden, false);
  assert.equal(node.textContent, "5.2s");
});

test("adopting a message with no stored total leaves the clock bare", () => {
  const message = createMessage({ role: "assistant", content: "answer" });

  message.adopt({ id: "m1" });

  assert.equal(timer(message).hidden, true);
  assert.equal(timer(message).textContent, "");
});
