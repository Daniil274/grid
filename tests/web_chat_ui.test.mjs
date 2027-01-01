import { test } from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";

import { installFakeDom } from "./fake_dom.mjs";

import { renderMarkdown, escapeHtml } from "../apps/web_chat/js/lib/markdown.js";
import { duration, dayBucket, plural } from "../apps/web_chat/js/lib/format.js";
import { createStore } from "../apps/web_chat/js/lib/store.js";
import { SpeechPlayer, takeSentences, MAX_SENTENCE_LENGTH } from "../apps/web_chat/js/ui/speech.js";
import { humanizePath, humanizeToken, speakableText } from "../apps/web_chat/js/lib/speakable.js";
import { createScrollFollower } from "../apps/web_chat/js/ui/transcript.js";
import { fitWithin, rejectReason, sniffImageType, MAX_IMAGES } from "../apps/web_chat/js/lib/images.js";
import { createMessage } from "../apps/web_chat/js/ui/message.js";

test("live trace follows growth until the reader scrolls away", () => {
  let top = 0;
  const container = {
    scrollHeight: 100,
    clientHeight: 100,
    get scrollTop() { return top; },
    set scrollTop(value) { top = Math.max(0, Math.min(value, this.scrollHeight - this.clientHeight)); },
  };
  const follower = createScrollFollower(container);

  follower.scrollToBottom(true);
  container.scrollHeight = 280;
  follower.scrollToBottom();
  assert.equal(container.scrollTop, 180);
  container.scrollHeight = 320;
  follower.onScroll(); // the browser reports our own scroll
  assert.equal(follower.following, true);
  follower.scrollToBottom();
  assert.equal(container.scrollTop, 220);

  // Content growth and programmatic scroll events are not user interception.
  container.scrollHeight = 360;
  follower.onScroll();
  assert.equal(follower.following, true);
  follower.scrollToBottom();
  assert.equal(container.scrollTop, 260);

  follower.onUserScrollIntent(true);
  container.scrollTop = 190;
  follower.onScroll(); // the reader scrolls up, even within the old 140px margin
  assert.equal(follower.following, false);
  container.scrollHeight = 420;
  follower.scrollToBottom();
  assert.equal(container.scrollTop, 190);

  container.scrollTop = 300;
  follower.onScroll(); // the reader has not yet returned to the end
  assert.equal(follower.following, false);
  container.scrollTop = 320;
  follower.onScroll(); // the reader returns to the end
  assert.equal(follower.following, true);
  container.scrollHeight = 520;
  follower.scrollToBottom();
  assert.equal(container.scrollTop, 420);
});

test("model output can never inject markup", () => {
  const html = renderMarkdown('<img src=x onerror="alert(1)"> and <script>alert(2)</script>');
  assert.ok(!html.includes("<img"));
  assert.ok(!html.includes("<script"));
  assert.ok(html.includes("&lt;script&gt;"));
});

test("link targets are restricted to safe schemes", () => {
  assert.ok(renderMarkdown("[ok](https://example.com)").includes('href="https://example.com"'));
  assert.ok(renderMarkdown("[relative](/docs)").includes('href="/docs"'));
  const dangerous = renderMarkdown("[no](javascript:alert(1))");
  assert.ok(!dangerous.includes("href"));
  assert.ok(dangerous.includes("[no]"));
});

test("a markdown image of a workspace file renders inline", () => {
  const html = renderMarkdown("![bench.png](/api/workspace/files/bench.png)");
  assert.ok(html.includes('<img class="msg__inlineImage"'));
  assert.ok(html.includes('src="/api/workspace/files/bench.png?inline=1"'));
  assert.ok(html.includes('alt="bench.png"'));
});

test("a bare image path is read as a workspace file", () => {
  const html = renderMarkdown("![shot](uploads/shot.png)");
  assert.ok(html.includes('src="/api/workspace/files/uploads/shot.png?inline=1"'));
});

test("an author-written inline flag is not doubled", () => {
  const html = renderMarkdown("![bench.png](/api/workspace/files/bench.png?inline=1)");
  assert.ok(html.includes('src="/api/workspace/files/bench.png?inline=1"'));
  assert.ok(!html.includes("inline=1&inline=1"));
});

