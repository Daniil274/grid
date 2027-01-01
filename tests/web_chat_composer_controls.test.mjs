import { test } from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { installFakeDom } from "./fake_dom.mjs";
import { createComposer } from "../apps/web_chat/js/ui/composer.js";
import { createStore } from "../apps/web_chat/js/lib/store.js";
import { createAudioRecorder } from "../apps/web_chat/js/ui/audio-recorder.js";
import { api } from "../apps/web_chat/js/net/api.js";
import { createMessage } from "../apps/web_chat/js/ui/message.js";

function setup({ menu = false } = {}) {
  installFakeDom();
  Node.TEXT_NODE = 3;
  const documentEvents = {};
  document.addEventListener = (kind, listener) => (documentEvents[kind] ??= []).push(listener);
  const root = document.createElement("div");
  const nodes = Object.fromEntries(["input", "sendButton", "stopButton", "deliverySelect", "continueButton", "attachButton", "audioButton", "fileInput", "tray"].map(key => [key, document.createElement("div")]));
  nodes.input.closest = () => root;
  nodes.input.value = "";
  nodes.input.scrollHeight = 30;
  const label = document.createTextNode("Stop");
  label.nodeType = Node.TEXT_NODE;
  nodes.stopButton.append(label);
  const tools = document.createElement("details");
  const toggle = document.createElement("summary");
  tools.append(toggle);
  const store = createStore({ streaming: false });
  const ui = createComposer({ ...nodes, tools: menu ? tools : null, store, onSend() {}, onStop() {}, onContinue() {} });
  return { ...nodes, root, store, ui, tools, toggle, documentEvents };
}

test("empty composer has a microphone instead of an inactive Send", () => {
  const c = setup();
  assert.equal(c.sendButton.hidden, true);
  assert.equal(c.audioButton.hidden, false);
  assert.equal(c.audioButton.disabled, false);
  c.input.value = "a draft";
  c.ui.refresh();
  assert.equal(c.sendButton.hidden, false);
  assert.equal(c.audioButton.hidden, true);
  c.input.value = "";
  c.ui.refresh();
  assert.equal(c.sendButton.hidden, true);
  assert.equal(c.audioButton.hidden, false);
});

test("recording preserves draft and has one primary action, not Send plus mic", () => {
  const c = setup();
  c.input.value = "keep my draft";
  c.root.classList.add("is-recording");
  c.store.set({ resumable: true });
  assert.equal(c.sendButton.hidden, true);
  assert.equal(c.audioButton.hidden, false);
  assert.equal(c.continueButton.hidden, true);
  assert.equal(c.input.value, "keep my draft");
  c.root.classList.remove("is-recording");
  c.ui.refresh();
  assert.equal(c.sendButton.hidden, false);
  assert.equal(c.input.value, "keep my draft");
});

test("Stop stays reachable, recording is disabled during a turn or restart", () => {
  const c = setup();
  c.store.set({ streaming: true });
  assert.equal(c.stopButton.hidden, false);
  assert.equal(c.audioButton.disabled, true);
  assert.equal(c.deliverySelect.hidden, false);
  c.store.set({ stopping: true });
  assert.equal(c.stopButton.getAttribute("aria-label"), "Stop now");
  c.store.set({ streaming: false, restartPending: true });
  assert.equal(c.stopButton.hidden, true);
  assert.equal(c.deliverySelect.hidden, true);
  assert.equal(c.audioButton.disabled, true);
});

test("tools close with Escape, outside pointer, input focus and an action", () => {
  const c = setup({ menu: true });
  c.tools.open = true;
  let prevented = false;
  c.documentEvents.keydown[0]({ key: "Escape", preventDefault() { prevented = true; } });
  assert.equal(c.tools.open, false);
  assert.equal(c.toggle.focused, true);
  assert.equal(c.toggle.getAttribute("aria-expanded"), "false");
  assert.equal(prevented, true);
  c.tools.open = true;
  c.documentEvents.pointerdown[0]({ target: document.body });
  assert.equal(c.tools.open, false);
  c.tools.open = true;
  c.input.listeners.focus[0]();
  assert.equal(c.tools.open, false);
  c.tools.open = true;
  c.tools.listeners.click[0]({ target: { closest: () => ({}) } });
  assert.equal(c.tools.open, false);
});

