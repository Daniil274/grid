import { test } from "node:test";
import assert from "node:assert/strict";
import { installFakeDom } from "./fake_dom.mjs";

installFakeDom();

// A private window is the default, as far as these tests are concerned.
const store = new Map();
globalThis.localStorage = {
  getItem: (key) => (store.has(key) ? store.get(key) : null),
  setItem: (key, value) => store.set(key, String(value)),
  removeItem: (key) => store.delete(key),
};

const {
  accelerationLabel,
  badgeText,
  clearPosition,
  clock,
  codecLabel,
  createMediaPlayer,
  decodingQuery,
  destroyMediaPlayer,
  frameRateLabel,
  isMediaFile,
  mediaKind,
  positionKey,
  probeChips,
  readPosition,
  resumePoint,
  retrySrc,
  stallVerdict,
  stepTime,
  streamSnapshot,
  writePosition,
} = await import("../apps/web_chat/js/media/player.js");

const tick = (times = 4) => new Promise((resolve) => {
  let left = times;
  const next = () => (left-- <= 0 ? resolve() : setImmediate(next));
  next();
});

test("a media file is recognised by its extension alone", () => {
  for (const name of ["clip.MP4", "movie.mov", "sample.webm", "archive.mkv", "audio.m4v"]) {
    assert.equal(mediaKind(name), "video", name);
    assert.equal(isMediaFile(name), true);
  }
  for (const name of ["voice.mp3", "note.wav", "take.ogg", "album.flac", "memo.m4a"]) {
    assert.equal(mediaKind(name), "audio", name);
  }
  assert.equal(mediaKind("notes.md"), "");
  assert.equal(mediaKind("photo.jpeg"), "");
  assert.equal(mediaKind(""), "");
});

test("a codec's RFC 6381 string is said in a person's terms", () => {
  assert.equal(codecLabel("hvc1.1.6.L153.B0"), "HEVC");
  assert.equal(codecLabel("hev1.1.6.L93.B0"), "HEVC");
  assert.equal(codecLabel("avc1.640028"), "H.264");
  assert.equal(codecLabel("av01.0.08M.08"), "AV1");
  assert.equal(codecLabel("vp09.00.10.08"), "VP9");
  assert.equal(codecLabel("mp4a.40.2"), "AAC");
  assert.equal(codecLabel(""), "");
});

test("the frame rate keeps the file's own precision", () => {
  assert.equal(frameRateLabel(59.94), "59.94 fps");
  assert.equal(frameRateLabel(24), "24 fps");
  assert.equal(frameRateLabel(59.94), "59.94 fps");
  assert.equal(frameRateLabel(0), "");
  assert.equal(frameRateLabel(undefined), "");
});

test("the badge tells the viewer what they are looking at, and invents nothing", () => {
  const probe = { codec: "hvc1.1.6.L153.B0", width: 1920, height: 1080, fps: 59.94, bitrate_bps: 100000000 };
  assert.deepEqual(probeChips(probe), ["ORIGINAL", "1920×1080", "59.94 fps", "HEVC"]);
  assert.equal(
    badgeText(probe, { supported: true, smooth: true, powerEfficient: true }),
    "ORIGINAL · 1920×1080 · 59.94 fps · HEVC · Hardware Accelerated",
  );
  // A container nobody parsed says the one true thing and stops there.
  assert.equal(badgeText(null), "ORIGINAL");
});

test("what the browser is asked about this very file", () => {
  const query = decodingQuery({ codec: "hvc1.1.6.L153.B0", width: 1920, height: 1080, fps: 59.94, bitrate_bps: 90 });
  assert.equal(query.type, "file");
  assert.equal(query.video.contentType, "hvc1.1.6.L153.B0");
  assert.equal(query.video.width, 1920);
  assert.equal(query.video.framerate, 59.94);
  assert.equal(query.video.bitrate, 90);
  assert.equal(decodingQuery({}), null);
  assert.equal(accelerationLabel({ supported: true, powerEfficient: true }), "Hardware Accelerated");
  assert.equal(accelerationLabel({ supported: true, powerEfficient: false }), "Software decoding");
  assert.equal(accelerationLabel({ supported: false }), "Needs transcoding");
});

