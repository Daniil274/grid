/**
 * The player of a media file: its own picture, its own frame rate, streamed
 * from the file as it was written.
 *
 * The file is streamed by the server's Range endpoints (web_chat/uploads.py on
 * `/files`, web_chat/project_share_api.py on a project's files) and described
 * by its own header atoms (web_chat/media_probe.py): codec, picture size, the
 * exact frame rate and the bitrate. The player asks for that description once
 * (`probeUrl`), says in one badge what the viewer is looking at, and asks the
 * browser whether it can decode this codec in hardware
 * (`navigator.mediaCapabilities.decodingInfo`) before promising smoothness.
 *
 * Two things it does that a plain `<video>` does not:
 *
 * - **Slower playback and frame stepping.** Half and quarter speed are the two
 *   rates a viewer examines a file at, and one step moves exactly one source
 *   frame (`1 / fps`) forward or back - the source frame rate the probe read,
 *   not the rate the element reports.
 * - **Surviving a dropped connection.** A stream cut mid-way fires `stalled` or
 *   `error`, and a browser otherwise sits on "loading" forever. The player
 *   remembers the position (in memory and in `localStorage`), notices the cut,
 *   and re-asks for the stream - a byte range from that same second, not from
 *   0:00 - and puts the viewer back where they were, playing if they were
 *   playing.
 *
 * - **Not mistaking a slow buffer for a cut.** `waiting` and `stalled` are
 *   also what a file slower than its own bitrate does - the 8 Mbit/s original
 *   on a link that delivers less. The player watches a window instead of
 *   reacting to the event: while the playhead, the buffer ahead or the end of
 *   the file still moves, the stream is alive and is left alone. Restarting it
 *   there would throw away the bytes received and buffer again, forever.
 *
 * Nothing here talks to a chat or a project: the caller passes the file's URL
 * and its probe URL, and gets a node back. `destroyMediaPlayer(node)` lets a
 * view replace the player without leaving listeners behind.
 */

import { h } from "../lib/dom.js";
import { formatBytes } from "../lib/bytes.js";

/** Container formats a browser plays as video. */
const VIDEO = /\.(mp4|mov|webm|mkv|m4v)$/i;
/** Container formats a browser plays as audio. */
const AUDIO = /\.(mp3|wav|ogg|flac|m4a)$/i;

/** Where a position is remembered, per source URL. */
export const POSITION_PREFIX = "grid:media:pos:";

/**
 * How long a stream is watched before a decision is made about it (ms): a
 * window that opens on `waiting`/`stalled` and closes on the first evidence of
 * life - the playhead moving, more of the file arriving, or enough buffer to
 * play. Only a window that saw no progress at all is a cut stream.
 */
export const STALL_TIMEOUT = 8000;
/**
 * How much the playhead or the buffer must move inside that window to count as
 * progress (s). A slow link buffers for a long time and still plays: throwing
 * away its half-received response would restart the file from that second and
 * buffer again, which is the cycle this threshold exists to break.
 */
export const STALL_PROGRESS = 0.25;
/**
 * How many windows a seek may spend fetching its own byte range before the
 * player decides that fetch is dead too (3 windows: 24 s).
 */
export const STALL_PATIENCE = 3;
/** How often a stream is re-asked for before the player admits defeat. */
export const RECOVERY_ATTEMPTS = 6;

/** The playback rates offered, each with what it is called. */
export const SPEEDS = [
  { rate: 1, label: "1×", title: "Normal speed" },
  { rate: 0.5, label: "0.5×", title: "Half speed" },
  { rate: 0.25, label: "0.25×", title: "Quarter speed" },
];

/** `"clip.MOV"` -> `"video"`, `"voice.m4a"` -> `"audio"`, anything else -> `""`. */
export function mediaKind(name) {
  const text = String(name ?? "");
  if (VIDEO.test(text)) return "video";
  if (AUDIO.test(text)) return "audio";
  return "";
}

/** Whether the files page should draw a player for *name*. */
export function isMediaFile(name) {
  return Boolean(mediaKind(name));
}

// -- what the file says about itself ------------------------------------------