test("image sources are restricted to workspace files", () => {
  const bad = [
    "![x](https://example.com/a.png)",
    "![x](http://example.com/a.png)",
    "![x](//example.com/a.png)",
    "![x](javascript:alert(1))",
    "![x](data:image/png;base64,AAA)",
    "![x](../../api/secret)",
    "![x](/api/workspace/files/../../api/secret)",
    "![x](a/%2e%2e/b.png)",
    "![x](/api/other.png)",
    "![x](a.png?evil=1)",
    "![x](a.png#frag)",
  ];
  for (const source of bad) {
    const html = renderMarkdown(source);
    assert.ok(!html.includes("<img"), source);
    // A refused remote image degrades to a plain link: nothing is fetched.
    assert.ok(html.includes("![x]") || html.includes("<a "), source);
  }
});

test("image file names with underscores survive emphasis", () => {
  const html = renderMarkdown("![a](plots/my_file_name_v2.png)");
  assert.ok(html.includes('src="/api/workspace/files/plots/my_file_name_v2.png?inline=1"'), html);
});

test("the leading bang of an image is not left for the link pass", () => {
  const html = renderMarkdown("![a](b.png)");
  assert.ok(!html.includes("<a "));
});

test("code spans cannot be spoofed by the sentinel appearing in the source", () => {
  const html = renderMarkdown("literal &#0;0&#0; next to `real code`");
  assert.ok(html.includes("&amp;#0;0&amp;#0;"));
  assert.ok(html.includes("<code>real code</code>"));
});

test("emphasis never runs inside code spans", () => {
  assert.equal(renderMarkdown("`a * b * c`"), "<p><code>a * b * c</code></p>");
});

test("an unclosed fence still renders as code while streaming", () => {
  const html = renderMarkdown("Intro:\n\n```python\nprint(1)");
  assert.ok(html.includes('<pre data-language="python">'));
  // The highlighter wraps tokens in spans, so match around them.
  assert.ok(/hljs-built_in[^>]*>print</.test(html) || html.includes("print"));
  assert.ok(/hljs-number[^>]*>1</.test(html));
});

test("half-typed emphasis renders as itself", () => {
  assert.equal(renderMarkdown("a **b"), "<p>a **b</p>");
});

test("nested lists keep their structure", () => {
  const html = renderMarkdown("- one\n- two\n  - deep\n- three");
  assert.equal(html, "<ul><li>one</li><li>two<ul><li>deep</li></ul></li><li>three</li></ul>");
});

test("tables need a divider row to become a table", () => {
  assert.ok(renderMarkdown("| a | b |\n| --- | --- |\n| 1 | 2 |").includes("<table>"));
  assert.ok(!renderMarkdown("| a | b |\n| 1 | 2 |").includes("<table>"));
});

test("blockquotes render their own blocks", () => {
  assert.equal(renderMarkdown("> **hi**"), "<blockquote><p><strong>hi</strong></p></blockquote>");
});

test("escapeHtml covers every character that could start a tag or attribute", () => {
  assert.equal(escapeHtml(`<&>"'`), "&lt;&amp;&gt;&quot;&#39;");
});

test("durations read in the unit that suits their scale", () => {
  assert.equal(duration(340), "340ms");
  assert.equal(duration(4200), "4.2s");
  assert.equal(duration(42000), "42s");
  assert.equal(duration(72000), "1m 12s");
  assert.equal(duration(null), "");
});

test("day buckets group by calendar day, not elapsed hours", () => {
  const now = new Date();
  const yesterday = new Date(now);
  yesterday.setDate(now.getDate() - 1);
  assert.equal(dayBucket(now.toISOString()), "Today");
  assert.equal(dayBucket(yesterday.toISOString()), "Yesterday");
  assert.equal(dayBucket(null), "Earlier");
});

test("plural only pluralizes when it should", () => {
  assert.equal(plural(1, "step"), "1 step");
  assert.equal(plural(3, "step"), "3 steps");
});

test("the store notifies only on a real change", () => {
  const store = createStore({ count: 0 });
  const seen = [];
  store.subscribe((state) => seen.push(state.count));

  store.set({ count: 0 });
  store.set({ count: 1 });

  assert.deepEqual(seen, [0, 1]);
});

test("unsubscribing stops delivery", () => {
  const store = createStore({ value: "a" });
  let calls = 0;
  const off = store.subscribe(() => calls++);
  off();
  store.set({ value: "b" });

  assert.equal(calls, 1); // the immediate call on subscribe only
});