test("one step is one source frame, never one playback frame", () => {
  assert.equal(stepTime(10, 1, 50), 10 + 1 / 50);
  assert.equal(stepTime(10, -1, 60), 10 - 1 / 60);
  // Nothing known about the file: a default frame rate is assumed.
  assert.equal(stepTime(0, -1, 0), 0);
  assert.equal(stepTime(0, 1, undefined), 1 / 60);
});

test("the position is remembered per source and resumed where it was left", () => {
  const src = "/api/workspace/files/sample.mp4";
  assert.equal(readPosition(src), 0);
  writePosition(src, 734.5);
  assert.equal(readPosition(src), 734.5);
  assert.equal(positionKey(src), `grid:media:pos:${src}`);
  clearPosition(src);
  assert.equal(readPosition(src), 0);
  // The opening seconds and the final one are not worth restoring.
  assert.equal(resumePoint(0.4, 600), 0);
  assert.equal(resumePoint(599.6, 600), 0);
  assert.equal(resumePoint(120, 600), 120);
  assert.equal(resumePoint(120, NaN), 120);
});

test("a stream is asked for again with a parameter of its own", () => {
  assert.equal(
    retrySrc("/api/workspace/files/sample%20one.mp4?inline=1", 2),
    "/api/workspace/files/sample%20one.mp4?inline=1&_media-retry=2",
  );
  assert.equal(retrySrc("/files/a.mp4", 1), "/files/a.mp4?_media-retry=1");
  assert.equal(clock(734.5), "12:14");
  assert.equal(clock(3725), "1:02:05");
  assert.equal(clock(0), "0:00");
});

test("the player draws the file's badge, its speeds and its frame steps", async () => {
  const probe = { codec: "avc1.640028", width: 1920, height: 1080, fps: 60, bitrate_bps: 12000000, duration: 12 };
  const originalFetch = globalThis.fetch;
  globalThis.fetch = async (url) => {
    assert.equal(url, "/api/workspace/media-probe/sample.mp4");
    return { ok: true, json: async () => probe };
  };
  try {
    const node = createMediaPlayer({
      src: "/api/workspace/files/sample.mp4",
      probeUrl: "/api/workspace/media-probe/sample.mp4",
      name: "sample.mp4",
      size: 2 * 1024 * 1024 * 1024,
    });
    assert.equal(node.dataset.kind, "video");
    assert.equal(node.media.getAttribute("controls"), "");
    await tick();

    const badge = node.find("mediaPlayer__badge");
    assert.equal(badge.textContent, "ORIGINAL · 1920×1080 · 60 fps · H.264");
    assert.match(node.find("mediaPlayer__meta").textContent, /sample\.mp4 · 2\.0 GB/);

    const speeds = node.findAll("mediaPlayer__speed");
    assert.deepEqual(speeds.map((button) => button.textContent), ["1×", "0.5×", "0.25×"]);
    assert.deepEqual(speeds.map((button) => button.getAttribute("title")), ["Normal speed", "Half speed", "Quarter speed"]);
    speeds[1].click();
    assert.equal(node.media.playbackRate, 0.5);
    assert.equal(speeds[1].getAttribute("aria-pressed"), "true");
    assert.equal(speeds[0].getAttribute("aria-pressed"), "false");

    node.media.currentTime = 10;
    node.find("mediaPlayer__frame").click(); // ◀ -1 frame
    assert.ok(Math.abs(node.media.currentTime - (10 - 1 / 60)) < 1e-9);

    destroyMediaPlayer(node);
    assert.equal(node.controller.destroyed, true);
  } finally {
    globalThis.fetch = originalFetch;
  }
});

test("a player for a file whose probe is refused still plays it", async () => {
  const originalFetch = globalThis.fetch;
  globalThis.fetch = async () => ({ ok: false, status: 415, json: async () => null });
  try {
    const node = createMediaPlayer({ src: "/api/workspace/files/voice.mp3", name: "voice.mp3", kind: "audio" });
    await tick();
    assert.equal(node.dataset.kind, "audio");
    assert.equal(node.find("mediaPlayer__badge").textContent, "ORIGINAL");
    // An audio file has no frames to step and no picture to report on.
    assert.equal(node.find("mediaPlayer__frames"), null);
    destroyMediaPlayer(node);
  } finally {
    globalThis.fetch = originalFetch;
  }
});

