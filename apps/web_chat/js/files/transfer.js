/**
 * Moving very large files in and out of the browser without starting over.
 *
 * A multi-gigabyte file cannot be a single `POST`: the body would have to
 * arrive whole, and a connection that drops at 97% would throw the transfer
 * away. So both directions are cut into pieces that each stand alone:
 *
 * - **Upload** (`uploadChunkedFile`) sends a file in chunks of the size the
 *   server chose for the session (4 MiB by default, `web_chat/chunked_uploads.py`),
 *   one at a time at first and three once the first has landed, and each chunk
 *   is written at its own offset - sending it twice writes the same bytes, which
 *   is what makes a retry safe. Every byte the socket takes counts as movement,
 *   so the progress bar, the speed and the time left move from the first second
 *   rather than at the end of a chunk; a chunk that moves no byte for
 *   forty-five seconds is abandoned and asked for again, and the pause after
 *   its last byte (the server writing it and answering) gets a grace of its own
 *   so a live chunk on a slow mobile link is not killed on the finish line. A
 *   connection that goes away pauses the whole upload and resumes it from the
 *   server's own bitmap of what it has, never from the beginning.
 * - **Download** (`downloadFileResumable`) writes straight to the disk the
 *   person picked (File System Access API), asking for 32 MiB ranges at a time:
 *   the file never has to fit in memory, and a cut range is simply asked for
 *   again from where it stopped - also when the body of a range stops halfway,
 *   which resumes at the last byte actually written, not at the range's start.
 *   A range is only used with a **strong** ETag and a known length: every `206`
 *   must then name exactly the bytes asked for, of exactly that version, or it
 *   is not written. Without a strong validator the file is taken in one full
 *   response instead, and a cut in it is a controlled refusal - two versions of
 *   the same name are never glued into one file. A browser without the API
 *   falls back to the ordinary download, which is what it has always done.
 *
 * The file's identity is its **fingerprint**: its name, size, modification time
 * and a hash of 64 KiB sampled from its beginning, middle and end. Two tabs, a
 * reload and a new network address all arrive at the same session; a file that
 * only shares a name with another does not. Hashing uses `crypto.subtle` when the
 * page is secure, and a plain FNV-1a over the same samples when it is not (a
 * LAN address without TLS has no `crypto.subtle` at all).
 */

import { formatBytes, formatEta, formatRate } from "../lib/bytes.js";
import { downloadUrlOnOrigin } from "./download-origin.js";

/** Above this size the files page uploads in chunks rather than one POST. */
export const CHUNKED_UPLOAD_THRESHOLD = 20 * 1024 * 1024;

/** How much of each end of a file is hashed to identify it. */
export const FINGERPRINT_SAMPLE = 64 * 1024;

/** One download range; small enough that a retry costs seconds, not minutes. */
export const DOWNLOAD_SEGMENT = 32 * 1024 * 1024;

/** A chunk that has not moved a byte for this long is abandoned and retried.
 *  A mobile link can hold a socket for a long time while it negotiates a new
 *  radio bearer; fifteen seconds called that a dead transfer. */
export const STALL_TIMEOUT = 45000;

/** How long the answer may take after the last byte of a chunk is with the
 *  socket: the server is writing it to disk then, and no upload event says so. */
export const RESPONSE_GRACE = 20000;

/** How long one JSON request of an upload (the session, its status, the
 *  final publish) may take before it is dropped and tried again. `fetch` has no
 *  deadline of its own: a proxy or a busy server that holds the request open
 *  would otherwise park the whole upload - and the screen - forever. */
export const REQUEST_TIMEOUT = 20000;

/** How long an upload whose browser says it is offline waits for the browser
 *  to change its mind before it asks the server anyway. `navigator.onLine`
 *  is wrong about a network that reaches this server but not the internet. */
export const OFFLINE_GRACE = 60000;

/** The chunk size an upload asks the server for, unless it already has a
 *  session - that one keeps the size it was opened with. */
export const DEFAULT_CHUNK_MB = 4;

/** The shortest gap between two paints of in-flight progress (milliseconds):
 *  a socket reports every few kilobytes and the view needs a smooth line,
 *  not sixty of them a second. */
export const PAINT_INTERVAL = 120;

/** How many chunks of one upload travel at once. */
export const PARALLEL_CHUNKS = 3;

/** How many times one chunk or one range is tried before the transfer gives up. */
export const MAX_ATTEMPTS = 6;

/** Answers of the optional speed origin that mean "this hop could not deliver
 *  it", not "refused": the same request then goes to the standard origin. A
 *  401/403/404 is the app's own answer about the file, the same there, so it
 *  is never moved. */
export const ORIGIN_FALLBACK_STATUSES = [421, 502, 503, 504];

/** Bytes written or read that make an upload or a download worth chunking. */
export function isLargeFile(size) {
  return Number(size) > CHUNKED_UPLOAD_THRESHOLD;
}

// -- the fingerprint of a file ------------------------------------------------

/**
 * Where the samples of a file are taken: the first block, the last one, and one
 * in the middle. A file short enough to be covered by fewer is sampled once.
 */
export function sampleOffsets(size, sample = FINGERPRINT_SAMPLE) {
  const total = Math.max(0, Number(size) || 0);
  if (total <= sample) return [0];
  if (total <= sample * 3) return [0, total - sample];
  return [0, Math.floor(total / 2), total - sample];
}

/** FNV-1a over bytes, in hex: the hash a page without `crypto.subtle` can make. */
export function fnv1a(bytes) {
  let hash = 2166136261;
  for (let index = 0; index < bytes.length; index += 1) {
    hash ^= bytes[index];
    hash = Math.imul(hash, 16777619) >>> 0;
  }
  return hash.toString(16).padStart(8, "0");
}

