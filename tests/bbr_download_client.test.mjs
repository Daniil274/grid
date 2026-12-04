/**
 * The staging opt-in shim (deploy/bbr-ingress/client/bbr-download.js).
 *
 * What it must do, and nothing else:
 *   - leave every request alone until `enable()` is called;
 *   - route GET/HEAD of /api/workspace/files/... on the page's own host to the
 *     BBR origin, with credentials and the caller's headers intact;
 *   - fall back to the original URL on a network error or on 421/502/503/504;
 *   - hand 401/403/404 and a successful response back untouched (an access
 *     decision is not a transport failure);
 *   - never touch another path, another method or another host.
 */

import { test } from "node:test";
import assert from "node:assert/strict";

const { createBbrFetch, enable, enabled, toBbrUrl, DOWNLOAD_PATH } = await import(
  "../deploy/bbr-ingress/client/bbr-download.js"
);

const PAGE = "https://geocrs.ru";
const BBR = "https://geocrs.ru:18443";
const FILE = "/api/workspace/files/user/big.bin?context=abc";

/** A fetch that records calls and answers from a table of (url -> response). */
function recorder(answers = []) {
  const calls = [];
  const fetchImpl = async (input, init = {}) => {
    calls.push({ url: String(input), init });
    const answer = answers.shift();
    if (answer instanceof Error) throw answer;
    if (typeof answer === "function") return answer(input, init);
    return (
      answer ?? {
        status: 200,
        ok: true,
        body: { cancel: async () => {} },
        headers: { get: () => null },
      }
    );
  };
  return { calls, fetchImpl };
}

const request = (url, init = {}) => ({ url, init });

test("toBbrUrl keeps path and query, changes only the port", () => {
  assert.equal(toBbrUrl(FILE, BBR, PAGE), `${BBR}${FILE}`);
  assert.equal(toBbrUrl(`${PAGE}${FILE}`, BBR, PAGE), `${BBR}${FILE}`);
});

test("toBbrUrl refuses other paths, empty file paths and other hosts", () => {
  assert.equal(toBbrUrl("/grid/", BBR, PAGE), null);
  assert.equal(toBbrUrl("/api/workspace/files/", BBR, PAGE), null);
  assert.equal(toBbrUrl("/api/workspace/media-probe/x.mp4", BBR, PAGE), null);
  assert.equal(toBbrUrl("/api/workspace/files/../../etc/passwd", BBR, PAGE), null);
  assert.equal(toBbrUrl("https://elsewhere.example/api/workspace/files/x", BBR, PAGE), null);
  assert.equal(toBbrUrl(FILE, "http://geocrs.ru:18443", PAGE), null);
});

test("a GET/HEAD download is routed to the BBR origin and keeps its headers", async () => {
  const { calls, fetchImpl } = recorder();
  const fetch = createBbrFetch({ origin: BBR, fetchImpl, pageOrigin: PAGE });
  await fetch(FILE, {
    method: "GET",
    credentials: "same-origin",
    headers: { Range: "bytes=0-99", "If-Range": '"etag-1"' },
  });
  assert.equal(calls.length, 1);
  assert.equal(calls[0].url, `${BBR}${FILE}`);
  assert.equal(calls[0].init.credentials, "include");
  assert.equal(calls[0].init.mode, "cors");
  assert.deepEqual(calls[0].init.headers, { Range: "bytes=0-99", "If-Range": '"etag-1"' });
});

test("HEAD is routed too, and an explicit omit is respected", async () => {
  const { calls, fetchImpl } = recorder();
  const fetch = createBbrFetch({ origin: BBR, fetchImpl, pageOrigin: PAGE });
  await fetch(FILE, { method: "HEAD", credentials: "omit" });
  assert.equal(calls[0].url, `${BBR}${FILE}`);
  assert.equal(calls[0].init.credentials, "omit");
});

