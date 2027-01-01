import { test } from "node:test";
import assert from "node:assert/strict";
import { File as BufferFile } from "node:buffer";
import { installFakeDom } from "./fake_dom.mjs";

installFakeDom();

const {
  cancelChunkedUpload,
  CHUNKED_UPLOAD_THRESHOLD,
  DEFAULT_CHUNK_MB,
  REQUEST_TIMEOUT,
  RESPONSE_GRACE,
  STALL_TIMEOUT,
  downloadFileResumable,
  fileFingerprint,
  filePickerTypes,
  fnv1a,
  isLargeFile,
  meter,
  parseContentRange,
  sampleOffsets,
  supportsResumableDownload,
  transferProgress,
  uploadChunkedFile,
  withDir,
} = await import("../apps/web_chat/js/files/transfer.js");

const tick = () => new Promise((resolve) => setImmediate(resolve));

// -- fakes --------------------------------------------------------------------

/** A request the way the uploader uses one: PUT, response status, progress. */
class FakeRequest {
  constructor() {
    this.headers = {};
    this.upload = {
      listeners: [],
      addEventListener(type, handler) {
        if (type === "progress") this.listeners.push(handler);
      },
    };
    this.listeners = {};
    this.status = 200;
    this.responseText = "{}";
    FakeRequest.sent.push(this);
    this.number = FakeRequest.sent.length - 1;
  }

  open(method, url) {
    this.method = method;
    this.url = url;
  }

  setRequestHeader(key, value) {
    this.headers[key] = value;
  }

  addEventListener(type, handler) {
    (this.listeners[type] ??= []).push(handler);
  }

  send(body) {
    this.body = body;
    // How many requests existed when the first one was actually sent: with a
    // slow start that is one, however wide the upload will become.
    if (FakeRequest.firstSend == null) FakeRequest.firstSend = FakeRequest.sent.length;
    const size = Number(body?.size ?? body?.byteLength ?? 0) || 0;
    // The steps a socket reports through `upload.onprogress`: fractions of the
    // body, so a test can say how fast a chunk travels (or that it does not).
    const steps = [...FakeRequest.progressSteps];
    const stepOn = (step) => {
      if (step >= steps.length) {
        setTimeout(() => {
          if (this.aborted) return;
          if (this.number < FakeRequest.failFirst) this.status = 500;
          for (const handler of this.listeners.load ?? []) handler({});
        }, FakeRequest.loadDelay);
        return;
      }
      if (this.aborted) return;
      const loaded = Math.round(size * steps[step]);
      for (const handler of this.upload.listeners) handler({ loaded, total: size, lengthComputable: true });
      setTimeout(() => stepOn(step + 1), FakeRequest.progressDelay);
    };
    setTimeout(() => stepOn(0), 0);
  }

  abort() {
    this.aborted = true;
    for (const handler of this.listeners.abort ?? []) handler({});
  }
}
FakeRequest.sent = [];
FakeRequest.progressSteps = [];
FakeRequest.progressDelay = 0;
FakeRequest.loadDelay = 0;
FakeRequest.failFirst = 0;

const response = (status, payload, headers = {}) => ({
  ok: status >= 200 && status < 300,
  status,
  headers: { get: (name) => headers[String(name).toLowerCase()] ?? null },
  json: async () => payload,
});

function fakeUploadServer({ session, complete }) {
  const calls = [];
  globalThis.fetch = async (url, init = {}) => {
    calls.push({ url: String(url), method: init.method ?? "GET", headers: init.headers ?? {}, body: init.body });
    if (String(url).includes("/complete")) return response(200, complete);
    if ((init.method ?? "GET") === "POST") return response(201, session);
    return response(200, session);
  };
  return calls;
}

const sampleFile = () => new BufferFile([new Uint8Array(10)], "clip.mp4", { lastModified: 1700000000000 });

// -- the file's identity ------------------------------------------------------