/** Minimal browser audio: every clip "plays" and ends on the next tick. */
function stubAudio() {
  globalThis.URL = { createObjectURL: () => "blob:test", revokeObjectURL: () => {} };
  globalThis.Audio = class {
    constructor() {
      this.paused = false;
      setTimeout(() => this.onended?.(), 0);
    }
    play() { this.paused = false; return Promise.resolve(); }
    pause() { this.paused = true; }
    removeAttribute() {}
    load() {}
  };
}

test("sentences are taken off the stream as soon as they are complete", () => {
  const first = takeSentences("Yes, that works. Now the ");
  assert.deepEqual(first.chunks, ["Yes, that works."]);
  assert.equal(first.rest, "Now the ");

  const second = takeSentences(`${first.rest}second part is done! And`);
  assert.deepEqual(second.chunks, ["Now the second part is done!"]);
  assert.equal(second.rest, "And");
});

test("markup written for the eye is not read out", () => {
  assert.equal(speakableText("**Bold** and `code`"), "Bold and code");
  assert.equal(speakableText("[the docs](https://example.com)"), "the docs");
  assert.equal(speakableText("## Heading"), "Heading");
  assert.equal(speakableText("> quoted"), "quoted");
});

test("screen-only blocks are dropped rather than read", () => {
  assert.equal(speakableText("```js\nvar x = 1;\n```"), "");
  assert.equal(speakableText("| a | b |\n| --- | --- |\n| 1 | 2 |"), "");
  assert.equal(speakableText("Before\n\n---\n\nAfter"), "Before\n\nAfter");
  assert.equal(speakableText("![a diagram](x.png)"), "");
});

test("paths are read by name, not by separator", () => {
  assert.equal(humanizePath("core/agent_factory.py"), "agent factory");
  assert.equal(humanizePath("apps/web_chat/*"), "web chat");
  assert.equal(speakableText("see `core/action_policy.py` now"), "see action policy now");
  assert.equal(speakableText("changed web_chat/server.py today"), "changed server today");
});

test("prose in any script survives the path rules", () => {
  // `и/или` is a word pair, not a path: the rule only fires on ASCII tokens.
  assert.equal(speakableText("и/или это"), "и/или это");
  assert.equal(speakableText("Репозиторий на ветке `feature/Reasoning-view`"), "Репозиторий на ветке Reasoning view");
});

test("list items become plain sentences", () => {
  assert.equal(speakableText("- one\n- two"), "one\ntwo");
  assert.equal(speakableText("1. first\n2. second"), "first\nsecond");
  assert.equal(speakableText("- [x] done"), "done");
});

test("decoration and repeated punctuation are cleaned up", () => {
  assert.equal(speakableText("Done ✅ really!!!"), "Done really!");
  assert.equal(speakableText("Wait... ok"), "Wait… ok");
  assert.equal(speakableText("Read https://www.example.com/a/b now"), "Read example.com now");
});

test("a bare slash pair is read whole, never cut to its second half", () => {
  // `humanizePath` reads a path by its file name. `STT/TTS` is not a file:
  // both halves carry the meaning, and "TTS" alone says the opposite thing.
  assert.equal(humanizePath("STT/TTS"), "STT TTS");
  assert.equal(speakableText("STT/TTS"), "STT TTS");
  assert.equal(speakableText("switch yes/no"), "switch yes no");
  assert.equal(speakableText("input/output"), "input output");
  assert.equal(speakableText("on/off and true/false"), "on off and true false");
  assert.equal(speakableText("GET /api/voice/status"), "GET api voice status");
  // A file name still wins when there is one, and a branch keeps its name.
  assert.equal(humanizePath("core/agent_factory.py"), "agent factory");
  assert.equal(humanizePath("feature/Reasoning-view"), "Reasoning view");
});

test("workspace, home, relative and Windows paths are read by name", () => {
  assert.equal(humanizePath("/api/workspace/files/report.pdf"), "report");
  assert.equal(humanizePath("/api/workspace/files/project/docs/spec.pdf"), "spec");
  assert.equal(humanizePath("./config.yaml"), "config");
  assert.equal(humanizePath("~/notes.md"), "notes");
  assert.equal(humanizePath("C:\\Users\\dan\\file.txt"), "file");
  assert.equal(speakableText("see /api/workspace/files/report.pdf"), "see report");
  assert.equal(speakableText("open ./config.yaml now"), "open config now");
  assert.equal(speakableText("saved to ~/notes.md"), "saved to notes");
  assert.equal(speakableText("read C:\\Users\\dan\\file.txt"), "read file");
});

