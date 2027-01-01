/**
 * The optional speed origin of the files page's download button.
 *
 * Four things are pinned here: the administrator's value is read from the page
 * and nowhere else, and only another port of the page's own host is accepted;
 * only the download route is moved to that origin, with the same
 * Range/If-Range and credentials the standard origin gets; every `206` must
 * carry a strong ETag and a `Content-Range` that names exactly the bytes asked
 * for - without one, the file is taken in a single full response and a cut in
 * it is a refusal, never a splice of two versions; and a channel that cannot
 * answer - a 5xx, a dead hop, a body that stops halfway - leaves the standard
 * origin finishing the file, resuming from the last byte the disk took rather
 * than from the start of the range or of the file.
 *
 * The default - no tag in the page - is the ordinary download, byte for byte,
 * and is tested first so a regression in the mode cannot hide behind it.
 */

import { test } from "node:test";
import assert from "node:assert/strict";
import { installFakeDom } from "./fake_dom.mjs";

installFakeDom();
// The downloader reads the page's own origin to decide what it may move; a
// browser always has one, Node does not.
globalThis.location ??= { origin: "https://grid.test", search: "" };

const {
  DOWNLOAD_ORIGIN_META,
  DOWNLOAD_PATH,
  downloadOrigin,
  downloadUrlOnOrigin,
  hostnameOf,
  normalizeDownloadOrigin,
  sameHost,
} = await import("../apps/web_chat/js/files/download-origin.js");
const {
  ORIGIN_FALLBACK_STATUSES,
  contentRangeMatches,
  downloadFileResumable,
  strongEtag,
} = await import("../apps/web_chat/js/files/transfer.js");

const SPEED = "https://grid.test:18443";
const PAGE = "https://grid.test";
const FILE = "/api/workspace/files/projects/p/clip.mov?context=abc";

// -- fakes --------------------------------------------------------------------

/** A `Response` as the downloader reads one: status, headers, a body stream. */
function answer(status, body = null, headers = {}) {
  const lower = Object.fromEntries(Object.entries(headers).map(([k, v]) => [k.toLowerCase(), v]));
  return {
    status,
    ok: status >= 200 && status < 300,
    headers: { get: (name) => lower[String(name).toLowerCase()] ?? null },
    body,
    blob: async () => new Blob([]),
  };
}

/** A body that yields *chunks* and then, if *cut* is given, throws it. */
function stream(chunks, { cut = null } = {}) {
  let index = 0;
  return {
    cancelled: false,
    getReader() {
      const self = this;
      return {
        async read() {
          if (index < chunks.length) return { done: false, value: chunks[index++] };
          if (cut) {
            const error = cut;
            cut = null; // a cut body does not keep throwing once cancelled
            throw error;
          }
          return { done: true, value: undefined };
        },
        async cancel() {
          self.cancelled = true;
        },
      };
    },
  };
}

/** The disk the picker hands back: what was written, in order. */
function disk() {
  const written = [];
  const calls = { truncate: [], close: 0, abort: 0 };
  return {
    written,
    calls,
    writable: {
      async write(data) {
        written.push(data.byteLength);
      },
      async truncate(offset) {
        calls.truncate.push(offset);
        written.length = 0;
      },
      async close() {
        calls.close += 1;
      },
      async abort() {
        calls.abort += 1;
      },
    },
  };
}

/**
 * Replace fetch and the picker for one test. `plan(request)` gets
 * `{url, method, headers}` and returns a Response; every request is recorded.
 */