test("selecting an option does not dismiss tools prematurely", () => {
  const c = setup({ menu: true });
  c.tools.open = true;
  c.tools.listeners.click[0]({ target: { closest: () => null } });
  assert.equal(c.tools.open, true);
  c.tools.listeners.toggle[0]();
  assert.equal(c.toggle.getAttribute("aria-expanded"), "true");
});

test("stopping while microphone permission is pending releases late tracks", async () => {
  let grant, stopped = 0, sent = 0;
  const recorder = createAudioRecorder({
    getUserMedia: () => new Promise(resolve => { grant = resolve; }),
    onSend: () => { sent++; },
  });
  const pending = recorder.start();
  await recorder.stop();
  grant({ getTracks: () => [{ stop() { stopped++; } }] });
  await pending;
  assert.equal(recorder.recording, false);
  assert.equal(stopped, 1);
  assert.equal(sent, 0);
});

test("voice capture loads its worklet from the static bundle", async () => {
  const modules = [];
  const nodes = [];
  const createScriptProcessor = () => { throw new Error("a worklet is available"); };
  class FakeContext {
    constructor() { this.sampleRate = 16000; }
    audioWorklet = { addModule: async (url) => { modules.push(url); } };
    createMediaStreamSource() { return { connect() {}, disconnect() {} }; }
    createScriptProcessor = createScriptProcessor;
    createGain() { return { gain: { value: 1 }, connect() {}, disconnect() {} }; }
    close() { return Promise.resolve(); }
  }
  const previousNode = globalThis.AudioWorkletNode;
  globalThis.AudioWorkletNode = class {
    constructor(_context, name) { this.name = name; this.port = {}; nodes.push(name); }
    connect() {}
    disconnect() {}
  };
  try {
    const recorder = createAudioRecorder({
      getUserMedia: async () => ({ getTracks: () => [{ stop() {} }] }),
      AudioContextClass: FakeContext,
      onSend: () => {},
    });
    await recorder.start();
    assert.deepEqual(modules, ["/static/voice-capture.js"]);
    assert.deepEqual(nodes, ["grid-voice-capture"]);
    assert.equal(recorder.recording, true);
    recorder.cancel();
  } finally {
    globalThis.AudioWorkletNode = previousNode;
  }
});

test("voice capture falls back to a script processor when no worklet exists", async () => {
  let processors = 0;
  class FakeContext {
    constructor() { this.sampleRate = 16000; }
    createMediaStreamSource() { return { connect() {}, disconnect() {} }; }
    createScriptProcessor() { processors += 1; return { connect() {}, disconnect() {} }; }
    createGain() { return { gain: { value: 1 }, connect() {}, disconnect() {} }; }
    close() { return Promise.resolve(); }
  }
  const recorder = createAudioRecorder({
    getUserMedia: async () => ({ getTracks: () => [{ stop() {} }] }),
    AudioContextClass: FakeContext,
    onSend: () => {},
  });
  await recorder.start();
  assert.equal(processors, 1);
  assert.equal(recorder.recording, true);
  recorder.cancel();
  assert.equal(recorder.recording, false);
});