const bytesOf = (text) => new TextEncoder().encode(String(text));

/** The same identity for the same file, on any machine and any connection. */
export async function fileFingerprint(file) {
  const size = Number(file?.size) || 0;
  const name = String(file?.name ?? "");
  const modified = Number(file?.lastModified) || 0;
  const blocks = [];
  for (const offset of sampleOffsets(size)) {
    const end = Math.min(size, offset + FINGERPRINT_SAMPLE);
    const part = file.slice(offset, end);
    blocks.push(new Uint8Array(await part.arrayBuffer()));
  }
  const joined = new Uint8Array(blocks.reduce((sum, block) => sum + block.length, 0));
  let at = 0;
  for (const block of blocks) {
    joined.set(block, at);
    at += block.length;
  }
  const material = `${name}\u0000${size}\u0000${modified}\u0000`;
  const subtle = globalThis.crypto?.subtle;
  if (subtle) {
    try {
      const digest = await subtle.digest("SHA-256", joined);
      const hex = [...new Uint8Array(digest)].map((byte) => byte.toString(16).padStart(2, "0")).join("");
      return `${material}sha256:${hex}`;
    } catch {
      /* an insecure context, or a digest the browser refuses: the simple hash */
    }
  }
  return `${material}fnv1a:${fnv1a(joined)}`;
}

// -- small shared helpers -----------------------------------------------------

function abortError(message = "The transfer was stopped.") {
  const error = new Error(message);
  error.name = "AbortError";
  return error;
}

const isAbort = (error) => error?.name === "AbortError";

function throwIfAborted(signal) {
  if (signal?.aborted) throw abortError();
}

const sleep = (ms) => new Promise((resolve) => globalThis.setTimeout?.(resolve, ms));

const isOnline = () => globalThis.navigator?.onLine !== false;

/** Resolve once the browser says it has a connection again, at once when it
 *  already does, and no later than *limitMs* whatever the browser says: the
 *  caller then asks the server, which is the only authority that counts. */
function whenOnline(signal, limitMs = OFFLINE_GRACE) {
  if (isOnline()) return Promise.resolve();
  return new Promise((resolve, reject) => {
    let timer = null;
    const done = () => {
      globalThis.clearTimeout?.(timer);
      globalThis.removeEventListener?.("online", done);
      signal?.removeEventListener?.("abort", cancel);
      resolve();
    };
    const cancel = () => {
      globalThis.clearTimeout?.(timer);
      globalThis.removeEventListener?.("online", done);
      reject(abortError());
    };
    const tick = () => {
      if (isOnline()) return done();
      if (Date.now() - started >= limitMs) return done();
      timer = globalThis.setTimeout?.(tick, 1000);
    };
    const started = Date.now();
    signal?.addEventListener?.("abort", cancel, { once: true });
    globalThis.addEventListener?.("online", done, { once: true });
    timer = globalThis.setTimeout?.(tick, 1000);
  });
}

/** The headers of a request, from an object or from a function (a guest token
 * that may be replaced by a re-join while a large upload runs). */
export function resolveHeaders(headers) {
  const value = typeof headers === "function" ? headers() : headers;
  return { ...(value ?? {}) };
}

/** *url* with the upload's folder as a query, keeping what it already has. */
export function withDir(url, dir) {
  if (dir === undefined || dir === null) return String(url);
  try {
    const target = new URL(String(url), "http://grid.invalid");
    target.searchParams.set("dir", String(dir));
    return `${target.pathname}${target.search}`;
  } catch {
    return String(url);
  }
}

/**
 * An endpoint of one upload session: *suffix* is "" (the session itself),
 * "/chunks/{index}" or "/complete". The session id goes into the path of the
 * sessions URL; the query the URL already has (a chat's `?context=…`) stays,
 * as does the `dir` set on top of it.
 */