test("a file is identified by its size, its time and three sampled blocks", async () => {
  const file = sampleFile();
  assert.deepEqual(sampleOffsets(10), [0]);
  assert.deepEqual(sampleOffsets(200 * 1024, 64 * 1024), [0, 100 * 1024, 136 * 1024]);
  assert.equal(fnv1a(new Uint8Array([1, 2, 3])), fnv1a(new Uint8Array([1, 2, 3])));
  assert.notEqual(fnv1a(new Uint8Array([1, 2, 3])), fnv1a(new Uint8Array([3, 2, 1])));

  const fingerprint = await fileFingerprint(file);
  assert.match(fingerprint, /^clip\.mp4\u000010\u00001700000000000\u0000(?:sha256|fnv1a):[0-9a-f]+$/);
  // The same file hashes the same way; a changed byte does not.
  assert.equal(fingerprint, await fileFingerprint(sampleFile()));
  const other = new BufferFile([new Uint8Array([9, 9, 9, 9, 9, 9, 9, 9, 9, 9])], "clip.mp4", { lastModified: 1700000000000 });
  assert.notEqual(fingerprint, await fileFingerprint(other));
});

test("the chunked path is chosen by size, not by screen", () => {
  assert.equal(CHUNKED_UPLOAD_THRESHOLD, 20 * 1024 * 1024);
  assert.equal(isLargeFile(19 * 1024 * 1024), false);
  assert.equal(isLargeFile(21 * 1024 * 1024), true);
  assert.equal(isLargeFile(20 * 1024 * 1024 * 1024), true);
});

// -- asking the server for a session -----------------------------------------

test("an upload continues from the server's own bitmap, never from the start", async () => {
  const originalFetch = globalThis.fetch;
  const originalXHR = globalThis.XMLHttpRequest;
  FakeRequest.sent = [];
  globalThis.XMLHttpRequest = FakeRequest;
  const calls = fakeUploadServer({
    session: { created: false, session_id: "s1", chunk_size: 4, total_chunks: 3, received_chunks: [0] },
    complete: { name: "clip.mp4", path: "uploads/clip.mp4", url: "/api/workspace/files/uploads/clip.mp4", bytes: 10 },
  });
  const progress = [];
  try {
    const saved = await uploadChunkedFile(sampleFile(), {
      sessionsUrl: "/api/workspace/uploads/sessions",
      dir: "uploads",
      headers: () => ({ "X-Test": "1" }),
      onProgress: (step) => progress.push(step),
    });
    assert.equal(saved.name, "clip.mp4");
    assert.deepEqual(calls.map((call) => call.method), ["POST", "POST"]);
    const opened = JSON.parse(calls[0].body);
    assert.equal(opened.filename, "clip.mp4");
    assert.equal(opened.size, 10);
    assert.equal(opened.dir, "uploads");
    assert.match(opened.fingerprint, /(sha256|fnv1a):/);

    // Chunk 0 was already there: only the two missing pieces travel.
    assert.deepEqual(FakeRequest.sent.map((request) => request.url), [
      "/api/workspace/uploads/sessions/s1/chunks/1?dir=uploads",
      "/api/workspace/uploads/sessions/s1/chunks/2?dir=uploads",
    ]);
    for (const request of FakeRequest.sent) {
      assert.equal(request.method, "PUT");
      assert.equal(request.headers["X-Test"], "1"); // asked again, not cached
    }
    assert.equal(FakeRequest.sent[0].body.size, 4);
    assert.equal(FakeRequest.sent[1].body.size, 2); // the last, short chunk

    const last = progress.at(-1);
    assert.equal(last.state, "done");
    assert.equal(last.percent, 100);
    assert.deepEqual(last.chunks, { done: 3, total: 3 });
  } finally {
    globalThis.fetch = originalFetch;
    globalThis.XMLHttpRequest = originalXHR;
  }
});

test("a transfer already stopped is never started", async () => {
  const controller = new AbortController();
  controller.abort();
  await assert.rejects(
    uploadChunkedFile(sampleFile(), { sessionsUrl: "/api/workspace/uploads/sessions", signal: controller.signal }),
    (error) => error.name === "AbortError",
  );
});

// -- progress while a chunk is still in the air ------------------------------

function uploadFixture(session, complete = { name: "clip.mp4", path: "u/clip.mp4", url: "/u/clip.mp4", bytes: 12 }) {
  FakeRequest.sent = [];
  FakeRequest.firstSend = null;
  FakeRequest.failFirst = 0;
  globalThis.XMLHttpRequest = FakeRequest;
  return fakeUploadServer({ session, complete });
}