/** RFC 6381 codec -> the name a person knows it by. */
export function codecLabel(codec) {
  const text = String(codec ?? "").trim();
  if (!text) return "";
  const family = text.split(".")[0].toLowerCase();
  const known = {
    hvc1: "HEVC",
    hev1: "HEVC",
    dvh1: "Dolby Vision",
    dvhe: "Dolby Vision",
    avc1: "H.264",
    avc3: "H.264",
    vp08: "VP8",
    vp09: "VP9",
    av01: "AV1",
    mp4v: "MPEG-4",
    mp4a: "AAC",
    "ac-3": "AC-3",
    "ec-3": "E-AC-3",
    opus: "Opus",
    flac: "FLAC",
    alac: "ALAC",
  };
  return known[family] ?? family.toUpperCase();
}

/** A frame rate as written in a spec sheet: `23.976 fps`, `25 fps`. */
export function frameRateLabel(fps) {
  const value = Number(fps);
  if (!Number.isFinite(value) || value <= 0) return "";
  const rounded = Math.round(value * 100) / 100;
  return `${Number.isInteger(rounded) ? rounded : rounded.toFixed(2)} fps`;
}

/** What the browser says it can do with this codec (`decodingInfo`). */
export function accelerationLabel(decoding) {
  if (!decoding) return "";
  if (decoding.supported === false) return "Needs transcoding";
  if (decoding.powerEfficient) return "Hardware Accelerated";
  return "Software decoding";
}

/**
 * What the badge says above the picture, from the probe's own words:
 * `["ORIGINAL", "1920×1080", "59.94 fps", "HEVC"]`.
 *
 * Only what the file told us appears: a container nobody parsed (a `.mkv`, a
 * corrupt `moov`) leaves a badge that says "ORIGINAL" and no invented numbers.
 */
export function probeChips(probe) {
  const chips = ["ORIGINAL"];
  const width = Number(probe?.width);
  const height = Number(probe?.height);
  if (Number.isFinite(width) && Number.isFinite(height) && width > 0 && height > 0) {
    chips.push(`${Math.round(width)}×${Math.round(height)}`);
  }
  const rate = frameRateLabel(probe?.fps);
  if (rate) chips.push(rate);
  const codec = codecLabel(probe?.codec) || codecLabel(probe?.audio_codec);
  if (codec) chips.push(codec);
  return chips;
}

/** The whole badge in one line: `ORIGINAL · 1920×1080 · 59.94 fps · HEVC`. */
export function badgeText(probe, decoding = null) {
  const chips = probeChips(probe);
  const acceleration = accelerationLabel(decoding);
  if (acceleration) chips.push(acceleration);
  return chips.join(" · ");
}

/**
 * The `mediaCapabilities.decodingInfo` query for *probe*: the exact codec
 * string, picture size, bitrate and frame rate the file carries, so a browser
 * answers about this file and not about a guess.
 */
export function decodingQuery(probe) {
  const codec = String(probe?.codec ?? "");
  if (!codec) return null;
  return {
    type: "file",
    video: {
      contentType: codec,
      width: Number(probe?.width) || 1920,
      height: Number(probe?.height) || 1080,
      bitrate: Math.max(1, Number(probe?.bitrate_bps) || 4_000_000),
      framerate: Number(probe?.fps) || 30,
    },
  };
}

// -- the remembered position --------------------------------------------------

export const positionKey = (src) => `${POSITION_PREFIX}${String(src ?? "")}`;

/** The second this source was last watched to, or 0. */
export function readPosition(src) {
  try {
    const raw = globalThis.localStorage?.getItem(positionKey(src));
    if (!raw) return 0;
    const saved = JSON.parse(raw);
    const time = Number(saved?.t);
    return Number.isFinite(time) && time > 0 ? time : 0;
  } catch {
    return 0; // a private window, or a stored value somebody edited
  }
}

/** Remember a position; a failure to store must never stop a video. */
export function writePosition(src, time) {
  const value = Number(time);
  if (!Number.isFinite(value) || value < 0) return;
  try {
    globalThis.localStorage?.setItem(positionKey(src), JSON.stringify({ t: value, at: Date.now() }));
  } catch {
    /* no storage: the in-memory position still survives a dropped connection */
  }
}

export function clearPosition(src) {
  try {
    globalThis.localStorage?.removeItem(positionKey(src));
  } catch {
    /* nothing stored, nothing to forget */
  }
}

/**
 * Where playback should resume: a stored second that is still inside the
 * file, and far enough in to be worth restoring (not the opening seconds and
 * not the last one, which would look like the end).
 */
