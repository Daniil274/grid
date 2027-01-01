/**
 * The target chip (web_chat/js/ui/target-picker.js) in Node: the glyph says
 * where the tools act - a cloud on the server, a screen on a computer - and a
 * device's name is written only when the whole of it fits the chip.
 *
 * The DOM is the small fake from tests/fake_dom.mjs; width there is a number
 * a test sets, so "does it fit" is decided by the test, not by layout.
 */

import test from "node:test";
import assert from "node:assert/strict";
import { installFakeDom } from "./fake_dom.mjs";

installFakeDom();

// The fake has no layout: a chip's widths are what the test says they are.
let widths = { client: 0, scroll: 0 };
const proto = document.createElement("div").constructor.prototype;
Object.defineProperty(proto, "clientWidth", { get: () => widths.client, configurable: true });
Object.defineProperty(proto, "scrollWidth", { get: () => widths.scroll, configurable: true });

document.addEventListener = () => {};
globalThis.window = { addEventListener: () => {} };
globalThis.location = { protocol: "https:", host: "grid.example" };

const { createStore } = await import("../apps/web_chat/js/lib/store.js");
const { createTargetPicker } = await import("../apps/web_chat/js/ui/target-picker.js");
const { ICONS } = await import("../apps/web_chat/js/ui/icons.js");
const {
  EXECUTION_MEMORY_KEY,
  CLOUD,
  folderName,
  pathSegments,
  readExecutionMemory,
  resolveWorkdir,
  targetOf,
  withWorkdir,
  writeExecutionMemory,
} = await import("../apps/web_chat/js/lib/execution.js");

const LONG_NAME = "my-workstation-with-a-very-long-name";
const DEVICE = {
  device: "dev-1",
  name: LONG_NAME,
  kind: "node",
  platform: "linux",
  default_workdir: "/home/me",
};

const el = (tag, cls) => {
  const node = document.createElement(tag);
  if (cls) node.setAttribute("class", cls);
  return node;
};

/** The chip and the picker over one store, as js/main.js builds them. */
function mount({ onChange = () => {}, dirs = null } = {}) {
  const button = el("button", "routeChip routeChip--target");
  const iconNode = el("span", "routeChip__icon");
  const text = el("span", "routeChip__text");
  const nameNode = el("span", "routeChip__name");
  const metaNode = el("span", "routeChip__meta");
  nameNode.textContent = "Cloud";
  text.append(nameNode, metaNode);
  button.append(iconNode, text, el("span", "routeChip__chevron"));

  const popover = el("div", "popover popover--target");
  popover.id = "target-popover";
  const list = el("div", "targetList");
  popover.append(list);

  const folder = {
    button: el("button", "routeChip routeChip--workdir"),
    nameNode: el("span", "routeChip__name"),
    metaNode: el("span", "routeChip__meta"),
    popover: el("div", "popover popover--workdir"),
    up: el("button"),
    path: el("code"),
    copy: el("button"),
    hint: el("p"),
    reload: el("button"),
    use: el("button"),
    bookmarks: el("div"),
    list: el("div"),
    newForm: el("form"),
    newInput: el("input"),
    pathForm: el("form"),
    pathInput: el("input"),
    status: el("p"),
  };

  /** Every path the picker asked the device about, in order. */
  const asked = [];
  const api = {
    newPairing: async () => ({ code: "ABCDE-FGHJK" }),
    devices: async () => ({ pairing: true, devices: [DEVICE] }),
    deviceDirs: async (_device, path) => {
      asked.push(path);
      return dirs ? dirs(path) : { path: "", entries: [] };
    },
    makeDeviceDir: async () => ({ path: "", entries: [] }),
  };

  const store = createStore({ executionTarget: "cloud", executionWorkdir: "", devices: [] });
  createTargetPicker({
    nodes: {
      button,
      nameNode,
      metaNode,
      popover,
      list,
      connectSection: el("section"),
      connectLinux: el("code"),
      connectWindows: el("code"),
      connectWindowsCmd: el("code"),
      copyLinux: el("button"),
      copyWindows: el("button"),
      copyWindowsCmd: el("button"),
      folder,
    },
    store,
    api,
    onChange,
    onCopied: () => {},
  });
  return { button, iconNode, nameNode, metaNode, list, store, folder, asked };
}