test("the speak button is offered for the user's message and the final answer", () => {
  installFakeDom();
  globalThis.Node ??= globalThis.Node;
  globalThis.requestAnimationFrame ??= (fn) => { fn(); return 0; };
  const spoken = [];

  const request = createMessage({ role: "user", content: "Read this back to me", onSpeak: (id) => spoken.push(id) });
  const requestButton = request.el.querySelector(".msgAction--speak");
  assert.ok(requestButton, "a user message has a speak button");
  assert.equal(requestButton.disabled, false);
  requestButton.click();
  assert.deepEqual(spoken, [request.id]);

  const answer = createMessage({ role: "assistant", content: "**Done.** All good.", onSpeak: (id) => spoken.push(id) });
  const answerButton = answer.el.querySelector(".msgAction--speak");
  assert.ok(answerButton, "the final answer has a speak button");
  assert.equal(answerButton.disabled, false);
  assert.equal(answerButton.title, "Read aloud");
  answerButton.click();
  assert.deepEqual(spoken, [request.id, answer.id]);

  answer.setSpeechState("speaking");
  assert.equal(answerButton.title, "Stop reading");
  assert.equal(answerButton.disabled, false, "a speaking message can always be stopped");
});

test("the speak button waits for a streaming answer and hides when nothing is sayable", () => {
  installFakeDom();
  globalThis.requestAnimationFrame ??= (fn) => { fn(); return 0; };
  const spoken = [];

  const live = createMessage({ role: "assistant", onSpeak: (id) => spoken.push(id) });
  const button = live.el.querySelector(".msgAction--speak");
  assert.ok(button);
  live.setStreaming(true);
  assert.equal(button.disabled, true);
  live.appendText("Half an ans");
  assert.equal(button.disabled, true);
  button.click();
  assert.deepEqual(spoken, [], "a half-streamed answer cannot be read");

  live.setText("The answer is complete now.");
  assert.equal(button.disabled, true, "still streaming after the final text");
  live.setStreaming(false);
  assert.equal(button.disabled, false);
  button.click();
  assert.deepEqual(spoken, [live.id]);

  const codeOnly = createMessage({ role: "assistant", content: "```js\nconst x = 1;\n```", onSpeak: () => {} });
  const codeButton = codeOnly.el.querySelector(".msgAction--speak");
  assert.equal(codeButton.hidden, true, "nothing to read means no button");
  assert.equal(codeButton.disabled, true);
});

test("the recorder hands over the raw WAV so it can be transcribed before sending", async () => {
  const urls = [], wavs = [], nodes = [];
  class FakeContext {
    constructor() { this.sampleRate = 16000; }
    audioWorklet = { addModule: async () => {} };
    createMediaStreamSource() { return { connect() {}, disconnect() {} }; }
    createGain() { return { gain: { value: 1 }, connect() {}, disconnect() {} }; }
    close() { return Promise.resolve(); }
  }
  const previousNode = globalThis.AudioWorkletNode;
  globalThis.AudioWorkletNode = class {
    constructor() { this.port = {}; nodes.push(this); }
    connect() {}
    disconnect() {}
  };
  try {
    const recorder = createAudioRecorder({
      getUserMedia: async () => ({ getTracks: () => [{ stop() {} }] }),
      AudioContextClass: FakeContext,
      onSend: (url, wav) => { urls.push(url); wavs.push(wav); },
    });
    await recorder.start();
    nodes[0].port.onmessage({ data: new Float32Array(16000).fill(0.25) });
    await recorder.stop();

    assert.equal(urls.length, 1);
    // The old data URL still arrives first, so nothing that only wanted a
    // data URL broke.
    assert.ok(urls[0].startsWith("data:audio/wav;base64,"));
    // The second argument is what /api/voice/transcribe wants: bare WAV bytes.
    assert.ok(wavs[0] instanceof ArrayBuffer);
    assert.equal(String.fromCharCode(...new Uint8Array(wavs[0], 0, 4)), "RIFF");
    assert.equal(wavs[0].byteLength, 44 + 16000 * 2);
  } finally {
    globalThis.AudioWorkletNode = previousNode;
  }
});