export function sessionUrl(sessionsUrl, sessionId, suffix = "", dir) {
  const base = String(sessionsUrl);
  const cut = base.search(/[?#]/);
  const path = cut === -1 ? base : base.slice(0, cut);
  const query = cut === -1 || base[cut] === "#" ? "" : base.slice(cut);
  return withDir(`${path}/${encodeURIComponent(sessionId)}${suffix}${query}`, dir);
}

/** How a transfer describes itself to the view: one shape for both directions. */
export function transferProgress({
  loaded = 0,
  total = 0,
  state = "running",
  startedAt = Date.now(),
  now = Date.now(),
  sample = null,
} = {}) {
  const percent = total > 0 ? Math.min(100, Math.round((loaded / total) * 1000) / 10) : 0;
  const elapsed = Math.max(0, (now - startedAt) / 1000);
  const bytes = Number(loaded) || 0;
  const rate = sample && sample.rate > 0 ? sample.rate : elapsed > 0 ? bytes / elapsed : 0;
  const remaining = Math.max(0, (Number(total) || 0) - bytes);
  // Tenths of a percent: on a 3.3 GB file one whole percent is 33 MB, so a
  // whole-number bar sits still for minutes on a phone.
  const shownPercent = Number.isInteger(percent) ? String(percent) : percent.toFixed(1);
  return {
    state,
    loaded: bytes,
    total: Number(total) || 0,
    percent,
    bytesPerSecond: rate,
    etaSeconds: rate > 0 ? remaining / rate : null,
    speed: formatRate(rate),
    eta: rate > 0 ? formatEta(remaining / rate) : "—",
    text: `${shownPercent}% · ${formatRate(rate)} · ${bytes ? formatBytes(bytes) : "0 B"} of ${formatBytes(Number(total) || 0)}`,
  };
}

/**
 * A sliding-window speed: the bytes moved over the last few seconds, which is
 * what a viewer needs to read (an average since the start would hide that the
 * connection has just come back).
 */
export function meter(sampleMs = 3000) {
  let samples = [];
  return {
    reset(at = Date.now()) {
      samples = [{ at, bytes: 0 }];
    },
    measure(bytes, at = Date.now()) {
      samples.push({ at, bytes });
      while (samples.length > 2 && at - samples[0].at > sampleMs) samples.shift();
      const first = samples[0];
      const span = (at - first.at) / 1000;
      return { rate: span > 0 ? Math.max(0, (bytes - first.bytes) / span) : 0 };
    },
  };
}

// -- HTTP ---------------------------------------------------------------------

async function jsonRequest(method, url, { headers = {}, body = null, signal = null, timeoutMs = REQUEST_TIMEOUT } = {}) {
  throwIfAborted(signal);
  const init = { method, headers: { ...headers }, cache: "no-store", credentials: "same-origin" };
  if (body !== null && body !== undefined) {
    init.headers["Content-Type"] = "application/json";
    init.body = JSON.stringify(body);
  }
  // A deadline of our own, and the caller's stop both end the same request.
  const controller = new globalThis.AbortController();
  const stopped = () => controller.abort();
  signal?.addEventListener?.("abort", stopped, { once: true });
  const limit = Math.max(1, Number(timeoutMs) || 1);
  const timer = globalThis.setTimeout?.(stopped, limit);
  init.signal = controller.signal;
  // The deadline is kept here as well as on the request: a `fetch` that does
  // not honour its signal must not be able to hold the upload.
  const overdue = Symbol("overdue");
  let overdueTimer = null;
  try {
    const answer = await Promise.race([
      fetch(url, init).then(async (response) => {
        const payload = await response.json().catch(() => null);
        return { response, payload };
      }),
      new Promise((resolve) => {
        overdueTimer = globalThis.setTimeout?.(() => resolve(overdue), limit);
      }),
    ]);
    if (answer === overdue) {
      stopped();
      throw Object.assign(new Error("overdue"), { name: "AbortError" });
    }
    const { response, payload } = answer;
    if (!response.ok) {
      const detail = payload?.detail;
      const error = new Error(typeof detail === "string" ? detail : `${method} failed (${response.status})`);
      error.status = response.status;
      throw error;
    }
    return payload;
  } catch (error) {
    if (signal?.aborted) throw abortError();
    if (error?.name === "AbortError") {
      // The server did not answer in time: an error like any other, so the
      // caller retries it rather than waiting for an answer that never comes.
      const late = new Error(`The server did not answer the ${method} for ${Math.round(limit / 1000)} s.`);
      late.timeout = true;
      throw late;
    }
    throw error;
  } finally {
    globalThis.clearTimeout?.(timer);
    globalThis.clearTimeout?.(overdueTimer);
    signal?.removeEventListener?.("abort", stopped);
  }
}

/**
 * One chunk, over XMLHttpRequest rather than `fetch`: only XHR reports upload
 * progress, and "not one byte for forty-five seconds" is exactly the signal
 * that tells a stalled connection from a slow one. A chunk that moves is never
 * abandoned, however long it takes.
 *
 * @param {(loaded: number) => void} [options.onChunkProgress] bytes of this
 *   chunk the socket has taken so far - the view adds them to the chunks
 *   already on the server, so the bar moves while a chunk is still travelling
 */
function putChunk({
  url,
  headers,
  body,
  stallMs = STALL_TIMEOUT,
  graceMs = RESPONSE_GRACE,
  signal = null,
  onChunkProgress = null,
}) {
  return new Promise((resolve, reject) => {
    if (signal?.aborted) {
      reject(abortError());
      return;
    }
    const request = new globalThis.XMLHttpRequest();
    const size = Number(body?.size ?? body?.byteLength ?? 0) || 0;
    let settled = false;
    let timer = null;
    // What the timer watches for: movement of the body, or the server's answer
    // once the whole body is with the socket.
    let window = Math.max(1, Number(stallMs) || 1);
    let lastLoaded = 0;
    const finish = (error, value) => {
      if (settled) return;
      settled = true;
      globalThis.clearTimeout?.(timer);
      signal?.removeEventListener?.("abort", onAbort);
      if (error) reject(error);
      else resolve(value);
    };
    const arm = () => {
      globalThis.clearTimeout?.(timer);
      timer = globalThis.setTimeout?.(
        () => {
          // The reason is settled before the request is aborted: `abort()`
          // fires the request's own "abort" event at once, and its generic
          // message would otherwise be the one the upload reports.
          const silent = size > 0 && lastLoaded >= size;
          const reason = silent
            ? `The server did not answer for ${Math.round(window / 1000)} s after the chunk's last byte`
            : `No movement for ${Math.round(window / 1000)} s`;
          finish(new Error(reason));
          try {
            request.abort();
          } catch {
            /* already gone */
          }
        },
        window,
      );
    };
    const onAbort = () => {
      try {
        request.abort();
      } catch {
        /* already gone */
      }
      finish(abortError());
    };
    signal?.addEventListener?.("abort", onAbort, { once: true });

    request.open("PUT", url, true);
    for (const [key, value] of Object.entries(headers ?? {})) request.setRequestHeader(key, value);
    // Re-armed on growth only: an event that carries no new byte is not
    // movement, and re-arming on those would hide a connection that has died.
    request.upload?.addEventListener?.("progress", (event) => {
      const loaded = Number(event?.loaded) || 0;
      if (loaded <= lastLoaded) return;
      lastLoaded = loaded;
      // The whole body is with the socket: from here on the wait is the server
      // writing it and answering, which no upload event can report.
      if (size > 0 && loaded >= size) window = Math.max(1, Number(graceMs) || window);
      arm();
      try {
        onChunkProgress?.(loaded);
      } catch {
        /* a view that throws must not stop the chunk */
      }
    });
    request.addEventListener("load", () => {
      const status = Number(request.status) || 0;
      if (status >= 200 && status < 300) {
        let answer = null;
        try {
          answer = JSON.parse(request.responseText);
        } catch {
          answer = null;
        }
        finish(null, answer);
        return;
      }
      const error = new Error(`Chunk refused (${status})`);
      error.status = status;
      finish(error);
    });
    request.addEventListener("error", () => finish(new Error("The chunk did not reach the server.")));
    request.addEventListener("abort", () => finish(new Error("The chunk was abandoned.")));
    request.addEventListener("timeout", () => finish(new Error("The chunk timed out.")));
    arm();
    try {
      request.send(body);
    } catch (error) {
      finish(error);
    }
  });
}

// -- upload -------------------------------------------------------------------

/**
 * Send *file* in chunks, resuming whatever an earlier attempt already sent.
 *
 * @param {File|Blob} file the file (a `File` carries the name and mtime)
 * @param {object} options
 * @param {string} options.sessionsUrl the collection URL, e.g.
 *   `/api/workspace/uploads/sessions` or `/api/public/projects/{token}/uploads/sessions`,
 *   with or without a query of its own (a chat's `?context=…` is kept on every request)
 * @param {string} [options.dir] the folder the file lands in
 * @param {object|Function} [options.headers] extra headers (a guest token), or
 *   a function returning them - asked again after every reconnect
 * @param {(progress: object) => void} [options.onProgress] percent, speed, ETA
 * @param {(message: string, tone?: string) => void} [options.onStatus] what is
 *   happening: waiting for the network, resuming, finishing
 * @param {AbortSignal} [options.signal]
 * @param {number} [options.parallel] chunks in flight once the first has landed (3)
 * @param {number} [options.stallMs] no byte of a chunk for this long is a stall (45 s)
 * @param {number} [options.graceMs] how long the server may take to answer a
 *   chunk whose body is already sent (20 s)
 * @param {number} [options.chunkSizeMb] the chunk size asked of a new session
 *   (4 MiB); a session that already exists keeps the size it was opened with
 * @param {number} [options.retries] attempts per chunk (6)
 * @param {number} [options.requestTimeoutMs] how long one session, status or
 *   publish request may take before it is dropped and tried again (20 s)
 * @returns {Promise<{name: string, path: string, url: string, bytes: number}>}
 */
export async function uploadChunkedFile(file, options = {}) {
  const {
    sessionsUrl,
    dir = "",
    headers = {},
    onProgress = null,
    onStatus = null,
    signal = null,
    parallel = PARALLEL_CHUNKS,
    stallMs = STALL_TIMEOUT,
    graceMs = RESPONSE_GRACE,
    chunkSizeMb = DEFAULT_CHUNK_MB,
    retries = MAX_ATTEMPTS,
    requestTimeoutMs = REQUEST_TIMEOUT,
  } = options;
  if (!sessionsUrl) throw new Error("An upload needs the sessions URL.");
  if (!file) throw new Error("There is no file to upload.");
  const name = String(file.name ?? "file");
  const size = Number(file.size) || 0;
  throwIfAborted(signal);

  // The upload's own stop, beside the caller's: when one chunk gives up the
  // others are stopped too. Every request carries both.
  const halted = new globalThis.AbortController();
  const uploadSignal = () => {
    const signals = [signal, halted.signal].filter(Boolean);
    if (signals.length < 2) return signals[0] ?? null;
    if (typeof globalThis.AbortSignal?.any === "function") return globalThis.AbortSignal.any(signals);
    return halted.signal;
  };
  const isUploadAbort = (error) => isAbort(error) || (halted.signal.aborted && error?.name === "AbortError");

  const say = (message) => {
    try {
      onStatus?.(message);
    } catch {
      /* a view that throws must not stop the upload */
    }
  };
  const report = (progress) => {
    try {
      onProgress?.(progress);
    } catch {
      /* the same for the progress bar */
    }
  };

  // 1. Who is this file? The server answers with the session it already has,
  //    or opens a new one.
  const fingerprint = await fileFingerprint(file);
  say(`Opening an upload session for ${name}…`);
  const collectionUrl = withDir(sessionsUrl, dir || undefined);
  const session = await jsonRequest("POST", collectionUrl, {
    headers: resolveHeaders(headers),
    // The size we can carry well over a phone link; the server clamps it to its
    // own policy and a session that already exists keeps the size it was opened
    // with, so a half-sent 16 MiB upload goes on exactly where it was.
    body: { filename: name, size, fingerprint, dir: dir || null, chunk_size_mb: chunkSizeMb || null },
    signal,
    timeoutMs: requestTimeoutMs,
  });
  const sessionId = session.session_id;
  const chunkSize = Number(session.chunk_size) || size || 1;
  const totalChunks = Number(session.total_chunks) || 0;
  const received = new Set((session.received_chunks ?? []).map(Number));
  const startedAt = Date.now();
  const speed = meter();
  const bytesOfChunk = (index) => Math.max(0, Math.min(chunkSize, size - index * chunkSize));
  let uploaded = [...received].reduce((sum, index) => sum + bytesOfChunk(index), 0);
  // The chunks on their way, and how much of each the socket has taken: the
  // bar counts those bytes too, so it moves from the first second instead of
  // standing still until a whole chunk has landed on the server.
  const inFlight = new Map();
  const inFlightBytes = () => {
    let total = 0;
    for (const value of inFlight.values()) total += value;
    return total;
  };
  const sentBytes = () => Math.max(0, Math.min(size, uploaded + inFlightBytes()));
  speed.reset(startedAt);
  speed.measure(uploaded, startedAt);

  const chunkUrl = (index) => sessionUrl(sessionsUrl, sessionId, `/chunks/${index}`, dir || undefined);
  const statusUrl = sessionUrl(sessionsUrl, sessionId, "", dir || undefined);

  let paintedAt = 0;
  const paint = (state) => {
    const now = Date.now();
    paintedAt = now;
    const loaded = sentBytes();
    const sample = speed.measure(loaded, now);
    report({
      ...transferProgress({ loaded, total: size, state, startedAt, sample }),
      chunks: { done: received.size, total: totalChunks },
      sessionId,
    });
  };
  // Progress from the socket arrives every few kilobytes; the view is painted
  // at most every PAINT_INTERVAL, and always for a change of state.
  const paintSoon = (state = "uploading") => {
    if (Date.now() - paintedAt < PAINT_INTERVAL) return;
    paint(state);
  };
  paint(received.size === totalChunks ? "finishing" : "uploading");

  /** The server's own bitmap, after a reconnect: our idea may be stale. */
  const resync = async () => {
    const answer = await jsonRequest("GET", statusUrl, { headers: resolveHeaders(headers), signal: uploadSignal(), timeoutMs: requestTimeoutMs });
    const fresh = new Set((answer.received_chunks ?? []).map(Number));
    received.clear();
    for (const index of fresh) received.add(index);
    // Only the chunks the server now has are taken out of the flight map: the
    // ones still travelling keep the bytes they have already put on the wire,
    // so a worker that is alive while another one resyncs does not make the bar
    // - and the speed - step backwards.
    for (const index of fresh) inFlight.delete(index);
    uploaded = [...received].reduce((sum, index) => sum + bytesOfChunk(index), 0);
    speed.reset(Date.now());
    speed.measure(uploaded, Date.now());
    return answer;
  };

  // One pause for every worker: three stalls are one connection problem.
  let gate = null;
  const holdNetwork = async (reason) => {
    if (!gate) {
      gate = (async () => {
        // The reason reaches the screen before anything is asked of the
        // server: the resync may take seconds, and a percent that has stopped
        // moving is exactly what a dead upload looks like.
        say(`${reason} - checking with the server…`);
        paint("waiting");
        if (!isOnline()) {
          say(`No network at ${formatBytes(uploaded)} sent - waiting for the connection to come back…`);
          paint("waiting");
          await whenOnline(signal);
          say(`${reason} - checking with the server…`);
        }
        for (let attempt = 1; attempt <= 20; attempt += 1) {
          throwIfAborted(uploadSignal());
          try {
            await resync();
            say(`${reason} - continuing from ${formatBytes(uploaded)} sent.`);
            // No paint("uploading") here: it would overwrite the line just
            // written with a percent that has not moved yet. The next byte the
            // socket takes paints the bar, and until then the reason stays
            // readable.
            paint("waiting");
            return;
          } catch (error) {
            if (isUploadAbort(error)) throw error;
            if (error?.status === 404) {
              throw new Error("The upload session is gone; start the upload again.");
            }
            await sleep(Math.min(5000, 400 * attempt));
          }
        }
        throw new Error("The upload could not be resumed.");
      })().finally(() => {
        gate = null;
      });
    }
    return gate;
  };

  const queue = [];
  for (let index = 0; index < totalChunks; index += 1) if (!received.has(index)) queue.push(index);

  let cursor = 0;
  // The first chunk to land opens the way for the rest: until it does, a phone
  // uplink is not split three ways, so the first sign of life (and the first
  // percent of the bar) comes three times sooner.
  let openTheGate = () => {};
  const firstChunkLanded = new Promise((resolve) => {
    openTheGate = resolve;
  });

  const sendChunk = async (index) => {
    const start = index * chunkSize;
    const blob = file.slice(start, Math.min(size, start + chunkSize));
    const chunkBytes = bytesOfChunk(index);
    for (let attempt = 1; ; attempt += 1) {
      throwIfAborted(uploadSignal());
      inFlight.set(index, 0);
      try {
        await putChunk({
          url: chunkUrl(index),
          headers: resolveHeaders(headers),
          body: blob,
          stallMs,
          graceMs,
          signal: uploadSignal(),
          onChunkProgress: (loaded) => {
            const before = inFlight.get(index) ?? 0;
            inFlight.set(index, Math.max(before, Math.min(chunkBytes, Number(loaded) || 0)));
            // The first bytes of a chunk are shown at once - that is the sign
            // the upload is alive; the rest is thinned out.
            if (before === 0) paint("uploading");
            else paintSoon("uploading");
          },
        });
        inFlight.delete(index);
        received.add(index);
        uploaded += chunkBytes;
        openTheGate();
        paint(index + 1 >= totalChunks ? "finishing" : "uploading");
        return;
      } catch (error) {
        inFlight.delete(index);
        if (isAbort(error)) throw error;
        if (attempt >= retries) {
          throw new Error(`Chunk ${index + 1} of ${totalChunks} could not be sent: ${error.message}`);
        }
        const at = `${Math.round((sentBytes() / Math.max(1, size)) * 100)}%`;
        // A socket that stopped moving or a server that stayed silent is not a
        // dropped connection: the line says which of the two it was.
        const reason = error?.timeout || /did not answer|No movement/.test(error?.message ?? "")
          ? `${error.message} at ${at}`
          : `The connection dropped at ${at}`;
        await holdNetwork(reason);
      }
    }
  };

  const workers = Array.from({ length: Math.max(1, Math.min(parallel, queue.length || 1)) }, async (_, worker) => {
    if (worker > 0) await firstChunkLanded;
    while (cursor < queue.length) {
      throwIfAborted(uploadSignal());
      const index = queue[cursor];
      cursor += 1;
      await sendChunk(index);
    }
  });
  try {
    await Promise.all(workers);
  } catch (error) {
    // One chunk that gives up ends the upload: the other workers, and the
    // requests they keep in the air, stop with it, so no bytes travel behind
    // a screen that has already been told the upload failed.
    halted.abort();
    throw error;
  } finally {
    // Whatever ended the upload, no worker stays parked on a first chunk that
    // will never land.
    openTheGate();
    // The workers released just now stop rather than send: wait for them, or
    // their refusals would surface as errors nobody asked for.
    await Promise.allSettled(workers);
  }

  // 3. Publish: the server has every chunk, and a link into the folder makes
  //    the file real. A failure here is not the file's fault, so it is retried.
  say(`Finishing ${name}…`);
  paint("finishing");
  let saved = null;
  for (let attempt = 1; attempt <= retries; attempt += 1) {
    throwIfAborted(uploadSignal());
    try {
      saved = await jsonRequest("POST", sessionUrl(sessionsUrl, sessionId, "/complete", dir || undefined), {
        headers: resolveHeaders(headers),
        signal: uploadSignal(),
        timeoutMs: requestTimeoutMs,
      });
      break;
    } catch (error) {
      if (isAbort(error)) throw error;
      if (attempt >= retries) throw error;
      await holdNetwork("The last step did not go through");
    }
  }
  const done = transferProgress({ loaded: size, total: size, state: "done", startedAt });
  report({ ...done, chunks: { done: totalChunks, total: totalChunks }, sessionId, file: saved });
  say(`${saved?.name ?? name} is uploaded.`);
  return saved;
}

/** Drop a session's bytes (giving up on an upload half done). */
export async function cancelChunkedUpload({ sessionsUrl, sessionId, dir = "", headers = {}, signal = null }) {
  if (!sessionsUrl || !sessionId) return false;
  try {
    await jsonRequest("DELETE", sessionUrl(sessionsUrl, sessionId, "", dir || undefined), {
      headers: resolveHeaders(headers),
      signal,
    });
    return true;
  } catch (error) {
    if (isAbort(error)) throw error;
    return false;
  }
}

// -- download -----------------------------------------------------------------

/** Whether this browser can write a download straight to the disk. */
export function supportsResumableDownload() {
  return typeof globalThis.showSaveFilePicker === "function";
}

/** The `bytes start-end/total` a `Content-Range` header carries, or null. */
export function parseContentRange(header) {
  const match = /^bytes\s+(\d+)-(\d+)\/(\d+|\*)$/i.exec(String(header ?? "").trim());
  if (!match) return null;
  return {
    start: Number(match[1]),
    end: Number(match[2]),
    total: match[3] === "*" ? null : Number(match[3]),
  };
}

/** An answer's `Content-Length` as a number, or null when it announces none:
 *  `Number(null)` is 0, which would read as "an empty file". */
export function contentLengthOf(response) {
  const raw = response?.headers?.get?.("content-length");
  if (raw == null || raw === "") return null;
  const value = Number(raw);
  return Number.isFinite(value) ? value : null;
}

/**
 * A *strong* entity tag, or "" when the header is not one. `If-Range` may only
 * carry a strong validator: a weak one (`W/"v1"`) says the bytes are
 * equivalent, not identical, so a resumed range could splice two versions.
 * An unquoted value is not an entity tag at all.
 */
export function strongEtag(value) {
  const text = String(value ?? "").trim();
  return /^"[^"]*"$/.test(text) ? text : "";
}

/**
 * Whether a `206`'s `Content-Range` names exactly the bytes that were asked
 * for, from exactly the file that was probed: start, end and total must all
 * match. Anything else belongs to another offset or another version and must
 * not reach the disk - gluing it would corrupt the file silently.
 *
 * @param {string} header the answer's `Content-Range`
 * @param {{start: number, end: number, total: number|null}} asked
 */
export function contentRangeMatches(header, { start, end, total }) {
  const range = parseContentRange(header);
  if (!range) return false;
  if (range.start !== start || range.end !== end) return false;
  if (total == null) return range.total == null;
  return range.total === total;
}

/** A last-resort download: the browser's own, with the name we know. */
export function fallbackDownload(url, name = "") {
  const link = document.createElement("a");
  link.href = url;
  if (name) link.download = name;
  link.rel = "noopener";
  link.style.display = "none";
  document.body.append(link);
  link.click();
  link.remove?.();
  return { fallback: true, name };
}

/**
 * Download a file of any size straight to the disk, resuming after a cut.
 *
 * @param {object} options
 * @param {string} options.url the file's URL (the server answers Range requests)
 * @param {string} [options.name] the name the picker suggests
 * @param {number|null} [options.size] its size, if the page already knows it
 * @param {object|Function} [options.headers] extra headers
 * @param {(progress: object) => void} [options.onProgress]
 * @param {(message: string) => void} [options.onStatus]
 * @param {AbortSignal} [options.signal]
 * @param {number} [options.segment] one range's size (32 MiB)
 * @param {string} [options.origin] an administrator's speed origin for the same
 *   route on the same host (see js/files/download-origin.js); "" - the normal
 *   case - keeps every request on the page's own origin
 * @returns {Promise<{saved?: boolean, fallback?: boolean, name: string}>}
 */
export async function downloadFileResumable({
  url,
  name = "",
  size = null,
  headers = {},
  onProgress = null,
  onStatus = null,
  signal = null,
  segment = DOWNLOAD_SEGMENT,
  origin = "",
} = {}) {
  if (!url) throw new Error("A download needs a URL.");
  if (!supportsResumableDownload()) return fallbackDownload(url, name);

  const say = (message) => {
    try {
      onStatus?.(message);
    } catch {
      /* a view that throws must not stop the download */
    }
  };
  const report = (progress) => {
    try {
      onProgress?.(progress);
    } catch {
      /* the same for the progress bar */
    }
  };
  throwIfAborted(signal);

  // A deployment may offer the same download on a second, faster origin (the
  // read-only BBR channel of `deploy/bbr-ingress`). It is asked only when the
  // page carries one, and only for this route; the moment it cannot answer -
  // a network error, a 5xx from the hop, a body that stops - the rest of the
  // download goes to the standard origin, which serves the same bytes for the
  // same cookie under the same ETag. A 401/403/404 is the app's own answer and
  // is never moved: it would be the same answer there.
  const speedUrl = downloadUrlOnOrigin(url, origin);
  let atSpeed = Boolean(speedUrl);
  const standard = (init) => fetch(url, { ...init, credentials: "same-origin" });
  const ask = async (init) => {
    if (!atSpeed) return standard(init);
    let answer = null;
    try {
      answer = await fetch(speedUrl, { ...init, credentials: "include", mode: "cors" });
    } catch (error) {
      if (isAbort(error)) throw error;
      atSpeed = false;
      return standard(init);
    }
    if (!ORIGIN_FALLBACK_STATUSES.includes(answer.status)) return answer;
    try {
      await answer.body?.cancel?.();
    } catch {
      /* the body may be gone already */
    }
    atSpeed = false;
    return standard(init);
  };

  // What we are about to fetch: how big it is and what version of it, so a
  // resumed range cannot staple two versions of a file together (`If-Range`).
  // Only a *strong* ETag may pin a version; a weak one is no validator at all,
  // and without a validator a range proves nothing about the bytes already on
  // the disk (see the loop below).
  let total = Number(size) || null;
  let etag = "";
  let restarts = 0;
  const probe = async () => {
    try {
      const head = await ask({
        method: "HEAD",
        headers: resolveHeaders(headers),
        cache: "no-store",
        signal: signal ?? undefined,
      });
      if (!head.ok) return;
      const length = contentLengthOf(head);
      if (length != null && length > 0) total = length;
      etag = strongEtag(head.headers.get("etag"));
    } catch (error) {
      if (isAbort(error)) throw error;
      /* a HEAD the server dislikes: the ranges below still work */
    }
  };
  await probe();

  const suggested = name || "download";
  const handle = await globalThis.showSaveFilePicker({
    suggestedName: suggested,
    types: filePickerTypes(suggested),
  });
  const writable = await handle.createWritable();
  const startedAt = Date.now();
  const speed = meter();
  speed.reset(startedAt);
  let written = 0;
  speed.measure(0, startedAt);

  const paint = (state) => {
    const sample = speed.measure(written, Date.now());
    report(transferProgress({ loaded: written, total: total ?? written, state, startedAt, sample }));
  };
  paint("downloading");
  say(`Downloading ${suggested}…`);

  let start = 0;
  let attempt = 0;
  /** One more try, a wait first - or the end. */
  const again = async () => {
    attempt += 1;
    if (attempt >= MAX_ATTEMPTS) {
      throw new Error(`The download stopped at ${formatBytes(written)}.`);
    }
    if (!isOnline()) {
      say(`No network at ${formatBytes(written)} - waiting for the connection to come back…`);
      paint("waiting");
      await whenOnline(signal);
    } else {
      await sleep(Math.min(5000, 500 * attempt));
    }
  };

  // One answer's body onto the disk, never more than *limit* bytes of it: a
  // server that sends more than the range it named must not push the excess
  // into the file.
  const absorb = async (response, limit = Infinity) => {
    const reader = response.body?.getReader?.();
    if (!reader) {
      // No streams at all: one blob is all this browser can do.
      const blob = await response.blob();
      const size = Math.min(blob.size, limit);
      if (size > 0) {
        await writable.write(blob.slice(0, size));
        written += size;
        start += size;
      }
      return { moved: size, cut: null, extra: blob.size > limit };
    }
    let moved = 0;
    let cut = null;
    let extra = false;
    while (true) {
      let chunk;
      try {
        chunk = await reader.read();
      } catch (error) {
        if (isAbort(error)) throw error;
        cut = error; // the network; a failed write below stays fatal
        break;
      }
      if (chunk.done) break;
      throwIfAborted(signal);
      let value = chunk.value;
      if (moved + value.byteLength > limit) {
        value = value.slice(0, limit - moved);
        extra = true;
      }
      if (value.byteLength > 0) {
        await writable.write(value);
        written += value.byteLength;
        start += value.byteLength;
        moved += value.byteLength;
        attempt = 0;
        paint("downloading");
      }
      if (extra) break;
    }
    if (cut || extra) {
      try {
        await reader.cancel?.();
      } catch {
        /* the stream may be gone already */
      }
    }
    return { moved, cut, extra };
  };

  /** An answer that did not prove its bytes: the hop is not asked again for
   *  the rest of this download, and the same range goes to the standard
   *  origin. Nothing of that answer was written. */
  const dropHop = async (response) => {
    try {
      await response?.body?.cancel?.();
    } catch {
      /* the body may be gone already */
    }
    atSpeed = false;
    await again();
  };

  /** The bytes on the disk and the file on the wire are not one version. It is
   *  thrown away once and its identity read again; a second change is a
   *  refusal, because two versions must never be glued into one file. */
  const changed = async () => {
    restarts += 1;
    if (restarts > 1) throw new Error("The file changed while it was downloading; nothing was saved.");
    await writable.truncate?.(0);
    written = 0;
    start = 0;
    attempt = 0;
    speed.reset(Date.now());
    say("The file changed while it was downloading; starting over.");
    paint("downloading");
    await probe();
  };

  try {
    while (total == null || start < total) {
      throwIfAborted(signal);
      // A range is worth asking for only with a strong validator and a known
      // length: then each answer can be proven to be this version at this
      // offset. Otherwise the only safe answer is one full response - and a
      // cut in it is a controlled refusal, never a resume that could splice
      // two versions of the same name together.
      const ranged = Boolean(etag) && total != null;
      const end = ranged ? Math.min(start + segment, total) - 1 : null;
      const requestHeaders = { ...resolveHeaders(headers) };
      if (ranged) {
        requestHeaders.Range = `bytes=${start}-${end}`;
        requestHeaders["If-Range"] = etag;
      }
      let response;
      try {
        response = await ask({
          headers: requestHeaders,
          cache: "no-store",
          signal: signal ?? undefined,
        });
      } catch (error) {
        if (isAbort(error)) throw error;
        response = null;
      }

      if (!response || !response.ok) {
        await again();
        continue;
      }

      if (!ranged) {
        // The whole file in one answer; a 206 to a request that carried no
        // Range proves nothing about the bytes, so it is not written either.
        if (response.status !== 200) {
          await dropHop(response);
          continue;
        }
        const promised = contentLengthOf(response);
        if (promised != null && total != null && promised !== total) {
          await response.body?.cancel?.();
          await changed();
          continue;
        }
        const { moved, cut, extra } = await absorb(response, total ?? Infinity);
        if (extra) throw new Error("The server sent more bytes than the file it announced; nothing was saved.");
        if (cut) {
          atSpeed = false;
          if (written > 0) {
            throw new Error(
              `The download was interrupted at ${formatBytes(written)} and cannot be resumed safely without a strong ETag.`,
            );
          }
          await again();
          continue;
        }
        if (moved === 0) {
          await again();
          continue;
        }
        if (total != null && written !== total) {
          throw new Error("The server sent an incomplete file; nothing was saved.");
        }
        total = written;
        continue;
      }

      if (response.status === 200) {
        // The server ignored `Range`/`If-Range`: a whole file came back. From
        // the start that is the file itself; from an offset it can only be a
        // different version, so what is on the disk is thrown away.
        if (start > 0) {
          await response.body?.cancel?.();
          await writable.truncate?.(0);
          written = 0;
          start = 0;
          attempt = 0;
          speed.reset(Date.now());
          say("The server sent the file from the beginning; starting over.");
          continue;
        }
        const promised = contentLengthOf(response);
        if (promised != null && total != null && promised !== total) {
          await response.body?.cancel?.();
          await changed();
          continue;
        }
      } else if (
        response.status !== 206 ||
        !contentRangeMatches(response.headers.get("content-range"), { start, end, total })
      ) {
        // Not the offset and the version that were asked for: those bytes are
        // not written, and the answer is not trusted again.
        await dropHop(response);
        continue;
      } else {
        const answerTag = strongEtag(response.headers.get("etag"));
        if (answerTag && answerTag !== etag) {
          await response.body?.cancel?.();
          await changed();
          continue;
        }
      }

      const expected = response.status === 200 ? total : end - start + 1;
      const { moved, cut, extra } = await absorb(response, expected ?? Infinity);
      if (extra) {
        throw new Error("The server sent more bytes than the range it named; nothing was saved.");
      }
      if (cut) {
        // The speed origin cut the body: the rest of the file takes the
        // ordinary way rather than a channel that just failed.
        atSpeed = false;
        start = written;
        await again();
        continue;
      }
      if (moved === 0) {
        // A range that carried no byte at all: asking it again is the only way
        // forward, and `again()` counts it so it cannot loop for ever.
        await again();
        continue;
      }
      if (expected != null && moved !== expected) {
        throw new Error("The server sent a range that does not match what was asked for; nothing was saved.");
      }
    }
    await writable.close();
    report(transferProgress({ loaded: written, total: written, state: "done", startedAt }));
    say(`${suggested} is saved.`);
    return { saved: true, name: handle.name || suggested, bytes: written };
  } catch (error) {
    try {
      await writable.abort?.();
    } catch {
      /* the file on disk is discarded by the browser */
    }
    throw error;
  }
}

/** The picker's accept list: one type with the file's own extension, if any. */
export function filePickerTypes(name) {
  const extension = String(name ?? "").includes(".") ? `.${String(name).split(".").pop()}` : "";
  if (!extension || extension.length > 12) return [];
  return [{ description: `${extension.slice(1).toUpperCase()} file`, accept: { "application/octet-stream": [extension] } }];
}