test("inline code keeps flags, env vars and paths readable", () => {
  assert.equal(humanizeToken("--no-verify"), "no verify");
  assert.equal(humanizeToken("user_config"), "user config");
  assert.equal(speakableText("set `OPENROUTER_API_KEY` first"), "set OPENROUTER API KEY first");
  assert.equal(speakableText("run `python -m pytest --no-verify`"), "run python m pytest no verify");
  assert.equal(speakableText("open `src/app.py` now"), "open app now");
  assert.equal(speakableText("uses `STT/TTS` here"), "uses STT TTS here");
});

test("tag markup is stripped but its words, and important data, survive", () => {
  assert.equal(speakableText("a <b>Bold</b> word"), "a Bold word");
  assert.equal(speakableText("<details><summary>More</summary>text</details>"), "More text");
  assert.equal(speakableText("x <script>alert(1)</script> y"), "x y");
  assert.equal(speakableText("x <style>.a{}</style> y"), "x y");
  assert.equal(speakableText("warn <!-- hidden note --> now"), "warn now");
  // Data urls, long hashes and table furniture are noise out loud.
  assert.equal(speakableText("![shot](data:image/png;base64,AAAA)"), "");
  assert.equal(speakableText("a data:audio/wav;base64,UklGRg== b"), "a b");
  assert.equal(speakableText("commit 4f3a9b2c1d5e6f7a8b9c0d1e2f3a4b5c is here"), "commit is here");
  assert.equal(speakableText("|---|---|\n| a | b |"), "");
  // Versions, ids and arrows keep their meaning.
  assert.equal(speakableText("upgrade to v2.11.0 for prj-fd2a1edf-2c"), "upgrade to v2.11.0 for prj-fd2a1edf-2c");
  assert.equal(speakableText("input -> output => done"), "input output done");
});

test("a stretch without punctuation is cut below the synthesis limit", () => {
  // The synthesize endpoint refuses texts above 4000 characters (HTTP 422).
  const words = "word ".repeat(1200); // 6000 characters, no full stop
  const flushed = takeSentences(words, { flush: true });
  assert.equal(flushed.rest, "");
  assert.ok(flushed.chunks.length > 1);
  for (const chunk of flushed.chunks) assert.ok(chunk.length <= MAX_SENTENCE_LENGTH, chunk.length);
  assert.equal(flushed.chunks.join(" "), words.trim());

  // Without flush the buffer stays bounded and the rest is kept for later.
  const streamed = takeSentences("x".repeat(5000));
  assert.ok(streamed.chunks.length >= 1);
  for (const chunk of streamed.chunks) assert.ok(chunk.length <= MAX_SENTENCE_LENGTH);
  assert.ok(streamed.rest.length <= MAX_SENTENCE_LENGTH);
  assert.equal(streamed.chunks.join("") + streamed.rest, "x".repeat(5000));

  // A single over-long "sentence" is broken too, full stop or not.
  const sentence = `${"y".repeat(MAX_SENTENCE_LENGTH)}.`;
  const broken = takeSentences(sentence, { flush: true });
  for (const chunk of broken.chunks) assert.ok(chunk.length <= MAX_SENTENCE_LENGTH);
});

test("a streamed answer is synthesized sentence by sentence, in order", async () => {
  stubAudio();
  const synthesized = [];
  const player = new SpeechPlayer({ synthesize: async (text) => { synthesized.push(text); return {}; } });

  const utterance = player.start("msg-1");
  utterance.push("First sentence here. Second sentence ");
  utterance.push("is also here. Tail");
  utterance.close();
  await utterance.finished;

  assert.deepEqual(synthesized, ["First sentence here.", "Second sentence is also here.", "Tail"]);
  assert.equal(player.activeId, null);
});

test("starting another message silences the first", async () => {
  stubAudio();
  const player = new SpeechPlayer({ synthesize: async () => new Promise(() => {}) });
  const first = player.start("msg-1");
  first.push("Something long. ");

  player.start("msg-2");

  assert.equal(player.activeId, "msg-2");
  assert.equal(player.isActive("msg-1"), false);
  await first.finished;
});