async function download({ plan, url = FILE, name = "clip.mov", origin = "", size = null, signal = null }) {
  const originalFetch = globalThis.fetch;
  const originalPicker = globalThis.showSaveFilePicker;
  const originalSetTimeout = globalThis.setTimeout;
  const requests = [];
  const target = disk();
  globalThis.showSaveFilePicker = async ({ suggestedName }) => ({
    name: suggestedName,
    createWritable: async () => target.writable,
  });
  globalThis.fetch = async (where, init = {}) => {
    const request = { url: String(where), method: init.method ?? "GET", headers: { ...(init.headers ?? {}) }, init };
    requests.push(request);
    return plan(request);
  };
  globalThis.setTimeout = (fn) => originalSetTimeout(fn, 0); // the retry's pause, shortened
  try {
    const result = await downloadFileResumable({ url, name, size, origin, signal });
    return { result, requests, ...target, error: null };
  } catch (error) {
    return { result: null, requests, ...target, error };
  } finally {
    globalThis.fetch = originalFetch;
    globalThis.setTimeout = originalSetTimeout;
    if (originalPicker) globalThis.showSaveFilePicker = originalPicker;
    else delete globalThis.showSaveFilePicker;
  }
}

const bytes = (count, byte = 7) => new Uint8Array(count).fill(byte);

// -- the administrator's value ------------------------------------------------

test("only a bare https origin is a speed origin", () => {
  assert.equal(normalizeDownloadOrigin("https://grid.test:18443"), "https://grid.test:18443");
  assert.equal(normalizeDownloadOrigin("https://grid.test"), "https://grid.test");
  assert.equal(normalizeDownloadOrigin("  https://grid.test:18443  "), "https://grid.test:18443");
  assert.equal(normalizeDownloadOrigin("HTTPS://GRID.TEST:18443"), "https://grid.test:18443");
  for (const bad of [
    "",
    null,
    undefined,
    "grid.test:18443",
    "http://grid.test:18443",
    "https://grid.test:18443/files",
    "https://grid.test:18443?context=x",
    "https://grid.test:18443#top",
    "https://user:pass@grid.test:18443",
  ]) {
    assert.equal(normalizeDownloadOrigin(bad), "", String(bad));
  }
});

test("the origin comes from the page's meta, never from anywhere else", () => {
  assert.equal(DOWNLOAD_ORIGIN_META, "grid-download-origin");
  const doc = (content) => ({
    querySelector: (selector) =>
      selector === `meta[name="${DOWNLOAD_ORIGIN_META}"]` ? { getAttribute: () => content } : null,
  });
  assert.equal(downloadOrigin(doc(SPEED)), SPEED);
  assert.equal(downloadOrigin(doc("http://grid.test:18443")), "");
  assert.equal(downloadOrigin(doc(null)), "");
  // the shipped page has no such tag, so the mode is off
  assert.equal(downloadOrigin(), "");
  assert.equal(downloadOrigin({ querySelector: () => null }), "");
});

test("only the download route, and only from our own origin, is moved", () => {
  assert.equal(DOWNLOAD_PATH, "/api/workspace/files/");
  assert.equal(downloadUrlOnOrigin(FILE, SPEED, PAGE), `${SPEED}${FILE}`);
  assert.equal(downloadUrlOnOrigin(FILE, `${SPEED}/`, PAGE), `${SPEED}${FILE}`);
  // nothing else is ours to redirect
  assert.equal(downloadUrlOnOrigin("/api/workspace/tree?path=x", SPEED, PAGE), "");
  assert.equal(downloadUrlOnOrigin("/api/workspace/files", SPEED, PAGE), "");
  assert.equal(downloadUrlOnOrigin("/api/workspace/files/../secret", SPEED, PAGE), "");
  assert.equal(downloadUrlOnOrigin(`https://elsewhere.test${FILE}`, SPEED, PAGE), "");
  assert.equal(downloadUrlOnOrigin(FILE, "", PAGE), "");
  assert.equal(downloadUrlOnOrigin(FILE, SPEED, SPEED), "");
});

// -- the ordinary download ----------------------------------------------------

test("with no origin configured every request stays on the page's own origin", async () => {
  const run = await download({
    plan: (request) =>
      request.method === "HEAD"
        ? answer(200, null, { "content-length": "8", etag: '"v1"' })
        : answer(206, stream([bytes(8)]), { "content-range": "bytes 0-7/8" }),
  });

  assert.equal(run.error, null);
  assert.deepEqual(run.written, [8]);
  assert.equal(run.calls.close, 1);
  assert.deepEqual(run.requests.map((r) => r.url), [FILE, FILE]);
  assert.equal(run.requests[0].init.credentials, "same-origin");
  assert.equal(run.requests[1].init.mode, undefined);
  assert.equal(run.requests[1].headers.Range, "bytes=0-7");
  assert.equal(run.requests[1].headers["If-Range"], '"v1"');
});