test("another path, another method and another host are not touched", async () => {
  const { calls, fetchImpl } = recorder();
  const fetch = createBbrFetch({ origin: BBR, fetchImpl, pageOrigin: PAGE });
  await fetch("/grid/", { method: "GET" });
  await fetch("/api/workspace/files/x", { method: "POST", body: "b" });
  await fetch("https://elsewhere.example/api/workspace/files/x", { method: "GET" });
  assert.deepEqual(calls.map((c) => c.url), ["/grid/", "/api/workspace/files/x", "https://elsewhere.example/api/workspace/files/x"]);
  assert.equal(calls[0].init.credentials, undefined);
});

test("a network failure falls back to the ordinary origin, same headers", async () => {
  const boom = new TypeError("connect ECONNREFUSED");
  const { calls, fetchImpl } = recorder([boom, { status: 200, ok: true, body: { cancel: async () => {} } }]);
  const reasons = [];
  const fetch = createBbrFetch({ origin: BBR, fetchImpl, pageOrigin: PAGE, onFallback: (r) => reasons.push(r) });
  const response = await fetch(FILE, { headers: { Range: "bytes=32-63" } });
  assert.equal(response.status, 200);
  assert.deepEqual(calls.map((c) => c.url), [`${BBR}${FILE}`, FILE]);
  assert.deepEqual(calls[1].init.headers, { Range: "bytes=32-63" });
  assert.equal(calls[1].init.credentials, undefined);
  assert.match(reasons[0], /^network:/);
});

test("421/502/503/504 fall back; 401/403/404 do not", async () => {
  for (const status of [421, 502, 503, 504]) {
    const { calls, fetchImpl } = recorder([{ status, ok: false, body: { cancel: async () => {} } }, { status: 200, ok: true, body: { cancel: async () => {} } }]);
    const fetch = createBbrFetch({ origin: BBR, fetchImpl, pageOrigin: PAGE });
    const response = await fetch(FILE);
    assert.equal(response.status, 200, `status ${status} should fall back`);
    assert.deepEqual(calls.map((c) => c.url), [`${BBR}${FILE}`, FILE]);
  }
  for (const status of [401, 403, 404, 416]) {
    const { calls, fetchImpl } = recorder([{ status, ok: false, body: { cancel: async () => {} } }]);
    const fetch = createBbrFetch({ origin: BBR, fetchImpl, pageOrigin: PAGE });
    const response = await fetch(FILE);
    assert.equal(response.status, status);
    assert.equal(calls.length, 1, `status ${status} must not fall back`);
  }
});

test("an abort is not swallowed by the fallback", async () => {
  const { calls, fetchImpl } = recorder([Object.assign(new Error("aborted"), { name: "AbortError" })]);
  const fetch = createBbrFetch({ origin: BBR, fetchImpl, pageOrigin: PAGE });
  await assert.rejects(() => fetch(FILE), /aborted/);
  assert.equal(calls.length, 1);
});

test("enable() patches fetch, is idempotent, and disable() restores it", async () => {
  const { calls, fetchImpl } = recorder();
  const original = globalThis.fetch;
  globalThis.fetch = fetchImpl;
  let disable = null;
  try {
    assert.equal(enabled(), false);
    disable = enable({ origin: BBR, pageOrigin: PAGE });
    assert.equal(enabled(), true);
    assert.notEqual(globalThis.fetch, fetchImpl);
    const again = enable({ origin: BBR, pageOrigin: PAGE });
    assert.equal(again, disable);
    await globalThis.fetch(FILE, { method: "GET" });
    assert.equal(calls[0].url, `${BBR}${FILE}`);
    disable();
    disable = null;
    assert.equal(enabled(), false);
    assert.equal(globalThis.fetch, fetchImpl);
  } finally {
    disable?.();
    globalThis.fetch = original;
  }
});

test("DOWNLOAD_PATH is the route the ingress serves", () => {
  assert.equal(DOWNLOAD_PATH, "/api/workspace/files/");
});