test("speech state is reported per message so the right button reacts", async () => {
  stubAudio();
  const seen = [];
  const player = new SpeechPlayer({
    synthesize: async () => ({}),
    onState: (id, state) => seen.push(`${id}:${state}`),
  });

  await player.speak("msg-7", "One sentence.");

  assert.ok(seen.includes("msg-7:loading"));
  assert.ok(seen.includes("msg-7:speaking"));
  assert.equal(seen.at(-1), "msg-7:idle");
});

test("synthesis is serialized: the engine has one slot, not three", async () => {
  stubAudio();
  let inFlight = 0;
  let peak = 0;
  const player = new SpeechPlayer({
    synthesize: async () => {
      peak = Math.max(peak, (inFlight += 1));
      await new Promise((resolve) => setTimeout(resolve, 5));
      inFlight -= 1;
      return {};
    },
  });

  await player.speak("msg-1", "One. Two. Three. Four. Five.");

  assert.equal(peak, 1);
});

test("a long answer is spoken past its first sentence", async () => {
  stubAudio();
  const spoken = [];
  const player = new SpeechPlayer({
    synthesize: async (text) => {
      spoken.push(text);
      return {};
    },
  });

  await player.speak("msg-1", "**Summary:**\nThe repo is ahead by 4 commits. There are 27 changed files. Also 3 deleted.");

  assert.deepEqual(spoken, [
    "Summary:",
    "The repo is ahead by 4 commits.",
    "There are 27 changed files.",
    "Also 3 deleted.",
  ]);
});

test("a long unpunctuated answer never sends an oversized synthesis request", async () => {
  stubAudio();
  const sizes = [];
  const player = new SpeechPlayer({
    synthesize: async (text) => {
      sizes.push(text.length);
      return {};
    },
  });

  await player.speak("msg-long", "z".repeat(9000));

  assert.ok(sizes.length >= 3, sizes.join(","));
  // The endpoint answers 422 above 4000 characters; every request stays under.
  assert.ok(MAX_SENTENCE_LENGTH < 4000);
  for (const size of sizes) assert.ok(size <= MAX_SENTENCE_LENGTH, String(size));
});

test("attached images are scaled to fit, keeping their shape", () => {
  assert.deepEqual(fitWithin(4000, 3000), { width: 2048, height: 1536 });
  assert.deepEqual(fitWithin(800, 600), { width: 800, height: 600 });
  assert.deepEqual(fitWithin(10, 100000), { width: 1, height: 2048 });
});

test("only supported image files within the size limit are attached", () => {
  assert.equal(rejectReason({ name: "a.png", type: "image/png", size: 1000 }), null);
  assert.match(rejectReason({ name: "a.svg", type: "image/svg+xml", size: 1000 }), /not a PNG/);
  assert.match(rejectReason({ name: "big.jpg", type: "image/jpeg", size: 20 * 1024 * 1024 }), /15 MB/);
  assert.equal(MAX_IMAGES, 8);
});

test("image type is sniffed from the file's first bytes, not its label", async () => {
  const file = (bytes, name, type) => new File([Uint8Array.from(bytes)], name, { type });

  const jpeg = file([0xff, 0xd8, 0xff, 0xe0], "shot.jpg", "");
  assert.equal(await sniffImageType(jpeg), "image/jpeg");
  assert.equal(rejectReason(jpeg, await sniffImageType(jpeg)), null); // an empty label no longer rejects a real image

  const png = file([0x89, 0x50, 0x4e, 0x47, 0x0d, 0x0a, 0x1a, 0x0a], "a.png", "text/plain");
  assert.equal(await sniffImageType(png), "image/png");
  assert.match(rejectReason({ name: "shot.jpg", type: "", size: 1000 }, null), /not a PNG/); // label still trusted when bytes are unreadable

  const webp = file([...Buffer.from("RIFF\x24\x00\x00\x00WEBPVP8 ", "latin1")], "b.webp", "");
  assert.equal(await sniffImageType(webp), "image/webp");
  const gif = file([...Buffer.from("GIF89a", "latin1")], "c.gif", "");
  assert.equal(await sniffImageType(gif), "image/gif");

  const unknown = file(new Array(16).fill(0x20), "x.txt", "");
  assert.equal(await sniffImageType(unknown), null);
});

import { SchemaKit, child, humanize, rootSlot } from "../apps/web_chat/js/settings/schema-form.js";