// -- the configured origin ----------------------------------------------------

test("the whole download takes the configured origin, cookie and validator included", async () => {
  const run = await download({
    origin: SPEED,
    plan: (request) =>
      request.method === "HEAD"
        ? answer(200, null, { "content-length": "8", etag: '"v1"' })
        : answer(206, stream([bytes(8)]), { "content-range": "bytes 0-7/8" }),
  });

  assert.equal(run.error, null);
  assert.deepEqual(run.written, [8]);
  assert.deepEqual(run.requests.map((r) => r.url), [`${SPEED}${FILE}`, `${SPEED}${FILE}`]);
  const range = run.requests[1];
  assert.equal(range.init.credentials, "include");
  assert.equal(range.init.mode, "cors");
  assert.equal(range.headers.Range, "bytes=0-7");
  assert.equal(range.headers["If-Range"], '"v1"', "the validator is what keeps two versions apart");
  assert.equal(run.calls.abort, 0);
});

test("a hop that cannot deliver hands the request to the standard origin and is left alone", async () => {
  const seen = [];
  const run = await download({
    origin: SPEED,
    plan: (request) => {
      seen.push(request.url);
      if (request.url.startsWith(SPEED)) {
        return request.method === "HEAD" ? answer(502) : answer(503);
      }
      return request.method === "HEAD"
        ? answer(200, null, { "content-length": "8", etag: '"v1"' })
        : answer(206, stream([bytes(8)]), { "content-range": "bytes 0-7/8" });
    },
  });

  assert.equal(run.error, null);
  assert.deepEqual(run.written, [8]);
  // The HEAD's 502 is the whole download's answer about the channel: the rest
  // of the file takes the standard origin rather than testing a dead hop again.
  assert.deepEqual(seen, [`${SPEED}${FILE}`, FILE, FILE]);
  assert.equal(run.requests.at(-1).init.credentials, "same-origin");
  for (const status of ORIGIN_FALLBACK_STATUSES) assert.equal(typeof status, "number");
});

test("the app's own refusal is not moved to the other origin", async () => {
  const run = await download({
    origin: SPEED,
    plan: (request) => (request.method === "HEAD" ? answer(200, null, { "content-length": "8" }) : answer(403)),
  });

  assert.ok(run.error, "a refused body never becomes a download");
  assert.match(run.error.message, /stopped at 0 B/);
  assert.equal(run.calls.abort, 1);
  assert.ok(
    run.requests.every((request) => request.url.startsWith(SPEED)),
    "403 is the app's answer about the file, the same on both origins",
  );
});

// -- a cut body ---------------------------------------------------------------

test("a body that stops halfway resumes at the last byte written, not at the range's start", async () => {
  let cutOnce = true;
  const run = await download({
    url: "/api/public/projects/t/files/clip.mov",
    plan: (request) => {
      if (request.method === "HEAD") return answer(200, null, { "content-length": "12", etag: '"v1"' });
      if (cutOnce) {
        cutOnce = false;
        return answer(206, stream([bytes(5)], { cut: new TypeError("network error") }), {
          "content-range": "bytes 0-11/12",
        });
      }
      return answer(206, stream([bytes(7)]), { "content-range": "bytes 5-11/12" });
    },
  });

  assert.equal(run.error, null);
  assert.deepEqual(run.written, [5, 7], "the bytes that arrived are kept, the rest follows");
  assert.equal(run.calls.truncate.length, 0, "nothing was thrown away");
  assert.equal(run.calls.close, 1);
  assert.equal(run.result.bytes, 12);
  const ranges = run.requests.filter((r) => r.method !== "HEAD").map((r) => r.headers.Range);
  assert.deepEqual(ranges, ["bytes=0-11", "bytes=5-11"]);
  assert.equal(run.requests.at(-1).headers["If-Range"], '"v1"');
});