test("the bar counts the bytes still in the air, so it moves before a chunk lands", async () => {
  const originalFetch = globalThis.fetch;
  const originalXHR = globalThis.XMLHttpRequest;
  FakeRequest.progressSteps = [0.25, 0.5, 0.75, 1];
  FakeRequest.progressDelay = 0;
  FakeRequest.loadDelay = 5;
  const calls = uploadFixture({ session_id: "s2", chunk_size: 4, total_chunks: 3, received_chunks: [] });
  const progress = [];
  try {
    // Twelve bytes in three chunks of four: nothing is rounded away, so the
    // arithmetic of "a chunk in the air" is what is measured here.
    const file = new BufferFile([new Uint8Array(12)], "clip.mp4", { lastModified: 1700000000000 });
    await uploadChunkedFile(file, {
      sessionsUrl: "/api/workspace/uploads/sessions",
      onProgress: (step) => progress.push(step),
    });

    // The size asked of a new session is the small one; the server may clamp it.
    assert.equal(JSON.parse(calls[0].body).chunk_size_mb, DEFAULT_CHUNK_MB);
    assert.equal(DEFAULT_CHUNK_MB, 4);

    // The first paint is zero, the next one is a quarter of the first chunk:
    // no chunk has landed yet, and the bar has already moved.
    assert.equal(progress[0].loaded, 0);
    const inTheAir = progress[1];
    assert.equal(inTheAir.state, "uploading");
    assert.equal(inTheAir.loaded, 1);
    assert.equal(inTheAir.percent, 8.3);
    assert.match(inTheAir.text, /^8\.3% · /);
    assert.deepEqual(inTheAir.chunks, { done: 0, total: 3 });

    const last = progress.at(-1);
    assert.equal(last.state, "done");
    assert.equal(last.percent, 100);
  } finally {
    FakeRequest.progressSteps = [];
    FakeRequest.loadDelay = 0;
    globalThis.fetch = originalFetch;
    globalThis.XMLHttpRequest = originalXHR;
  }
});

test("an upload starts with one chunk in flight and opens the rest after the first", async () => {
  const originalFetch = globalThis.fetch;
  const originalXHR = globalThis.XMLHttpRequest;
  FakeRequest.progressSteps = [1];
  FakeRequest.loadDelay = 5;
  uploadFixture({ session_id: "s3", chunk_size: 4, total_chunks: 3, received_chunks: [] });
  try {
    const file = new BufferFile([new Uint8Array(12)], "clip.mp4", { lastModified: 1700000000000 });
    await uploadChunkedFile(file, {
      sessionsUrl: "/api/workspace/uploads/sessions",
      parallel: 3,
      onProgress: () => {},
    });
    // Three workers were asked for, but the first request went out alone.
    assert.equal(FakeRequest.firstSend, 1);
    assert.equal(FakeRequest.sent.length, 3);
  } finally {
    FakeRequest.progressSteps = [];
    FakeRequest.loadDelay = 0;
    globalThis.fetch = originalFetch;
    globalThis.XMLHttpRequest = originalXHR;
  }
});

test("a chunk that keeps moving is never abandoned, however long it takes", async () => {
  const originalFetch = globalThis.fetch;
  const originalXHR = globalThis.XMLHttpRequest;
  // Sixty milliseconds in five steps, a stall timeout of forty: the whole chunk
  // outlives the timeout, but no single gap between its bytes does.
  FakeRequest.progressSteps = [0.2, 0.4, 0.6, 0.8, 1];
  FakeRequest.progressDelay = 12;
  FakeRequest.loadDelay = 0;
  uploadFixture({ session_id: "s4", chunk_size: 4, total_chunks: 1, received_chunks: [] });
  try {
    const file = new BufferFile([new Uint8Array(4)], "clip.mp4", { lastModified: 1700000000000 });
    const saved = await uploadChunkedFile(file, {
      sessionsUrl: "/api/workspace/uploads/sessions",
      stallMs: 40,
      retries: 1,
      onProgress: () => {},
    });
    assert.equal(saved.name, "clip.mp4");
    assert.equal(FakeRequest.sent.length, 1); // no retry: the chunk was never killed
  } finally {
    FakeRequest.progressSteps = [];
    FakeRequest.progressDelay = 0;
    globalThis.fetch = originalFetch;
    globalThis.XMLHttpRequest = originalXHR;
  }
});