export function resumePoint(saved, duration) {
  const time = Number(saved);
  const total = Number(duration);
  if (!Number.isFinite(time) || time <= 1) return 0;
  if (Number.isFinite(total) && total > 0 && time >= total - 1) return 0;
  return time;
}

/** `734.5` -> `"12:14"`, `3725` -> `"1:02:05"`. */
export function clock(seconds) {
  const value = Number(seconds);
  if (!Number.isFinite(value) || value < 0) return "0:00";
  const whole = Math.floor(value);
  const minutes = Math.floor(whole / 60) % 60;
  const hours = Math.floor(whole / 3600);
  const secs = whole % 60;
  const tail = `${String(minutes).padStart(hours ? 2 : 1, "0")}:${String(secs).padStart(2, "0")}`;
  return hours ? `${hours}:${tail}` : tail;
}

/**
 * One source-frame step from *current*: forward or back by `1 / fps`. The frame
 * rate is the file's own, as the probe read it, never the element's playback
 * rate.
 */
export function stepTime(current, direction, fps) {
  const rate = Number(fps) > 0 ? Number(fps) : 60;
  const now = Number(current) || 0;
  return Math.max(0, now + (direction < 0 ? -1 : 1) / rate);
}

/**
 * The same source asked for again, with a parameter that makes the browser
 * throw away its half-received response and open a fresh Range request. The
 * path and the file's own query (`?inline=1`, `?context=…`) are untouched.
 */
export function retrySrc(src, attempt = 1) {
  const text = String(src ?? "");
  try {
    const url = new URL(text, "http://grid.invalid");
    url.searchParams.set("_media-retry", String(Math.max(1, Number(attempt) || 1)));
    return `${url.pathname}${url.search}${url.hash}`;
  } catch {
    return text;
  }
}

// -- telling a slow buffer from a cut stream --------------------------------

/**
 * What the element says about itself at one moment: where the playhead is,
 * how much of the file is held ahead of it, how far the buffer reaches, and
 * whether the element is playing, seeking or fetching.
 *
 * `ahead` is the *usable* buffer - the seconds between the playhead and the
 * end of the range it sits in - and `far` is the furthest second held anywhere:
 * a seek fills a new range, which moves `far` without making `ahead` grow.
 */
export function streamSnapshot(media) {
  let ahead = 0;
  let far = 0;
  const time = Number(media?.currentTime) || 0;
  try {
    const ranges = media?.buffered;
    const count = Number(ranges?.length) || 0;
    for (let index = 0; index < count; index += 1) {
      const start = Number(ranges.start(index));
      const end = Number(ranges.end(index));
      if (!Number.isFinite(end)) continue;
      far = Math.max(far, end);
      if (Number.isFinite(start) && time >= start - 0.5 && time <= end) {
        ahead = Math.max(ahead, end - time);
      }
    }
  } catch {
    /* a stream whose ranges cannot be read yet: no buffer to speak of */
  }
  return {
    time,
    ahead,
    far,
    readyState: Number(media?.readyState) || 0,
    networkState: Number(media?.networkState) || 0,
    paused: Boolean(media?.paused),
    seeking: Boolean(media?.seeking),
  };
}

/**
 * What a window of watching says about the stream:
 *
 * - `ready` - there is enough buffer to play; nothing to do.
 * - `paused` - a paused element is not stalled; it is waiting on purpose.
 * - `seeking` - a seek asks for a different byte range and its `waiting` is
 *   expected; recovering then would fight the seek the viewer asked for.
 * - `buffering` - the stream is alive: the playhead moved, more of the file
 *   arrived, or the buffer ahead of the playhead grew. Slow is not cut.
 * - `stalled` - nothing moved for the whole window: the connection is dead.
 */
export function stallVerdict(before, now) {
  if (!now) return "buffering"; // no reading yet: watch on, never tear down on a guess
  if (now.readyState >= 3) return "ready";
  if (now.paused) return "paused";
  if (now.seeking || before?.seeking) return "seeking";
  if (!before) return "buffering";
  const moved = now.time - before.time > STALL_PROGRESS;
  const arrived = now.far - before.far > STALL_PROGRESS;
  const grew = now.ahead - before.ahead > STALL_PROGRESS;
  return moved || arrived || grew ? "buffering" : "stalled";
}

// -- the player ---------------------------------------------------------------