test("a body cut on the speed origin finishes on the standard origin", async () => {
  let cutOnce = true;
  const run = await download({
    origin: SPEED,
    plan: (request) => {
      if (request.method === "HEAD") return answer(200, null, { "content-length": "12", etag: '"v1"' });
      if (request.url.startsWith(SPEED)) {
        assert.equal(cutOnce, true);
        cutOnce = false;
        return answer(206, stream([bytes(5)], { cut: new TypeError("network error") }), {
          "content-range": "bytes 0-11/12",
        });
      }
      return answer(206, stream([bytes(7)]), { "content-range": "bytes 5-11/12" });
    },
  });

  assert.equal(run.error, null);
  assert.deepEqual(run.written, [5, 7]);
  const last = run.requests.at(-1);
  assert.equal(last.url, FILE, "the standard origin, same route and query");
  assert.equal(last.headers.Range, "bytes=5-11");
  assert.equal(last.init.credentials, "same-origin");
});

test("a range that carries no byte is retried, and counting stops it looping for ever", async () => {
  const run = await download({
    plan: (request) =>
      request.method === "HEAD" ? answer(200, null, { "content-length": "8" }) : answer(206, stream([])),
  });

  assert.ok(run.error);
  assert.match(run.error.message, /stopped at 0 B/);
  assert.equal(run.requests.filter((r) => r.method !== "HEAD").length, 6, "MAX_ATTEMPTS asks, no more");
  assert.equal(run.calls.abort, 1);
});

test("a body that keeps cutting gives up and discards the partial file", async () => {
  const run = await download({
    plan: (request) =>
      request.method === "HEAD"
        ? answer(200, null, { "content-length": "12" })
        : answer(206, stream([], { cut: new TypeError("network error") })),
  });

  assert.ok(run.error);
  assert.match(run.error.message, /stopped at 0 B/);
  assert.equal(run.calls.abort, 1);
  assert.equal(run.calls.close, 0);
});

// -- the validator ------------------------------------------------------------

test("a file that changed under us restarts from zero and keeps the new bytes", async () => {
  let calls = 0;
  const run = await download({
    plan: (request) => {
      if (request.method === "HEAD") return answer(200, null, { "content-length": "8", etag: '"v1"' });
      calls += 1;
      // the first half arrives, then the link drops mid-range
      if (calls === 1) {
        return answer(206, stream([bytes(4)], { cut: new TypeError("network error") }), {
          "content-range": "bytes 0-7/8",
        });
      }
      // the file was replaced meanwhile: the stale validator makes the server
      // send it whole, and those bytes belong to another version
      return answer(200, stream([bytes(8, 9)]));
    },
  });

  assert.equal(run.error, null);
  assert.deepEqual(run.calls.truncate, [0], "the first half belongs to the old version and is dropped");
  assert.deepEqual(run.written, [8]);
  assert.equal(run.result.bytes, 8);
  assert.equal(run.requests.filter((r) => r.method !== "HEAD")[1].headers["If-Range"], '"v1"');
});

// -- the host the origin may be, and the validator that gates a range ---------

test("only another port of the page's own host is a speed origin", () => {
  assert.equal(sameHost(SPEED, PAGE), true);
  assert.equal(sameHost(SPEED, "https://grid.test:443"), true, "the port is what differs");
  assert.equal(sameHost("https://other.test:18443", PAGE), false);
  assert.equal(sameHost("https://cdn.grid.test:18443", PAGE), false, "a subdomain is another host");
  assert.equal(sameHost(SPEED, ""), false);
  assert.equal(sameHost(SPEED, "not a url"), false);
  assert.equal(hostnameOf("https://Grid.Test:18443"), "grid.test");
  // a tag naming another host is ignored outright, not "corrected"
  assert.equal(downloadUrlOnOrigin(FILE, "https://other.test:18443", PAGE), "");
  assert.equal(downloadUrlOnOrigin(FILE, "https://cdn.grid.test:18443", PAGE), "");
  // without a page origin nothing can be proven about the host
  assert.equal(downloadUrlOnOrigin(FILE, SPEED, ""), "");
  assert.equal(downloadUrlOnOrigin(FILE, "https://GRID.TEST:18443", PAGE), `${SPEED}${FILE}`);
});