/** The `d` of the glyph the chip (or a row) shows. */
const glyph = (node) => node.querySelector("svg")?.childNodes?.[0]?.getAttribute("d") ?? null;

test("the server is a cloud, a computer is a screen", () => {
  const { button, iconNode, nameNode, list, store } = mount();
  assert.equal(glyph(iconNode), ICONS.cloud);
  assert.equal(nameNode.textContent, "Cloud");

  widths = { client: 400, scroll: 120 };
  store.set({ executionTarget: "device:dev-1", devices: [DEVICE] });
  assert.equal(button.dataset.mode, "device");
  assert.equal(glyph(iconNode), ICONS.monitor);
  assert.equal(nameNode.textContent, LONG_NAME);

  store.set({ executionTarget: "cloud" });
  assert.equal(glyph(iconNode), ICONS.cloud);
  assert.equal(nameNode.textContent, "Cloud");

  // Both rows of the list name themselves with the same two glyphs.
  const rows = list.querySelectorAll(".routeOption");
  assert.equal(rows.length, 2);
  assert.equal(glyph(rows[0]), ICONS.cloud);
  assert.equal(glyph(rows[1]), ICONS.monitor);
});

test("a name that does not fit the chip is not written", () => {
  widths = { client: 400, scroll: 120 };
  const { button, nameNode, store } = mount();
  store.set({ executionTarget: "device:dev-1", devices: [DEVICE] });
  assert.equal(button.classList.contains("is-compact"), false);

  // The same name, a narrower chip: the text goes, the glyph stays.
  widths = { client: 100, scroll: 260 };
  store.set({ devices: [DEVICE] });
  assert.equal(button.classList.contains("is-compact"), true);
  assert.match(button.title, new RegExp(LONG_NAME));
  assert.match(button.getAttribute("aria-label"), new RegExp(LONG_NAME));

  // Room again: the whole name comes back.
  widths = { client: 400, scroll: 120 };
  store.set({ devices: [{ ...DEVICE }] });
  assert.equal(button.classList.contains("is-compact"), false);
  assert.equal(nameNode.textContent, LONG_NAME);
});

test("no chip in the bar spells a path", () => {
  widths = { client: 400, scroll: 120 };
  const { button, metaNode, folder, store } = mount();
  store.set({ executionTarget: "device:dev-1", devices: [DEVICE] });

  // The path a device reports is the folder its node started in: beside the
  // name it named somebody else's machine, and it pushed both chips into
  // their glyphs. The platform stands where it stood, the folder keeps its
  // own name - and its path stays in the picker it opens, never in the bar.
  assert.equal(metaNode.textContent, DEVICE.platform);
  assert.doesNotMatch(metaNode.textContent, /\/home\/me/);
  assert.doesNotMatch(button.title, /\/home\/me/);
  assert.equal(folder.nameNode.textContent, "me");
  assert.equal(folder.metaNode.textContent, "");
  assert.doesNotMatch(folder.button.title, /\/home\/me/);
});

// -- where the chat works, and the folder it was left in ---------------------
// The three resets this pins down: `node -> Cloud -> node` came back to the
// folder the node booted in, a folder chosen on node A travelled to node B,
// and choosing Cloud wiped the folder the chat had on the node by sending an
// empty one. The chip sends a target, a folder, or both - never a stray "".