test("config forms create a nested section only when a field in it is set", () => {
  const config = { settings: { max_turns: 5 } };
  const slot = child(child(rootSlot(() => config), "isolation"), "memory");

  assert.equal(slot.get(), undefined);
  slot.set(undefined);
  assert.deepEqual(config, { settings: { max_turns: 5 } });

  slot.set("1g");
  assert.deepEqual(config.isolation, { memory: "1g" });
  slot.set(undefined);
  assert.deepEqual(config.isolation, {});
});

test("config forms follow refs and unwrap optional fields", () => {
  const kit = new SchemaKit({
    $defs: { Limits: { properties: { cpus: { type: "number" } } } },
  });

  const limits = kit.resolve({ anyOf: [{ $ref: "#/$defs/Limits" }, { type: "null" }], description: "Caps" });

  assert.equal(limits.nullable, true);
  assert.equal(limits.description, "Caps");
  assert.deepEqual(Object.keys(limits.properties), ["cpus"]);
  assert.equal(kit.resolve({ anyOf: [{ type: "string" }, { type: "array" }] }).kind, "json");
  assert.equal(humanize("mcp_enabled"), "MCP enabled");
  assert.equal(humanize("use_responses_api"), "Use responses API");
});

import { createRequire } from "node:module";
import { highlight } from "../apps/web_chat/js/lib/highlight.js";

// The vendored highlight.js is plain UMD in the browser; require() it here
// and publish it as the global the adapter reads at call time.
const require_ = createRequire(import.meta.url);
globalThis.hljs ??= require_("../apps/web_chat/js/lib/highlight.lib.js");
require_("../apps/web_chat/js/lib/highlight.extra.js");

test("diff fences classify added, removed, hunk and header lines", () => {
  const html = renderMarkdown(
    "```diff\n" +
      "diff --git a/a b/a\n" +
      "index 111..222 100644\n" +
      "--- a/a\n" +
      "+++ b/a\n" +
      "@@ -1 +1 @@\n" +
      "-old line\n" +
      "+new line\n" +
      " context line\n" +
      "```",
  );

  assert.ok(html.includes('<span class="dl--meta">diff --git a/a b/a</span>'));
  assert.ok(html.includes('<span class="dl--meta">index 111..222 100644</span>'));
  assert.ok(html.includes('<span class="dl--meta">--- a/a</span>'));
  assert.ok(html.includes('<span class="dl--meta">+++ b/a</span>'));
  assert.ok(html.includes('<span class="dl--hunk">@@ -1 +1 @@</span>'));
  assert.ok(html.includes('<span class="dl--del">-old line</span>'));
  assert.ok(html.includes('<span class="dl--add">+new line</span>'));
  // Context lines are block spans too, so the diff stays single-spaced.
  assert.ok(html.includes('<span class="dl--context"> context line</span></code>'));
});

test("a diff is recognised even without a language tag", () => {
  const html = renderMarkdown("```\n@@ -1 +1 @@\n-gone\n+here\n```");
  assert.ok(html.includes('<span class="dl--hunk">@@ -1 +1 @@</span>'));
  assert.ok(html.includes('<span class="dl--add">+here</span>'));
  assert.ok(html.includes('<span class="dl--del">-gone</span>'));
});

test("a fence cannot smuggle live markup past the highlighter", () => {
  const html = renderMarkdown('```html\n<span class="tok">boom</span>\n<script>alert(1)</script>\n```');

  // Nothing the model wrote becomes an element: markup stays escaped and
  // every angle bracket inside the code is an entity, never a live tag.
  assert.ok(html.includes("&lt;"));
  assert.ok(!/<script/i.test(html));
  assert.ok(!html.includes('<span class="tok">boom'));

  // Every span that survives is one of ours.
  for (const span of html.match(/<span class="[^"]*"/g) ?? []) {
    // "language-…" is the library's fixed nested-sublanguage wrapper class.
    assert.ok(/^<span class="(?:hljs-|dl--|language-)[\w -]+"/.test(span), span);
  }
});

test("python and json fences are syntax highlighted", () => {
  const py = renderMarkdown('```python\ndef f():\n    # note\n    return "x"\n```');
  assert.ok(py.includes('<span class="hljs-keyword">def</span>'));
  assert.ok(py.includes('<span class="hljs-keyword">return</span>'));
  assert.ok(py.includes('<span class="hljs-comment"># note</span>'));
  assert.ok(py.includes('<span class="hljs-string">&quot;x&quot;</span>'));

  const json = renderMarkdown('```json\n{"k": 1, "ok": false}\n```');
  assert.ok(json.includes('<span class="hljs-attr">&quot;k&quot;</span>'));
  assert.ok(json.includes('<span class="hljs-number">1</span>'));
  assert.ok(json.includes('<span class="hljs-keyword">false</span>'));
});