test("the wait for the server's answer after the last byte is a grace, not a stall", async () => {
  const originalFetch = globalThis.fetch;
  const originalXHR = globalThis.XMLHttpRequest;
  // The whole body is with the socket at once and the answer takes far longer
  // than the stall timeout: the server is writing to disk then, and no upload
  // event can report it.
  FakeRequest.progressSteps = [1];
  FakeRequest.progressDelay = 0;
  FakeRequest.loadDelay = 90;
  uploadFixture({ session_id: "s5", chunk_size: 4, total_chunks: 1, received_chunks: [] });
  try {
    const file = new BufferFile([new Uint8Array(4)], "clip.mp4", { lastModified: 1700000000000 });
    await uploadChunkedFile(file, {
      sessionsUrl: "/api/workspace/uploads/sessions",
      stallMs: 30,
      graceMs: 400,
      retries: 1,
      onProgress: () => {},
    });
    assert.equal(FakeRequest.sent.length, 1);
    assert.ok(RESPONSE_GRACE > STALL_TIMEOUT / 3);
    assert.equal(STALL_TIMEOUT, 45000);
  } finally {
    FakeRequest.progressSteps = [];
    FakeRequest.loadDelay = 0;
    globalThis.fetch = originalFetch;
    globalThis.XMLHttpRequest = originalXHR;
  }
});

test("a pause for the network keeps its message until bytes move again", async () => {
  const originalFetch = globalThis.fetch;
  const originalXHR = globalThis.XMLHttpRequest;
  FakeRequest.progressSteps = [0.5, 1];
  FakeRequest.progressDelay = 0;
  FakeRequest.loadDelay = 0;
  uploadFixture({ session_id: "s6", chunk_size: 4, total_chunks: 1, received_chunks: [] });
  FakeRequest.failFirst = 1; // the first attempt of the first chunk is refused
  const progress = [];
  const statuses = [];
  try {
    const file = new BufferFile([new Uint8Array(4)], "clip.mp4", { lastModified: 1700000000000 });
    await uploadChunkedFile(file, {
      sessionsUrl: "/api/workspace/uploads/sessions",
      retries: 3,
      onProgress: (step) => progress.push(step),
      onStatus: (message) => statuses.push(message),
    });
    assert.ok(statuses.some((message) => /continuing from .* sent/.test(message)));

    // Nothing is painted as "uploading" at the old figure when the gate opens:
    // the reason for the pause stays the line the view shows, until a byte
    // actually moves.
    const paused = progress.map((step) => step.state).lastIndexOf("waiting");
    assert.ok(paused >= 0);
    const after = progress[paused + 1];
    assert.equal(after.state, "uploading");
    assert.ok(after.loaded > progress[paused].loaded);
  } finally {
    FakeRequest.progressSteps = [];
    FakeRequest.failFirst = 0;
    globalThis.fetch = originalFetch;
    globalThis.XMLHttpRequest = originalXHR;
  }
});