test("transcription posts raw WAV bytes and repeats the server's reason", async () => {
  globalThis.location ??= { assign() {} };
  const calls = [];
  let reply = { ok: true, status: 200, json: async () => ({ text: "привет, агент", elapsed_ms: 12 }) };
  const previousFetch = globalThis.fetch;
  globalThis.fetch = async (url, options) => { calls.push({ url, options }); return reply; };
  try {
    const wav = new ArrayBuffer(48);
    assert.deepEqual(await api.transcribeAudio(wav), { text: "привет, агент", elapsed_ms: 12 });
    assert.equal(calls[0].url, "/api/voice/transcribe");
    assert.equal(calls[0].options.method, "POST");
    assert.equal(calls[0].options.headers["Content-Type"], "audio/wav");
    assert.equal(calls[0].options.body, wav, "the bytes themselves, not a form or a data URL");

    reply = {
      ok: false,
      status: 400,
      json: async () => ({ detail: "Unsupported content type text/plain; expected audio/wav" }),
    };
    await assert.rejects(() => api.transcribeAudio(wav), /expected audio\/wav/);
  } finally {
    globalThis.fetch = previousFetch;
  }
});

test("recognition blocks the microphone and Send until the words land in the draft", () => {
  const c = setup();
  c.input.setSelectionRange = () => {};
  c.store.set({ transcribing: true });
  assert.equal(c.audioButton.hidden, false, "the microphone stays, waiting for the words");
  assert.equal(c.audioButton.disabled, true);
  assert.equal(c.sendButton.disabled, true);

  // The transcribed words reach the composer: the user reads them and sends.
  c.store.set({ transcribing: false });
  c.ui.setValue("привет, агент");
  assert.equal(c.input.value, "привет, агент");
  assert.equal(c.sendButton.hidden, false);
  assert.equal(c.sendButton.disabled, false);
  assert.equal(c.audioButton.hidden, true);
});

test("a recording is transcribed into the composer, never sent as audio", () => {
  const source = readFileSync(new URL("../apps/web_chat/js/main.js", import.meta.url), "utf8");
  assert.match(source, /api\.transcribeAudio\(/, "the recording goes to /api/voice/transcribe");
  assert.doesNotMatch(source, /chat\.send\(\s*""\s*,\s*\{\s*audio/, "a recording never reaches the chat as audio");
  assert.match(source, /"Stop and transcribe voice message"/, "the button promises transcription, not sending");
  assert.match(source, /Transcribing voice message/, "the composer says what is happening");
  assert.match(source, /No speech was recognized/, "an empty result is reported, not sent");
});

test("a value set from code grows the field exactly as typing does", () => {
  const c = setup();
  c.input.setSelectionRange = () => {};
  c.input.scrollHeight = 120;
  c.ui.setValue("a long draft that wraps over several lines in the field");
  assert.equal(c.input.style.height, "120px");
});

test("words written while the field was hidden size it once it is back", () => {
  const c = setup();
  c.input.setSelectionRange = () => {};
  // The recording bar stands in for the input: no layout, so scrollHeight is 0.
  c.input.scrollHeight = 0;
  c.root.classList.add("is-recording");
  c.ui.setValue("привет, агент, это расшифровка голосового сообщения");
  assert.equal(c.input.style.height, undefined, "a measurement without layout is not written as a height");

  // The field is on screen again (main.js leaves the busy state before filling it).
  c.root.classList.remove("is-recording");
  c.input.scrollHeight = 96;
  c.ui.refresh();
  assert.equal(c.input.style.height, "96px", "the deferred measurement is taken as soon as the field has layout");
});

test("the composer is back on screen before a transcription is written into it", () => {
  const source = readFileSync(new URL("../apps/web_chat/js/main.js", import.meta.url), "utf8");
  const body = source.slice(source.indexOf("const transcribeRecording"));
  const reveal = body.indexOf("endTranscription()");
  const fill = body.indexOf("composer.setValue(");
  assert.ok(reveal > 0 && fill > 0, "both the reveal and the fill are there");
  assert.ok(reveal < fill, "the field is measured on screen, not while hidden");
});