test("choosing the server or a device carries no folder", () => {
  const picked = [];
  const { list, store } = mount({ onChange: (selection) => picked.push(selection) });
  widths = { client: 400, scroll: 120 };
  store.set({ executionTarget: "device:dev-1", devices: [DEVICE] });

  const rows = list.querySelectorAll(".routeOption");
  assert.equal(rows.length, 2);
  rows[0].click(); // the server
  rows[1].click(); // the device

  // A missing `workdir` is "keep the folder this target was left in": the
  // server restores it, and "" - which used to wipe it - is never sent.
  assert.deepEqual(picked, [{ target: CLOUD }, { target: targetOf(DEVICE) }]);
  for (const selection of picked) assert.equal("workdir" in selection, false, JSON.stringify(selection));
});

test("a node comes back to its own folder, never to another node's", () => {
  const other = { device: "dev-2", name: "laptop", platform: "win32", default_workdir: "C:\\Users\\me" };
  const devices = [DEVICE, other];
  let state = {
    executionTarget: "device:dev-1",
    executionWorkdir: "/root/GridWorkspace/lightllm",
    executionWorkdirs: {},
    devices,
  };
  // The user picked that folder on the node: it is what the node remembers.
  state.executionWorkdirs = withWorkdir(state.executionWorkdirs, "device:dev-1", state.executionWorkdir);

  // To the server: only the target moves, and the server has no folder.
  assert.equal(resolveWorkdir(state, CLOUD), "");
  // Back to the node: the folder it was left in, not its default_workdir.
  assert.equal(resolveWorkdir(state, "device:dev-1"), "/root/GridWorkspace/lightllm");
  // Another node: its own folder, never the POSIX path of the first one.
  assert.equal(resolveWorkdir(state, "device:dev-2"), "C:\\Users\\me");

  // A folder chosen on that node is remembered for it alone.
  const map = withWorkdir(state.executionWorkdirs, "device:dev-2", "C:\\work");
  assert.deepEqual(map, { "device:dev-1": "/root/GridWorkspace/lightllm", "device:dev-2": "C:\\work" });
  // An empty folder forgets the entry rather than remembering "".
  assert.deepEqual(withWorkdir(map, "device:dev-2", ""), { "device:dev-1": "/root/GridWorkspace/lightllm" });

  // A device that names no folder at all falls back to nothing - not to the
  // folder of the target the page happens to be on.
  const fresh = { executionTarget: "device:dev-1", executionWorkdir: "/root", executionWorkdirs: {}, devices: [{ device: "dev-3" }] };
  assert.equal(resolveWorkdir(fresh, "device:dev-3"), "");
});

test("the page remembers the node and its folders between loads", () => {
  const storage = new Map();
  const fake = {
    getItem: (key) => (storage.has(key) ? storage.get(key) : null),
    setItem: (key, value) => storage.set(key, String(value)),
  };
  const state = {
    executionTarget: "device:dev-1",
    executionWorkdir: "/root/GridWorkspace/lightllm",
    executionWorkdirs: { "device:dev-1": "/root/GridWorkspace/lightllm", cloud: "" },
  };
  assert.equal(writeExecutionMemory(state, fake), true);
  assert.ok(storage.has(EXECUTION_MEMORY_KEY));
  // An empty folder is not remembered, and the target survives the round trip.
  assert.deepEqual(readExecutionMemory(fake), {
    target: "device:dev-1",
    workdirs: { "device:dev-1": "/root/GridWorkspace/lightllm" },
  });

  // Nothing saved, a broken record or a storage that refuses: the plain answer.
  assert.equal(readExecutionMemory({ getItem: () => null }), null);
  storage.set(EXECUTION_MEMORY_KEY, "{not json");
  assert.equal(readExecutionMemory(fake), null);
  assert.equal(writeExecutionMemory({ executionWorkdirs: {} }, { setItem: () => { throw new Error("full"); } }), false);
  storage.set(EXECUTION_MEMORY_KEY, JSON.stringify({ target: "", workdirs: { x: 1, "device:dev-1": "/root" } }));
  assert.deepEqual(readExecutionMemory(fake), { target: CLOUD, workdirs: { "device:dev-1": "/root" } });
});