// -- a slow buffer and a cut connection are not the same thing ---------------

/** The element's own numbers, which a browser fills in and a fake must set. */
function streaming(media, state = {}) {
  Object.assign(media, {
    readyState: 3,
    networkState: 1,
    paused: false,
    seeking: false,
    currentTime: 0,
    buffered: ranges([]),
    error: null,
    load: () => {},
    pause: () => {
      media.paused = true;
    },
    play: () => {
      media.paused = false;
      media.plays = (media.plays ?? 0) + 1;
      return Promise.resolve();
    },
  });
  return Object.assign(media, state);
}

const ranges = (list) => ({
  length: list.length,
  start: (index) => list[index][0],
  end: (index) => list[index][1],
});

const fire = (target, type) => {
  for (const handler of [...(target.listeners?.[type] ?? [])]) handler({ type, target });
};

/** A clock the test moves by hand: `waiting` alone would decide nothing. */
function fakeTimers() {
  const real = {
    setTimeout: globalThis.setTimeout,
    clearTimeout: globalThis.clearTimeout,
    setInterval: globalThis.setInterval,
    clearInterval: globalThis.clearInterval,
  };
  let now = 0;
  let sequence = 0;
  const timers = new Map();
  globalThis.setTimeout = (fn, ms = 0) => {
    const id = ++sequence;
    timers.set(id, { at: now + (Number(ms) || 0), fn });
    return id;
  };
  globalThis.clearTimeout = (id) => {
    timers.delete(id);
  };
  // The frame telemetry is not what these tests are about: keep it stopped.
  globalThis.setInterval = () => ++sequence;
  globalThis.clearInterval = () => {};
  return {
    get pending() {
      return timers.size;
    },
    /** Run everything due up to *ms* from now, letting promises settle in between. */
    async advance(ms) {
      const until = now + ms;
      for (;;) {
        await tick();
        let next = null;
        for (const [id, timer] of timers) {
          if (timer.at <= until && (!next || timer.at < next[1].at)) next = [id, timer];
        }
        if (!next) break;
        timers.delete(next[0]);
        now = next[1].at;
        next[1].fn();
      }
      now = until;
      await tick();
    },
    restore() {
      Object.assign(globalThis, real);
    },
  };
}

test("the stream's own numbers say whether it is alive", () => {
  const media = {
    currentTime: 100,
    readyState: 2,
    networkState: 2,
    paused: false,
    seeking: false,
    buffered: ranges([[0, 104], [300, 310]]),
  };
  const now = streamSnapshot(media);
  assert.equal(now.ahead, 4); // the usable buffer: what follows the playhead
  assert.equal(now.far, 310); // the furthest byte range held anywhere
  // A seek fills another range: `far` moves while `ahead` does not.
  assert.deepEqual(streamSnapshot({ ...media, buffered: ranges([]) }), {
    ...now,
    ahead: 0,
    far: 0,
  });
});

test("a window of watching separates a slow buffer from a cut stream", () => {
  const before = { time: 100, ahead: 2, far: 120, readyState: 2, networkState: 2, paused: false, seeking: false };
  const quiet = { ...before };
  assert.equal(stallVerdict(before, quiet), "stalled");
  // The playhead moved: playing.
  assert.equal(stallVerdict(before, { ...quiet, time: 100.5 }), "buffering");
  // More of the file arrived, even if the playhead is waiting on it.
  assert.equal(stallVerdict(before, { ...quiet, far: 121 }), "buffering");
  // The usable buffer grew.
  assert.equal(stallVerdict(before, { ...quiet, ahead: 2.5 }), "buffering");
  // Enough data to play: nothing to recover.
  assert.equal(stallVerdict(before, { ...quiet, readyState: 3 }), "ready");
  // A paused element is not stalled, and a seek's own wait is expected.
  assert.equal(stallVerdict(before, { ...quiet, paused: true }), "paused");
  assert.equal(stallVerdict(before, { ...quiet, seeking: true }), "seeking");
  assert.equal(stallVerdict(before, { ...before, seeking: true }), "seeking");
  // Nothing known at all never tears a stream down on a guess.
  assert.equal(stallVerdict(null, quiet), "buffering");
});