test("a validator is strong only when it is a quoted entity tag", () => {
  assert.equal(strongEtag('"v1"'), '"v1"');
  assert.equal(strongEtag('  "v1"  '), '"v1"');
  assert.equal(strongEtag('W/"v1"'), "", "a weak tag is no If-Range validator");
  assert.equal(strongEtag("v1"), "", "an unquoted value is not an entity tag");
  assert.equal(strongEtag(""), "");
  assert.equal(strongEtag(null), "");
});

test("Content-Range must name exactly the asked bytes of the probed version", () => {
  const asked = { start: 0, end: 7, total: 8 };
  assert.equal(contentRangeMatches("bytes 0-7/8", asked), true);
  assert.equal(contentRangeMatches("BYTES 0-7/8", asked), true);
  assert.equal(contentRangeMatches("bytes 4-7/8", asked), false, "another offset");
  assert.equal(contentRangeMatches("bytes 0-6/8", asked), false, "short range");
  assert.equal(contentRangeMatches("bytes 0-7/9", asked), false, "another version");
  assert.equal(contentRangeMatches("bytes 0-7/*", asked), false, "the total must be known");
  assert.equal(contentRangeMatches(null, asked), false);
  assert.equal(contentRangeMatches("", asked), false);
  assert.equal(contentRangeMatches("bytes 0-7/8", { start: 0, end: 7, total: null }), false);
});

test("without a strong validator the file is one full response, not ranges", async () => {
  for (const tag of ['W/"v1"', "v1", null]) {
    const run = await download({
      origin: SPEED,
      plan: (request) =>
        request.method === "HEAD"
          ? answer(200, null, { "content-length": "8", ...(tag ? { etag: tag } : {}) })
          : answer(200, stream([bytes(8)])),
    });

    assert.equal(run.error, null, String(tag));
    assert.deepEqual(run.written, [8]);
    const gets = run.requests.filter((request) => request.method !== "HEAD");
    assert.equal(gets.length, 1, "one response carries the whole file");
    assert.equal(gets[0].headers.Range, undefined);
    assert.equal(gets[0].headers["If-Range"], undefined);
    assert.equal(gets[0].init.credentials, "include", "still the same channel and cookie");
  }
});

test("a size the page already knows is not a validator either", async () => {
  const run = await download({
    size: 8,
    plan: (request) =>
      request.method === "HEAD" ? answer(500) : answer(200, stream([bytes(8)])),
  });

  assert.equal(run.error, null);
  assert.deepEqual(run.written, [8]);
  const gets = run.requests.filter((request) => request.method !== "HEAD");
  assert.equal(gets.length, 1);
  assert.equal(gets[0].headers.Range, undefined, "no validator, no range");
});

test("a cut without a strong validator is a refusal, never a resume", async () => {
  const run = await download({
    plan: (request) =>
      request.method === "HEAD"
        ? answer(200, null, { "content-length": "12", etag: 'W/"v1"' })
        : answer(200, stream([bytes(5)], { cut: new TypeError("network error") })),
  });

  assert.ok(run.error);
  assert.match(run.error.message, /cannot be resumed safely without a strong ETag/);
  assert.equal(run.requests.filter((request) => request.method !== "HEAD").length, 1, "no second request");
  assert.equal(run.calls.abort, 1, "the partial file is discarded");
});