/**
 * @param {object} options
 * @param {string} options.src - the file's URL (Range streaming on the server)
 * @param {string} [options.probeUrl] - where its codec, size and frame rate are
 * @param {string} [options.name] - the file name, for the label and the download
 * @param {number|null} [options.size] - its size in bytes, if known
 * @param {"video"|"audio"|""} [options.kind] - overrides the name's extension
 * @param {() => void} [options.onDownload] - draws a "Resumable Download" button
 * @returns {HTMLElement} the player; `destroyMediaPlayer(node)` releases it
 */
export function createMediaPlayer({
  src,
  probeUrl = "",
  name = "",
  size = null,
  kind = "",
  onDownload = null,
} = {}) {
  const mediaKindName = kind || mediaKind(name) || "video";
  const isVideo = mediaKindName !== "audio";
  const label = name || (isVideo ? "Video" : "Audio");

  const media = h(isVideo ? "video.mediaPlayer__media" : "audio.mediaPlayer__media", {
    src,
    preload: "metadata",
    playsinline: "",
    "aria-label": label,
    title: label,
  });
  if (isVideo) media.setAttribute("controls", "");

  const badge = h("span.mediaPlayer__badge", { text: "ORIGINAL" });
  const meta = h("span.mediaPlayer__meta", { text: [label, size != null ? formatBytes(size) : ""].filter(Boolean).join(" · ") });
  const status = h("p.mediaPlayer__status", { role: "status", "aria-live": "polite" });
  const telemetry = h("span.mediaPlayer__telemetry", { "aria-live": "off" });
  const position = h("span.mediaPlayer__position", { text: "0:00" });

  const controller = {
    destroyed: false,
    fps: 0,
    probe: null,
    retry: 0,
    recovering: false,
    lastPosition: 0,
    troubleUntil: 0,
    stallTimer: null,
    stallBaseline: null,
    stallSeeking: 0,
    swapping: false,
    tickTimer: null,
    savedAt: 0,
    listeners: [],
  };

  // -- small utilities -------------------------------------------------------
  const on = (target, type, handler, options) => {
    target?.addEventListener?.(type, handler, options);
    controller.listeners.push([target, type, handler]);
  };
  const isOnline = () => globalThis.navigator?.onLine !== false;
  const safePlay = () => {
    try {
      const started = media.play?.();
      if (started && typeof started.catch === "function") started.catch(() => {});
    } catch {
      /* an element that cannot play right now: the controls still work */
    }
  };
  const setStatus = (text, tone = "") => {
    status.textContent = text || "";
    status.dataset.tone = tone;
    status.hidden = !text;
  };
  const remember = () => {
    const time = Number(media.currentTime);
    if (!Number.isFinite(time) || time <= 0) return;
    controller.lastPosition = time;
    position.textContent = clock(time);
    // Written at most once a second: a position per `timeupdate` would be four
    // writes a second for a file somebody watches for an hour.
    if (Date.now() - controller.savedAt < 1000) return;
    controller.savedAt = Date.now();
    writePosition(src, time);
  };

  // -- the badge the file earned --------------------------------------------
  const paintBadge = (decoding = null) => {
    badge.textContent = badgeText(controller.probe, decoding);
  };

  const askBrowserForHardware = async () => {
    const query = decodingQuery(controller.probe);
    const capabilities = globalThis.navigator?.mediaCapabilities;
    if (!query || !capabilities?.decodingInfo) return;
    try {
      const decoding = await capabilities.decodingInfo(query);
      if (controller.destroyed) return;
      paintBadge(decoding);
      if (decoding?.supported === false) {
        setStatus(
          `This browser cannot decode ${codecLabel(controller.probe?.codec) || "this codec"} here; ` +
            "the file itself is unchanged - download it and play it in a video app.",
          "warn",
        );
      }
    } catch {
      /* an old browser: the badge keeps what the file said */
    }
  };

  const loadProbe = async () => {
    if (!probeUrl) return;
    try {
      const response = await fetch(probeUrl, { cache: "no-store", credentials: "same-origin" });
      if (!response.ok) return; // not an MP4/MOV: an audio file, or a container we do not parse
      const probe = await response.json();
      if (controller.destroyed || !probe) return;
      controller.probe = probe;
      controller.fps = Number(probe.fps) || controller.fps;
      paintBadge();
      if (Number(probe.duration) > 0 && size == null) {
        meta.textContent = [label, formatBytes(Number(probe.size) || 0)].filter(Boolean).join(" · ");
      }
      await askBrowserForHardware();
      if (Number.isFinite(probe.fps) && probe.fps > 0) {
        media.dataset.sourceFps = String(probe.fps);
      }
    } catch {
      /* the probe is a convenience: the stream itself is unaffected */
    }
  };

  // -- frame telemetry -------------------------------------------------------
  const paintTelemetry = () => {
    if (!isVideo) {
      telemetry.textContent = "";
      return;
    }
    const quality = media.getVideoPlaybackQuality?.() ?? {
      droppedVideoFrames: media.webkitDroppedFrameCount ?? 0,
      totalVideoFrames: media.webkitDecodedFrameCount ?? 0,
    };
    const dropped = Number(quality.droppedVideoFrames) || 0;
    const total = Number(quality.totalVideoFrames) || 0;
    const rate = Number(media.playbackRate) || 1;
    telemetry.textContent =
      `${dropped}/${total} frames dropped` + (rate !== 1 ? ` · ${rate}×` : "");
    telemetry.dataset.tone = dropped > 0 && total > 0 && dropped / total > 0.02 ? "warn" : "";
  };

  if (isVideo) {
    controller.tickTimer = globalThis.setInterval?.(() => {
      if (controller.destroyed) return;
      paintTelemetry();
    }, 700);
  }

  // -- recovering a stream a dropped connection cut --------------------------
  const waitForOnline = () =>
    new Promise((resolve) => {
      if (isOnline()) {
        resolve();
        return;
      }
      const done = () => {
        globalThis.removeEventListener?.("online", done);
        resolve();
      };
      globalThis.addEventListener?.("online", done, { once: true });
    });

  const delay = (ms) => new Promise((resolve) => globalThis.setTimeout?.(resolve, ms));

  /** Ask for the stream again, resolving once its metadata is here. */
  const reopenStream = () =>
    new Promise((resolve, reject) => {
      let settled = false;
      const finish = (ok) => {
        if (settled) return;
        settled = true;
        controller.swapping = false;
        globalThis.clearTimeout?.(timer);
        media.removeEventListener?.("loadedmetadata", onMeta);
        media.removeEventListener?.("error", onError);
        if (ok) resolve();
        else reject(new Error("The stream did not come back."));
      };
      const onMeta = () => finish(true);
      const onError = () => finish(false);
      const timer = globalThis.setTimeout?.(() => finish(false), 15000);
      media.addEventListener("loadedmetadata", onMeta, { once: true });
      media.addEventListener("error", onError, { once: true });
      controller.retry += 1;
      controller.swapping = true;
      media.src = retrySrc(src, controller.retry);
      try {
        media.load?.();
      } catch {
        finish(false);
      }
    });

  /**
   * The one act that makes a dropped connection survivable: remember the
   * second, ask for the stream again (a fresh Range request from that byte),
   * and put the element back on that second - playing if it was playing.
   */
  const recover = async (reason = "") => {
    if (controller.destroyed || controller.recovering) return;
    controller.recovering = true;
    clearStall();
    controller.troubleUntil = Date.now() + 120000;
    const target = controller.lastPosition || Number(media.currentTime) || readPosition(src);
    const shouldPlay = !media.paused;
    setStatus(
      `${reason || "The stream stopped"} at ${clock(target)} - reconnecting where you were…`,
      "warn",
    );

    let restored = false;
    for (let attempt = 1; attempt <= RECOVERY_ATTEMPTS && !controller.destroyed; attempt += 1) {
      if (!isOnline()) {
        setStatus(`No network at ${clock(target)} - waiting for the connection to come back…`, "warn");
        await waitForOnline();
        if (controller.destroyed) return;
      }
      try {
        await reopenStream();
        restored = true;
        break;
      } catch {
        await delay(600 * attempt);
      }
    }
    controller.recovering = false;
    if (controller.destroyed) return;
    if (!restored) {
      setStatus(
        `Could not get the stream back from ${clock(target)}. ` +
          "Press play to try again, or download the file and watch it offline.",
        "error",
      );
      return;
    }
    try {
      media.currentTime = target;
    } catch {
      /* a seek before the metadata of the new stream: the next one will do */
    }
    // The second the viewer is on is the one a further cut must return to;
    // the element reads 0:00 for a moment after its source was swapped.
    controller.lastPosition = target;
    if (shouldPlay) safePlay();
    setStatus(`Back at ${clock(target)}.`, "");
    globalThis.setTimeout?.(() => {
      if (!controller.destroyed && status.dataset.tone !== "error") setStatus("");
    }, 4000);
  };

  /**
   * Open one window of watching. A `waiting` that repeats inside the window
   * does not postpone the decision: otherwise a stream that is really cut
   * would keep the player waiting forever.
   */
  const watchStall = () => {
    if (controller.destroyed || controller.recovering) return;
    if (controller.stallBaseline) return; // a window is already open
    controller.stallBaseline = streamSnapshot(media);
    globalThis.clearTimeout?.(controller.stallTimer);
    controller.stallTimer = globalThis.setTimeout?.(judgeStall, STALL_TIMEOUT);
  };
  /**
   * The window closed. Ask the element what happened in it: a stream whose
   * buffer or playhead moved is slow, not cut, and is left alone - exactly the
   * 8 Mbit/s file that used to cycle through restarts. Only a window with no
   * movement at all is a dropped connection.
   */
  const judgeStall = () => {
    controller.stallTimer = null;
    if (controller.destroyed || controller.recovering) return;
    const before = controller.stallBaseline;
    const now = streamSnapshot(media);
    const verdict = stallVerdict(before, now);
    if (verdict === "stalled") {
      controller.stallBaseline = null;
      void recover("The stream stalled");
      return;
    }
    if (verdict === "ready" || verdict === "paused") {
      // Nothing to recover from: the next `waiting` opens a fresh window.
      clearStall();
      return;
    }
    if (verdict === "seeking") {
      // A seek asks for another byte range and its `waiting` is expected - but
      // a seek whose own fetch died never finishes. Give it the same patience
      // a buffering stream gets, then treat it as the cut connection it is.
      controller.stallSeeking += 1;
      if (controller.stallSeeking >= STALL_PATIENCE) {
        controller.stallSeeking = 0;
        controller.stallBaseline = null;
        void recover("The stream stalled");
        return;
      }
      controller.stallBaseline = now;
      controller.stallTimer = globalThis.setTimeout?.(judgeStall, STALL_TIMEOUT);
      return;
    }
    // Still arriving, only slower than the file plays. Watch the next window
    // from here rather than throwing away the bytes already received.
    controller.stallSeeking = 0;
    controller.stallBaseline = now;
    controller.stallTimer = globalThis.setTimeout?.(judgeStall, STALL_TIMEOUT);
  };
  const clearStall = () => {
    globalThis.clearTimeout?.(controller.stallTimer);
    controller.stallTimer = null;
    controller.stallBaseline = null;
    controller.stallSeeking = 0;
  };

  // -- the element's own events ---------------------------------------------
  on(media, "loadedmetadata", () => {
    const duration = Number(media.duration);
    if (Number.isFinite(duration) && duration > 0) media.dataset.duration = String(duration);
    // An explicit in-page seek wins; otherwise the stored second resumes.
    const saved = resumePoint(readPosition(src), duration);
    if (saved > 0 && !controller.recovering && Number(media.currentTime) < 1) {
      try {
        media.currentTime = saved;
      } catch {
        /* a stream that cannot seek (a live transcode): start where it is */
      }
      setStatus(`Resuming at ${clock(saved)}.`, "");
    }
  });
  on(media, "timeupdate", remember);
  on(media, "playing", () => {
    clearStall();
    controller.lastPosition = Number(media.currentTime) || controller.lastPosition;
  });
  // Enough data for the playhead again, or a seek finished: whatever window
  // was open no longer describes the stream.
  on(media, "canplay", clearStall);
  on(media, "seeked", clearStall);
  on(media, "seeking", clearStall);
  on(media, "emptied", clearStall);
  on(media, "waiting", watchStall);
  on(media, "stalled", watchStall);
  on(media, "pause", () => {
    // Swapping the source pauses the element by itself, with the playhead at
    // 0:00 - and it must not overwrite the very position being recovered.
    if (controller.swapping || controller.recovering) return;
    remember();
    const time = Number(media.currentTime);
    if (Number.isFinite(time) && time > 0) writePosition(src, time);
  });
  on(media, "ended", () => {
    remember();
  });
  on(media, "error", () => {
    const code = media.error?.code;
    // Our own swap of the source aborts the response in flight: that is this
    // player working, not a connection dropping, and recovering from it would
    // restart the file it is already restoring.
    if (controller.swapping || code === 1) return;
    // A codec this browser cannot open is not a network problem: saying so is
    // more useful than six reconnects.
    if (code === 4) {
      setStatus(
        `${codecLabel(controller.probe?.codec) || "This format"} cannot be played by this browser. ` +
          "Download the file to watch it at original quality.",
        "error",
      );
      return;
    }
    void recover("The connection dropped");
  });

  // The other half of a dropped connection: the network returning while the
  // stream is dead. Nothing else would restart it, so the player does.
  on(globalThis, "online", () => {
    if (controller.destroyed) return;
    if (controller.recovering) return; // the recovery loop notices by itself
    if (Date.now() > controller.troubleUntil) return; // an unrelated reconnect
    // A stream whose source is gone is dead and is re-asked for at once. One
    // that is merely short of buffer is watched like any other: if it is still
    // receiving, the network coming back was enough and nothing is restarted.
    if (media.error || media.networkState === 3) {
      void recover("The network is back");
      return;
    }
    if (media.readyState < 3) watchStall();
  });
  /** The second a further reading of the file must start from. */
  const settledPosition = () => controller.lastPosition || Number(media.currentTime) || 0;
  on(globalThis, "offline", () => {
    remember();
    writePosition(src, settledPosition());
    controller.troubleUntil = Date.now() + 120000;
    setStatus(`No network - stopping at ${clock(settledPosition())} until it returns.`, "warn");
  });
  on(globalThis, "pagehide", () => writePosition(src, settledPosition()));

  // -- the transport ---------------------------------------------------------
  const speedButtons = SPEEDS.map(({ rate, label: speedLabel, title: speedTitle }) => {
    const button = h("button.mediaPlayer__speed", {
      type: "button",
      text: speedLabel,
      title: speedTitle,
      "aria-pressed": String(rate === 1),
      on: {
        click: () => {
          media.playbackRate = rate;
          for (const other of speedButtons) {
            other.setAttribute("aria-pressed", String(other === button));
          }
          paintTelemetry();
        },
      },
    });
    return button;
  });

  const stepBack = h("button.mediaPlayer__frame", { type: "button", text: "◀ -1 frame", title: "One source frame back" });
  const stepForward = h("button.mediaPlayer__frame", { type: "button", text: "+1 frame ▶", title: "One source frame on" });
  const step = (direction) => {
    media.pause?.();
    try {
      media.currentTime = stepTime(media.currentTime, direction, controller.fps || 60);
    } catch {
      /* before metadata: nothing to step yet */
    }
    remember();
  };
  stepBack.addEventListener("click", () => step(-1));
  stepForward.addEventListener("click", () => step(1));

  const download = onDownload
    ? h("button.mediaPlayer__download", {
        type: "button",
        text: "Resumable download",
        title: "Download to this computer, continuing by itself if the connection drops",
        on: { click: () => onDownload() },
      })
    : null;

  const transport = h(
    "div.mediaPlayer__controls",
    {},
    h("div.mediaPlayer__speeds", { role: "group", "aria-label": "Playback speed" }, ...speedButtons),
    isVideo ? h("div.mediaPlayer__frames", { role: "group", "aria-label": "Frame by frame" }, stepBack, stepForward) : null,
    h("div.mediaPlayer__readout", {}, position, telemetry),
    download,
  );

  const node = h(
    "div.mediaPlayer",
    { dataset: { kind: mediaKindName } },
    h("div.mediaPlayer__stage", {}, media),
    h("div.mediaPlayer__bar", {}, badge, meta),
    transport,
    status,
  );
  status.hidden = true;

  node.controller = controller;
  node.media = media;
  void loadProbe();
  return node;
}

/** Release a player: its timers, its listeners, and the stream it holds. */
export function destroyMediaPlayer(node) {
  const controller = node?.controller;
  if (!controller || controller.destroyed) return;
  controller.destroyed = true;
  globalThis.clearTimeout?.(controller.stallTimer);
  globalThis.clearInterval?.(controller.tickTimer);
  for (const [target, type, handler] of controller.listeners) {
    try {
      target?.removeEventListener?.(type, handler);
    } catch {
      /* a target that is already gone */
    }
  }
  controller.listeners = [];
  try {
    node.media?.pause?.();
  } catch {
    /* nothing playing */
  }
  if (node.media) node.media.removeAttribute?.("src");
}