test("half-written fences highlight without throwing", () => {
  assert.doesNotThrow(() => renderMarkdown('```python\ndef f(\n    "unterminated'));
  assert.doesNotThrow(() => renderMarkdown("```diff\n@@ -1 +1 @@\n+only a half"));
  assert.doesNotThrow(() => renderMarkdown("```js\nconst x = /* open"));

  const html = renderMarkdown("```js\nconst x = /* open");
  assert.ok(html.includes("<pre"));
  assert.ok(html.includes("const"));
});

test("the vendored library registers the extended language set", () => {
  const hljs = globalThis.hljs;
  for (const lang of [
    "python", "javascript", "typescript", "bash", "json", "yaml", "xml",
    "rust", "go", "java", "sql", "haskell", "scala", "erlang", "elixir",
    "clojure", "dart", "fsharp", "groovy", "ocaml", "matlab", "dockerfile",
    "powershell", "protobuf", "nginx", "nix", "cmake", "vim", "toml",
  ]) {
    assert.ok(hljs.getLanguage(lang), `missing grammar: ${lang}`);
  }
});

test("unknown languages stay escaped plain text", () => {
  const html = renderMarkdown("```zzzlang\n<b>hi</b>\n```");
  assert.ok(!html.includes("hljs-"));
  assert.ok(html.includes("&lt;b&gt;hi&lt;/b&gt;"));
  assert.equal(highlight("<b>hi</b>", "zzzlang"), "&lt;b&gt;hi&lt;/b&gt;");
});

test("a fence without a language stays escaped plain text", () => {
  const html = renderMarkdown("```\n&lt;b&gt; stays put\n```");
  // Round-trip proof: the literal entity text survives exactly once escaped,
  // so unescaping for the highlighter cannot double-decode the source.
  assert.ok(html.includes("&amp;lt;b&amp;gt; stays put"));
  assert.ok(!html.includes("<b>"));
});

test("a missing library degrades to escaped text", () => {
  const hljs = globalThis.hljs;
  globalThis.hljs = undefined;
  try {
    const html = renderMarkdown('```python\ndef f():\n    # note\n    return "x"\n```');
    assert.ok(!html.includes("hljs-"));
    assert.ok(html.includes("def f():"));
    assert.ok(html.includes("&quot;x&quot;"));
    assert.ok(html.includes("# note"));
  } finally {
    globalThis.hljs = hljs;
  }
});

test("the read-aloud button is under every message, whatever the voice flag says", () => {
  installFakeDom();
  globalThis.requestAnimationFrame ??= (fn) => { fn(); return 0; };
  // The state the complaint came from: the page booted with voice off (or the
  // user turned it on in the settings without a reload).
  document.body.dataset.voice = "off";
  for (const role of ["user", "assistant"]) {
    const message = createMessage({ role, content: "Read this back to me", onSpeak: () => {} });
    const button = message.el.querySelector(".msgAction--speak");
    assert.ok(button, `${role} message has a read-aloud button`);
    assert.equal(button.hidden, false, `${role} message keeps it on screen with voice off`);
    assert.equal(button.disabled, false);
  }
});

test("the voice flag no longer hides read-aloud buttons in the stylesheet", () => {
  const css = readFileSync("apps/web_chat/styles/voice.css", "utf8");
  assert.doesNotMatch(css, /body:not\(\[data-voice="on"\]\)\s*\.msgAction--speak/,
    "voice off must not remove the speak button from every message");
  assert.doesNotMatch(css, /\.msgAction--speak\s*\{[^}]*display:\s*none/);
});

test("voice settings apply without a page reload", () => {
  const source = readFileSync("apps/web_chat/js/main.js", "utf8");
  assert.match(source, /store\.watch\(\["voice"\],\s*syncVoice\)/,
    "turning voice on in the settings reaches the page at once");
  assert.match(source, /document\.body\.dataset\.voice = voice \? "on" : "off"/);
  assert.doesNotMatch(source, /if \(store\.get\(\)\.voice\) globalThis\.VoiceUI\?\.setup\(/,
    "the command microphone is wired up on the live flag, not once at boot");
});