test("a 206 without the right Content-Range is never written", async () => {
  let calls = 0;
  const run = await download({
    plan: (request) => {
      if (request.method === "HEAD") return answer(200, null, { "content-length": "8", etag: '"v1"' });
      calls += 1;
      if (calls === 1) return answer(206, stream([bytes(6)]), { "content-range": "bytes 2-7/8" });
      if (calls === 2) return answer(206, stream([bytes(8)]), { "content-range": "bytes 0-7/9" });
      return answer(206, stream([bytes(8)]), { "content-range": "bytes 0-7/8" });
    },
  });

  assert.equal(run.error, null);
  assert.deepEqual(run.written, [8], "only the proven bytes reached the disk");
  assert.equal(run.calls.truncate.length, 0);
});

test("the fallback origin is held to the same Content-Range and validator", async () => {
  const run = await download({
    origin: SPEED,
    plan: (request) => {
      if (request.method === "HEAD") {
        return answer(200, null, { "content-length": "12", etag: '"v1"' });
      }
      if (request.url.startsWith(SPEED)) {
        return answer(206, stream([bytes(5)], { cut: new TypeError("network error") }), {
          "content-range": "bytes 0-11/12",
        });
      }
      // the ordinary origin answers from another offset: it cannot be written
      return answer(206, stream([bytes(7)]), { "content-range": "bytes 0-6/12" });
    },
  });

  assert.ok(run.error);
  assert.match(run.error.message, /stopped at 5 B/);
  assert.deepEqual(run.written, [5], "the wrong bytes never reached the disk");
  const standardGets = run.requests.filter(
    (request) => request.method !== "HEAD" && !request.url.startsWith(SPEED),
  );
  assert.ok(standardGets.length > 0);
  assert.equal(standardGets[0].headers.Range, "bytes=5-11", "the resume point is kept");
});

test("a segment carrying another strong ETag restarts the file on the new version", async () => {
  let calls = 0;
  let probes = 0;
  const run = await download({
    plan: (request) => {
      if (request.method === "HEAD") {
        probes += 1;
        return answer(200, null, { "content-length": "8", etag: probes === 1 ? '"v1"' : '"v2"' });
      }
      calls += 1;
      if (calls === 1) {
        return answer(206, stream([bytes(8, 9)]), { "content-range": "bytes 0-7/8", etag: '"v2"' });
      }
      return answer(206, stream([bytes(8, 9)]), { "content-range": "bytes 0-7/8", etag: '"v2"' });
    },
  });

  assert.equal(run.error, null);
  assert.deepEqual(run.calls.truncate, [0], "the bytes of v1 are dropped");
  assert.equal(probes, 2, "the identity is read again, not assumed");
  assert.deepEqual(run.written, [8]);
  assert.equal(run.requests.at(-1).headers["If-Range"], '"v2"');
});

test("a range body longer than the range is refused, not appended", async () => {
  const run = await download({
    plan: (request) =>
      request.method === "HEAD"
        ? answer(200, null, { "content-length": "8", etag: '"v1"' })
        : answer(206, stream([bytes(12)]), { "content-range": "bytes 0-7/8" }),
  });

  assert.ok(run.error);
  assert.match(run.error.message, /more bytes than the range it named/);
  assert.equal(run.calls.abort, 1, "the file is discarded, not left half wrong");
  assert.equal(run.calls.close, 0);
});

test("a download stopped on purpose cancels the body and discards the file", async () => {
  const stop = new AbortController();
  const body = stream([bytes(4)], { cut: null });
  const read = body.getReader().read; // keep the helper honest
  assert.equal(typeof read, "function");
  let first = true;
  const run = await download({
    signal: stop.signal,
    plan: (request) => {
      if (request.method === "HEAD") return answer(200, null, { "content-length": "8", etag: '"v1"' });
      first = false;
      return answer(206, {
        getReader: () => ({
          async read() {
            stop.abort();
            await Promise.resolve();
            const error = new Error("aborted");
            error.name = "AbortError";
            throw error;
          },
          async cancel() {},
        }),
      }, { "content-range": "bytes 0-7/8" });
    },
  });

  assert.equal(first, false);
  assert.ok(run.error);
  assert.equal(run.error.name, "AbortError");
  assert.equal(run.calls.abort, 1);
  assert.equal(run.calls.close, 0);
});