test("a path is crumbs a person can read, not one clipped line", () => {
  // POSIX: the root is a crumb of its own and every crumb carries its path.
  assert.deepEqual(pathSegments("/root/GridWorkspace/lightllm"), [
    { label: "/", path: "/", root: true },
    { label: "root", path: "/root", root: false },
    { label: "GridWorkspace", path: "/root/GridWorkspace", root: false },
    { label: "lightllm", path: "/root/GridWorkspace/lightllm", root: false },
  ]);
  // A Windows drive, a network share and a relative path keep their own rules.
  assert.deepEqual(pathSegments("C:\\Users\\me").map((crumb) => crumb.path), ["C:\\", "C:\\Users", "C:\\Users\\me"]);
  assert.deepEqual(pathSegments("\\\\server\\share\\dir").map((crumb) => crumb.path), ["\\\\server\\share\\", "\\\\server\\share\\dir"]);
  assert.deepEqual(pathSegments("notes/deep").map((crumb) => crumb.path), ["notes", "notes/deep"]);
  assert.deepEqual(pathSegments(""), []);
  assert.equal(folderName("/root/GridWorkspace/lightllm"), "lightllm");
  assert.equal(folderName("C:\\Users\\me\\"), "me");
});

test("the folder popover wraps the path and says which folder the chat works in", async () => {
  const picked = [];
  const listing = {
    path: "/root/GridWorkspace/lightllm",
    workdir: "/home/me",
    parent: "/root/GridWorkspace",
    dirs: [
      { path: "/root/GridWorkspace/lightllm/docs", name: "docs" },
      { path: "/root/GridWorkspace", name: "GridWorkspace" },
    ],
    bookmarks: [],
    roots: [{ path: "/", name: "/" }],
  };
  const { folder, store, asked } = mount({
    onChange: (selection) => picked.push(selection),
    dirs: () => listing,
  });
  widths = { client: 400, scroll: 120 };
  store.set({
    executionTarget: "device:dev-1",
    executionWorkdir: "/root/GridWorkspace",
    executionWorkdirs: { "device:dev-1": "/root/GridWorkspace" },
    devices: [DEVICE],
  });
  folder.button.click();
  await new Promise((resolve) => setTimeout(resolve, 0));

  // The folder the picker opens at is the one the chat works in.
  assert.deepEqual(asked, ["/root/GridWorkspace"]);

  // Every segment is on screen whole, the last one is the folder shown, and
  // the others are jumps - the path is never one line cut to "/root/Gri…".
  const crumbs = folder.path.querySelectorAll(".workdirPath__crumb");
  assert.equal(crumbs.length, 4);
  const labels = crumbs.map((crumb) => crumb.textContent.replace("▸", ""));
  assert.deepEqual(labels, ["/", "root", "GridWorkspace", "lightllm"]);
  assert.equal(crumbs[crumbs.length - 1].querySelector(".is-current").textContent, "lightllm");
  const buttons = folder.path.querySelectorAll(".workdirPath__seg").filter((seg) => seg.tagName === "BUTTON");
  assert.equal(buttons.length, 3);
  assert.equal(folder.path.title, "/root/GridWorkspace/lightllm");

  // The row the chat already works in says so and is not a second way to ask.
  const rows = folder.list.querySelectorAll(".workdirRow");
  assert.equal(rows.length, 2);
  assert.equal(rows[0].classList.contains("is-current"), false);
  assert.equal(rows[0].querySelector(".workdirRow__use").textContent, "Use");
  assert.equal(rows[1].classList.contains("is-current"), true);
  const using = rows[1].querySelector(".workdirRow__use");
  assert.equal(using.textContent, "Using");
  // A button that asks for what is already true is not offered (`h()` sets it
  // as the attribute the fake DOM keeps).
  assert.equal(using.getAttribute("disabled"), "");

  // The line above the button names the folder the chat really works in, so
  // browsing and working are never confused.
  assert.match(folder.hint.textContent, /This chat works in GridWorkspace/);
  assert.equal(folder.hint.title, "/root/GridWorkspace");

  // Clicking a crumb reads that folder; the last one is not a button.
  buttons[2].click();
  await new Promise((resolve) => setTimeout(resolve, 0));
  assert.equal(asked[asked.length - 1], "/root/GridWorkspace");

  // "Use this folder" picks the folder shown, whole - no ellipsis, no "".
  folder.use.click();
  assert.deepEqual(picked, [{ target: "device:dev-1", workdir: "/root/GridWorkspace/lightllm" }]);
});