test("a resync keeps the bytes of a chunk that is still in the air", async () => {
  const originalFetch = globalThis.fetch;
  const originalXHR = globalThis.XMLHttpRequest;
  const session = { session_id: "s7", chunk_size: 4, total_chunks: 3, received_chunks: [] };
  uploadFixture(session);
  FakeRequest.progressSteps = [0.5, 1];
  FakeRequest.progressDelay = 0;
  FakeRequest.loadDelay = 0;

  // One chunk is refused and its retry asks the server what it has while the
  // third chunk is still travelling: the bytes already on the wire for that
  // third chunk must survive the resync, or the bar and the speed step back.
  class VariedRequest extends FakeRequest {
    send(body) {
      const index = Number(/\/chunks\/(\d+)/.exec(String(this.url))?.[1]);
      if (index === 2) {
        // Half of this chunk is with the socket before the resync happens.
        const size = Number(body.size);
        const report = (fraction) => {
          for (const handler of this.upload.listeners) {
            handler({ loaded: Math.round(size * fraction), total: size, lengthComputable: true });
          }
        };
        report(0.5);
        setTimeout(() => {
          report(1);
          session.received_chunks = [...new Set([...session.received_chunks, index])];
          for (const handler of this.listeners.load ?? []) handler({});
        }, 120);
        return;
      }
      if (index === 1 && !VariedRequest.failed) {
        VariedRequest.failed = true;
        setTimeout(() => {
          for (const handler of this.listeners.error ?? []) handler({});
        }, 0);
        return;
      }
      const load = this.listeners.load ?? [];
      this.listeners.load = load.map((handler) => (event) => {
        session.received_chunks = [...new Set([...session.received_chunks, index])];
        handler(event);
      });
      super.send(body);
    }
  }
  globalThis.XMLHttpRequest = VariedRequest;
  const progress = [];
  try {
    const file = new BufferFile([new Uint8Array(12)], "clip.mp4", { lastModified: 1700000000000 });
    await uploadChunkedFile(file, {
      sessionsUrl: "/api/workspace/uploads/sessions",
      parallel: 3,
      retries: 3,
      onProgress: (step) => progress.push(step),
    });

    // The server's bitmap alone holds four bytes (chunk 0); the pause after the
    // resync paints those four plus the two the third chunk has in the air.
    const waiting = progress.find((step) => step.state === "waiting");
    assert.ok(waiting, "the upload said it was waiting for the network");
    assert.ok(waiting.loaded >= 6, `the in-flight chunk kept its bytes (${waiting.loaded})`);

    const last = progress.at(-1);
    assert.equal(last.state, "done");
    assert.equal(last.percent, 100);
  } finally {
    FakeRequest.progressSteps = [];
    FakeRequest.failFirst = 0;
    VariedRequest.failed = false;
    globalThis.fetch = originalFetch;
    globalThis.XMLHttpRequest = originalXHR;
  }
});

// -- the first chunk's body is taken, and the server falls silent -----------------

/** A PUT whose body the socket takes whole, and which is then refused; a status
 *  GET that is never answered (the fetch ignores its signal, as a stuck proxy
 *  would). */
function silentServer() {
  const session = { session_id: "s8", chunk_size: 4, total_chunks: 3, received_chunks: [] };
  FakeRequest.sent = [];
  globalThis.XMLHttpRequest = FakeRequest;
  FakeRequest.progressSteps = [1];
  FakeRequest.loadDelay = 0;
  FakeRequest.failFirst = 99; // every PUT is refused with a 500
  const calls = [];
  globalThis.fetch = (url, init = {}) => {
    calls.push({ url: String(url), method: init.method ?? "GET" });
    if (String(url).includes("/complete")) return Promise.resolve(response(200, {}));
    if ((init.method ?? "GET") === "POST") return Promise.resolve(response(201, session));
    return new Promise(() => {}); // never answered, whatever the signal says
  };
  return calls;
}

test("a server that never answers the status request cannot freeze the upload", async () => {
  const originalFetch = globalThis.fetch;
  const originalXHR = globalThis.XMLHttpRequest;
  const calls = silentServer();
  const progress = [];
  const statuses = [];
  const originalSetTimeout = globalThis.setTimeout;
  globalThis.setTimeout = (fn, ms, ...rest) => originalSetTimeout(fn, Math.min(ms, 50), ...rest); // the backoff, shortened
  try {
    const file = new BufferFile([new Uint8Array(12)], "clip.mp4", { lastModified: 1700000000000 });
    const outcome = await Promise.race([
      uploadChunkedFile(file, {
        sessionsUrl: "/api/workspace/uploads/sessions",
        retries: 2,
        requestTimeoutMs: 50,
        onProgress: (step) => progress.push(step),
        onStatus: (message) => statuses.push(message),
      }).then(
        () => "done",
        (error) => `failed: ${error.message}`,
      ),
      new Promise((resolve) => originalSetTimeout(() => resolve("hung"), 5000)),
    ]);
    // The status request has a deadline, so the pause for the network ends in
    // an error the view can show - the upload does not wait forever.
    assert.match(outcome, /^failed: .*could not be resumed/);
    assert.ok(calls.filter((call) => call.method === "GET").length >= 2, "the status was asked for again");

    // The reason for the pause is on the screen before the server is asked
    // anything: the last thing painted before it is the chunk's full body.
    const dropped = statuses.findIndex((message) => /connection dropped.*checking with the server/.test(message));
    assert.ok(dropped >= 0, `statuses: ${statuses.join(" | ")}`);
    assert.ok(statuses.slice(0, dropped).every((message) => !/continuing/.test(message)));
    const last = progress.at(-1);
    assert.equal(last.state, "waiting");
  } finally {
    globalThis.setTimeout = originalSetTimeout;
    FakeRequest.progressSteps = [];
    FakeRequest.failFirst = 0;
    globalThis.fetch = originalFetch;
    globalThis.XMLHttpRequest = originalXHR;
  }
});