test("a file slower than it plays keeps buffering and is never restarted", async () => {
  const clock = fakeTimers();
  try {
    const src = "/api/workspace/files/original.mov";
    const node = createMediaPlayer({ src, name: "original.mov" });
    const media = streaming(node.media, { currentTime: 20, readyState: 2, networkState: 2 });
    Object.assign(media, { buffered: ranges([[0, 22]]) });

    fire(media, "waiting");
    for (let round = 1; round <= 5; round += 1) {
      // 8 Mbit/s arriving slower than it plays: the buffer does grow.
      const ahead = 22 + round;
      Object.assign(media, { buffered: ranges([[0, ahead]]), readyState: 2 });
      await clock.advance(8000);
    }

    assert.equal(node.controller.recovering, false);
    assert.equal(media.src, undefined); // its source was never swapped
    assert.equal(media.getAttribute("src"), src);
    assert.equal(node.find("mediaPlayer__status").textContent, "");
    // The element is still being watched, not forgotten.
    assert.ok(clock.pending >= 1);
    destroyMediaPlayer(node);
  } finally {
    clock.restore();
  }
});

test("a stream that moves for a whole window is a real stall and comes back", async () => {
  const clock = fakeTimers();
  try {
    const src = "/api/workspace/files/original.mov";
    const node = createMediaPlayer({ src, name: "original.mov" });
    const media = streaming(node.media, { currentTime: 42, readyState: 2, networkState: 2 });
    Object.assign(media, { buffered: ranges([[0, 40]]) });
    media.currentTime = 42;
    fire(media, "timeupdate"); // the position the recovery must return to

    fire(media, "waiting");
    await clock.advance(8000);

    assert.equal(node.controller.recovering, true);
    assert.match(media.src, /_media-retry=1$/);
    assert.match(node.find("mediaPlayer__status").textContent, /The stream stalled at 0:42/);

    // Swapping the source pauses the element: that is the player's own act.
    media.currentTime = 0;
    fire(media, "pause");
    assert.equal(readPosition(src), 42); // and it must not overwrite the position

    fire(media, "loadedmetadata");
    await clock.advance(0);

    assert.equal(node.controller.recovering, false);
    assert.equal(media.currentTime, 42);
    assert.equal(media.plays, 1); // it was playing, so it plays again
    assert.match(node.find("mediaPlayer__status").textContent, /Back at 0:42/);
    destroyMediaPlayer(node);
  } finally {
    clock.restore();
  }
});

test("a paused player is not stalled, and a seek's wait is not a cut", async () => {
  const clock = fakeTimers();
  try {
    const src = "/api/workspace/files/original.mov";
    const node = createMediaPlayer({ src, name: "original.mov" });
    const media = streaming(node.media, { currentTime: 120, paused: true, readyState: 2, networkState: 1 });
    Object.assign(media, { buffered: ranges([[0, 120]]) });

    fire(media, "waiting");
    await clock.advance(30000);
    assert.equal(node.controller.recovering, false);
    assert.equal(media.src, undefined);

    // A seek asks for another byte range; its own wait must not fight it.
    Object.assign(media, { paused: false, seeking: true, currentTime: 500, networkState: 2 });
    fire(media, "seeking");
    fire(media, "waiting");
    await clock.advance(8000);
    assert.equal(node.controller.recovering, false);
    assert.equal(media.src, undefined);

    // And when the seek lands, the window closes with nothing restarted.
    Object.assign(media, { seeking: false, readyState: 3, buffered: ranges([[500, 520]]) });
    fire(media, "seeked");
    assert.equal(node.controller.stallBaseline, null);
    assert.equal(node.controller.recovering, false);
    destroyMediaPlayer(node);
  } finally {
    clock.restore();
  }
});

test("our own abort is not a dropped connection", async () => {
  const clock = fakeTimers();
  try {
    const node = createMediaPlayer({ src: "/api/workspace/files/original.mov", name: "original.mov" });
    const media = streaming(node.media, { readyState: 2, networkState: 2, currentTime: 10 });
    media.error = { code: 1 }; // MEDIA_ERR_ABORTED: the player's own swap
    fire(media, "error");
    await clock.advance(100);
    assert.equal(node.controller.recovering, false);
    assert.equal(media.src, undefined);
    destroyMediaPlayer(node);
  } finally {
    clock.restore();
  }
});