test("the folder popover names a folder before the node has answered", async () => {
  // Two reasons the bar used to read "…": the node is slow, or the chat has no
  // folder of its own yet. Both are known before the first row arrives.
  let settle = null;
  const picked = [];
  const { folder, store } = mount({
    onChange: (selection) => picked.push(selection),
    dirs: () => new Promise((resolve) => { settle = resolve; }),
  });
  widths = { client: 400, scroll: 120 };
  store.set({ executionTarget: "device:dev-1", executionWorkdir: "", executionWorkdirs: {}, devices: [DEVICE] });
  folder.button.click();

  // Nothing has answered yet, and the path is the folder the node works in.
  const labels = folder.path.querySelectorAll(".workdirPath__crumb").map((crumb) => crumb.textContent.replace("▸", ""));
  assert.deepEqual(labels, ["/", "home", "me"]);
  assert.equal(folder.path.querySelector(".is-current").textContent, "me");
  // The list says it is being read instead of showing nothing at all.
  assert.match(folder.list.textContent, /Reading the folders/);

  // The button acts on the folder on screen, not on a listing that is missing.
  folder.use.click();
  assert.deepEqual(picked, [{ target: "device:dev-1", workdir: "/home/me" }]);

  // The answer arrives: the same folder, now with its rows.
  settle({ path: "/home/me", workdir: "/home/me", dirs: [{ path: "/home/me/docs", name: "docs" }], bookmarks: [], roots: [] });
  await new Promise((resolve) => setTimeout(resolve, 0));
  assert.equal(folder.list.querySelectorAll(".workdirRow").length, 1);
});

test("a folder list that fails says why and leaves no rows of another folder", async () => {
  const busy = new Error("dev-1 is in use by another conversation or agent");
  busy.status = 409;
  let fail = false;
  const { folder, store } = mount({
    dirs: (path) => {
      if (fail) throw busy;
      return { path, workdir: "/home/me", dirs: [{ path: `${path}/docs`, name: "docs" }], bookmarks: [], roots: [] };
    },
  });
  widths = { client: 400, scroll: 120 };
  store.set({ executionTarget: "device:dev-1", executionWorkdir: "/home/me", executionWorkdirs: { "device:dev-1": "/home/me" }, devices: [DEVICE] });
  folder.button.click();
  await new Promise((resolve) => setTimeout(resolve, 0));
  assert.equal(folder.list.querySelectorAll(".workdirRow").length, 1);

  // The next read is refused (a lease of a running chat).
  fail = true;
  folder.reload.click();
  await new Promise((resolve) => setTimeout(resolve, 0));

  // The rows of the last folder do not pass for this one, and the status says
  // what a 409 means instead of "dev-1 is in use by another…" alone.
  assert.equal(folder.list.querySelectorAll(".workdirRow").length, 0);
  assert.match(folder.list.textContent, /busy with a chat|in use by another/);
  assert.match(folder.status.textContent, /Try Refresh in a moment/);
  assert.equal(folder.status.dataset.tone, "error");
  // The path stays the one being browsed.
  assert.equal(folder.path.querySelector(".is-current").textContent, "me");
});