test("a first chunk that gives up stops the others: nothing travels after the failure", async () => {
  const originalFetch = globalThis.fetch;
  const originalXHR = globalThis.XMLHttpRequest;
  silentServer();
  try {
    const file = new BufferFile([new Uint8Array(12)], "clip.mp4", { lastModified: 1700000000000 });
    await assert.rejects(
      uploadChunkedFile(file, {
        sessionsUrl: "/api/workspace/uploads/sessions",
        parallel: 3,
        retries: 1,
        requestTimeoutMs: 50,
      }),
      /could not be sent/,
    );
    // With the first chunk never landing, the slow start kept the other two
    // workers waiting; released by the failure they send nothing.
    await new Promise((resolve) => setTimeout(resolve, 20));
    assert.equal(FakeRequest.sent.length, 1);
  } finally {
    FakeRequest.progressSteps = [];
    FakeRequest.failFirst = 0;
    globalThis.fetch = originalFetch;
    globalThis.XMLHttpRequest = originalXHR;
  }
});

test("a chunk the socket took whole and the server never answered is reported as that, not as abandoned", async () => {
  const originalFetch = globalThis.fetch;
  const originalXHR = globalThis.XMLHttpRequest;
  // The whole body is with the socket in the first event (as a large kernel
  // buffer takes a 4 MiB chunk at once) and the answer never comes: this is
  // the picture of the upload that stopped at 0.1%.
  FakeRequest.progressSteps = [1];
  FakeRequest.progressDelay = 0;
  FakeRequest.loadDelay = 5000;
  uploadFixture({ session_id: "s9", chunk_size: 4, total_chunks: 1, received_chunks: [] });
  const statuses = [];
  try {
    const file = new BufferFile([new Uint8Array(4)], "clip.mp4", { lastModified: 1700000000000 });
    await assert.rejects(
      uploadChunkedFile(file, {
        sessionsUrl: "/api/workspace/uploads/sessions",
        stallMs: 200,
        graceMs: 40,
        retries: 2,
        requestTimeoutMs: 500,
        onStatus: (message) => statuses.push(message),
      }),
      (error) => {
        assert.match(error.message, /Chunk 1 of 1 could not be sent: The server did not answer for 0 s after the chunk's last byte/);
        assert.doesNotMatch(error.message, /abandoned|No movement/);
        return true;
      },
    );
    // The stall timeout was not what ended the chunk: the grace was.
    assert.equal(FakeRequest.sent.length, 2);
    assert.ok(statuses.some((message) => /did not answer.* at 0% - checking with the server/.test(message)));
    assert.ok(statuses.every((message) => !/connection dropped/i.test(message)));
  } finally {
    FakeRequest.progressSteps = [];
    FakeRequest.loadDelay = 0;
    globalThis.fetch = originalFetch;
    globalThis.XMLHttpRequest = originalXHR;
  }
});

test("a JSON request's deadline is released with the request, so nothing keeps the page waiting", async () => {
  const originalFetch = globalThis.fetch;
  const originalXHR = globalThis.XMLHttpRequest;
  const originalSetTimeout = globalThis.setTimeout;
  const originalClearTimeout = globalThis.clearTimeout;
  // Every timer of the request deadline (REQUEST_TIMEOUT), and whether each
  // was cleared once the request was answered.
  const armed = new Set();
  const released = new Set();
  globalThis.setTimeout = (fn, ms, ...rest) => {
    const id = originalSetTimeout(fn, ms, ...rest);
    if (ms === REQUEST_TIMEOUT) armed.add(id);
    return id;
  };
  globalThis.clearTimeout = (id, ...rest) => {
    released.add(id);
    return originalClearTimeout(id, ...rest);
  };
  uploadFixture({ session_id: "s10", chunk_size: 4, total_chunks: 1, received_chunks: [] });
  try {
    const file = new BufferFile([new Uint8Array(4)], "clip.mp4", { lastModified: 1700000000000 });
    await uploadChunkedFile(file, { sessionsUrl: "/api/workspace/uploads/sessions" });
    const left = [...armed].filter((id) => !released.has(id));
    assert.ok(armed.size >= 3, `the session, the status and the publish each arm a deadline (${armed.size})`);
    assert.deepEqual(left, [], "every deadline timer was cleared once its request was answered");
  } finally {
    globalThis.setTimeout = originalSetTimeout;
    globalThis.clearTimeout = originalClearTimeout;
    globalThis.fetch = originalFetch;
    globalThis.XMLHttpRequest = originalXHR;
  }
});

test("a download without the File System Access API falls back to the browser's own", async () => {
  const original = globalThis.showSaveFilePicker;
  delete globalThis.showSaveFilePicker;
  try {
    assert.equal(supportsResumableDownload(), false);
    const answer = await downloadFileResumable({ url: "/api/workspace/files/clip.mp4", name: "clip.mp4" });
    assert.equal(answer.fallback, true);
    assert.equal(answer.name, "clip.mp4");
  } finally {
    if (original) globalThis.showSaveFilePicker = original;
  }
});

test("a download writes ranges straight to the disk and retries a cut one", async () => {
  const originalFetch = globalThis.fetch;
  const originalPicker = globalThis.showSaveFilePicker;
  const written = [];
  const writable = {
    closed: false,
    async write(data) {
      written.push(data.byteLength);
    },
    async close() {
      this.closed = true;
    },
    async abort() {},
    async truncate() {},
  };
  globalThis.showSaveFilePicker = async ({ suggestedName }) => ({
    name: suggestedName,
    createWritable: async () => writable,
  });

  let rangeTries = 0;
  const seen = [];
  globalThis.fetch = async (url, init = {}) => {
    const headers = init.headers ?? {};
    if (init.method === "HEAD") return response(200, null, { "content-length": "8", etag: '"v1"' });
    seen.push(headers);
    rangeTries += 1;
    if (rangeTries === 1) throw new Error("The connection dropped");
    let sent = false;
    return {
      ...response(206, null, { "content-range": "bytes 0-7/8" }),
      body: {
        getReader: () => ({
          read: async () => {
            if (sent) return { done: true, value: undefined };
            sent = true;
            return { done: false, value: new Uint8Array([1, 2, 3, 4, 5, 6, 7, 8]) };
          },
        }),
      },
    };
  };
  const originalSetTimeout = globalThis.setTimeout;
  globalThis.setTimeout = (fn) => originalSetTimeout(fn, 0); // the retry's pause, shortened
  try {
    const answer = await downloadFileResumable({ url: "/api/public/projects/t/files/clip.mp4", name: "clip.mp4" });
    assert.equal(answer.saved, true);
    assert.equal(writable.closed, true);
    assert.deepEqual(written, [8]);
    assert.equal(seen.length, 2); // the cut range was asked for again
    assert.equal(seen[0].Range, "bytes=0-7");
    assert.equal(seen[0]["If-Range"], '"v1"');
  } finally {
    globalThis.fetch = originalFetch;
    globalThis.setTimeout = originalSetTimeout;
    if (originalPicker) globalThis.showSaveFilePicker = originalPicker;
    else delete globalThis.showSaveFilePicker;
  }
});

// -- the numbers a view shows -------------------------------------------------

test("progress says what a view asks: how much, how fast, how long", () => {
  const progress = transferProgress({
    loaded: 512 * 1024 * 1024,
    total: 2 * 1024 * 1024 * 1024,
    startedAt: 1000,
    now: 9000,
    sample: { rate: 64 * 1024 * 1024 },
  });
  assert.equal(progress.percent, 25);
  assert.equal(progress.speed, "64.0 MB/s");
  assert.equal(progress.eta, "24s");
  assert.match(progress.text, /25% · 64\.0 MB\/s · 512 MB of 2\.0 GB/);

  const speedometer = meter();
  speedometer.reset(0);
  assert.equal(speedometer.measure(0, 0).rate, 0);
  assert.ok(speedometer.measure(2 * 1024 * 1024, 1000).rate > 0);
  assert.equal(transferProgress({ loaded: 0, total: 0 }).percent, 0);
});

test("small parsing helpers: ranges, folder queries and the picker's types", () => {
  assert.deepEqual(parseContentRange("bytes 0-33554431/21474836480"), {
    start: 0,
    end: 33554431,
    total: 21474836480,
  });
  assert.equal(parseContentRange("no range here"), null);
  assert.equal(withDir("/api/x/sessions", "reports/q1"), "/api/x/sessions?dir=reports%2Fq1");
  assert.equal(withDir("/api/x/sessions", ""), "/api/x/sessions?dir=");
  assert.equal(withDir("/api/x/sessions", null), "/api/x/sessions");
  assert.deepEqual(filePickerTypes("clip.mp4"), [
    { description: "MP4 file", accept: { "application/octet-stream": [".mp4"] } },
  ]);
  assert.deepEqual(filePickerTypes("no-extension"), []);
});

// -- the sessions URL with a query (the chat's ?context=…) ------------------

/** Every request of an upload whose sessions URL already carries a query:
 *  the session id must land in the path and the query must survive. */
function sessionRequests(sessionsUrl) {
  return fakeUploadServer({
    session: { created: true, session_id: "s/1", chunk_size: 4, total_chunks: 3, received_chunks: [0] },
    complete: { name: "clip.mp4", path: "u/clip.mp4", url: "/u/clip.mp4", bytes: 10 },
  });
}

const CONTEXTED = "/api/workspace/uploads/sessions?context=ctx-c7d06027";

test("a session id goes into the path of a sessions URL that carries ?context, not into the query", async () => {
  const originalFetch = globalThis.fetch;
  const originalXHR = globalThis.XMLHttpRequest;
  const calls = sessionRequests(CONTEXTED);
  try {
    globalThis.XMLHttpRequest = FakeRequest;
    await uploadChunkedFile(sampleFile(), { sessionsUrl: CONTEXTED, dir: "project" });
    await cancelChunkedUpload({ sessionsUrl: CONTEXTED, sessionId: "s/1", dir: "project" });
    const urls = calls.map((call) => `${call.method} ${call.url}`);
    const chunks = FakeRequest.sent.splice(0).map((request) => request.url);
    assert.ok(chunks.includes(`/api/workspace/uploads/sessions/s%2F1/chunks/1?context=ctx-c7d06027&dir=project`), chunks.join("\n"));
    urls.push(...chunks);
    assert.ok(urls.includes(`POST /api/workspace/uploads/sessions?context=ctx-c7d06027&dir=project`));
    assert.ok(urls.includes(`POST /api/workspace/uploads/sessions/s%2F1/complete?context=ctx-c7d06027&dir=project`));
    assert.ok(urls.includes(`DELETE /api/workspace/uploads/sessions/s%2F1?context=ctx-c7d06027&dir=project`));
    for (const url of urls) {
      // (a status poll of an earlier test's session "s10" may land here late)
      if (url.includes("/s10/")) continue;
      const parsed = new URL(url.slice(url.indexOf(" ") + 1), "http://grid.invalid");
      assert.equal(parsed.searchParams.get("context"), "ctx-c7d06027", url);
      assert.equal(parsed.searchParams.get("dir"), "project");
      if (parsed.pathname.includes("/s%2F1")) assert.match(parsed.pathname, /^\/api\/workspace\/uploads\/sessions\/s%2F1(\/(chunks\/\d|complete))?$/);
    }
  } finally {
    globalThis.fetch = originalFetch;
    globalThis.XMLHttpRequest = originalXHR;
  }
});

test("a session id goes into the path of a sessions URL with no query and no dir (the public share; no ?dir is added by an empty dir)", async () => {
  const originalFetch = globalThis.fetch;
  const originalXHR = globalThis.XMLHttpRequest;
  const base = "/api/public/projects/t0k/uploads/sessions";
  const calls = sessionRequests(base);
  try {
    globalThis.XMLHttpRequest = FakeRequest;
    await uploadChunkedFile(sampleFile(), { sessionsUrl: base, dir: "" });
    const urls = calls.map((call) => call.url);
    urls.push(...FakeRequest.sent.splice(0).map((request) => request.url));
    assert.ok(urls.includes(`${base}/s%2F1/chunks/1`), urls.join("\n"));
    assert.ok(urls.includes(`${base}/s%2F1/complete`), urls.join("\n"));
    assert.ok(urls.every((url) => !url.includes("?")), urls.join("\n"));
  } finally {
    globalThis.fetch = originalFetch;
    globalThis.XMLHttpRequest = originalXHR;
  }
});
