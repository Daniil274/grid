/**
 * Несколько листов блокнота, пары оригинал/разметка и карандаш вложений —
 * контракт между createComposer и панелью (attachNotebook-хуки).
 *
 * Панель отдаёт листы sheetImages() (или прежний одиночный sheetImage()),
 * композер ставит их после обычных картинок лотка, в тексте поясняет
 * реальные номера пар и ничего не чистит до принятия отправки (ack).
 * Карандаш готового изображения зовёт editAttachment, а takeImage
 * синхронно забирает оригинал из лотка при точном id+src.
 */

import { test } from "node:test";
import assert from "node:assert/strict";
import { installFakeDom } from "./fake_dom.mjs";
import { createStore } from "../apps/web_chat/js/lib/store.js";
import { createComposer } from "../apps/web_chat/js/ui/composer.js";
import { splitFiles } from "../apps/web_chat/js/lib/files.js";
import { api } from "../apps/web_chat/js/net/api.js";

// imageToDataUrl в Node: битмап помечен маркером файла, канвас возвращает
// data URL с тем же маркером — так тесты различают картинки и src.
globalThis.createImageBitmap = async (file) => ({
  width: 4, height: 4, marker: file.marker, close() {},
});
globalThis.matchMedia = () => ({ matches: false });

const tick = async () => {
  for (let i = 0; i !== 3; i += 1) await new Promise((resolve) => setImmediate(resolve));
};

function setup({ uploadsEnabled = false } = {}) {
  installFakeDom();
  Node.TEXT_NODE = 3;
  const realCreate = document.createElement;
  document.createElement = (tag) => {
    if (tag !== "canvas") return realCreate(tag);
    const canvas = {
      width: 0, height: 0, marker: null,
      getContext: () => ({
        fillStyle: "",
        fillRect() {},
        drawImage(src) { canvas.marker = src.marker; },
      }),
      toDataURL: () => `data:image/jpeg;base64,${canvas.marker}`,
    };
    return canvas;
  };
  const root = document.createElement("div");
  const nodes = Object.fromEntries(
    ["input", "sendButton", "stopButton", "deliverySelect", "continueButton",
      "attachButton", "fileInput", "tray"].map((key) => [key, document.createElement("div")]),
  );
  nodes.input.closest = () => root;
  nodes.input.value = "";
  nodes.input.scrollHeight = 30;
  const label = document.createTextNode("Stop");
  label.nodeType = Node.TEXT_NODE;
  nodes.stopButton.append(label);
  const sent = [];
  const store = createStore({
    streaming: false,
    uploads: { enabled: uploadsEnabled, max_file_mb: 25, max_files: 10 },
  });
  const ui = createComposer({
    ...nodes, store,
    onSend: (...args) => sent.push(args), onStop() {}, onContinue() {},
  });
  const paste = async (files) => {
    nodes.input.listeners.paste[0]({ clipboardData: { files }, preventDefault() {} });
    await tick();
  };
  return { ...nodes, root, store, ui, sent, paste };
}

const imageFile = (marker) => ({
  name: `${marker}.png`,
  type: "image/png",
  size: 16,
  marker,
  slice: () => ({ arrayBuffer: async () => new ArrayBuffer(16) }),
});

const srcOf = (img) => img.src ?? img.getAttribute("src");

function fakePanel(overrides = {}) {
  const calls = { edits: [], sends: [], accepted: 0, refused: 0 };
  const hooks = {
    hasInk: () => true,
    sheetImages: () => ({ images: [], pairs: [] }),
    beginSend: (snap) => {
      calls.sends.push(snap);
      return {
        onAccepted: () => { calls.accepted += 1; },
        onRefused: () => { calls.refused += 1; },
      };
    },
    editAttachment: (attachment) => calls.edits.push(attachment),
    ...overrides,
  };
  return { hooks, calls };
}

test("pencil sits left of a ready image, thumbnail click stays viewing", async () => {
  const c = setup();
  await c.paste([imageFile("one")]);
  assert.equal(c.tray.findAll("attachment__edit").length, 0, "no pencil without the panel hook");
  const { hooks, calls } = fakePanel();
  c.ui.attachNotebook(hooks);
  const [edit, img, remove] = c.tray.childNodes[0].childNodes;
  assert.ok(edit.classList.contains("attachment__edit"), "pencil first");
  assert.ok(img.classList.contains("attachment__img"), "thumbnail second");
  assert.ok(remove.classList.contains("attachment__remove"), "cross last");
  img.click();
  assert.deepEqual(calls.edits, [], "ordinary thumbnail click does not edit");
  edit.click();
  assert.deepEqual(calls.edits, [{ id: 1, src: "data:image/jpeg;base64,one" }]);
  assert.equal(edit.getAttribute("aria-label"), "Edit one.png");
});

test("takeImage removes synchronously only on exact id and src", async () => {
  const c = setup();
  await c.paste([imageFile("one"), imageFile("two")]);
  const srcs = c.tray.childNodes.map((item) => srcOf(item.find("attachment__img")));
  assert.deepEqual(srcs, ["data:image/jpeg;base64,one", "data:image/jpeg;base64,two"]);
  assert.equal(c.ui.attachmentCount(), 2);
  assert.equal(c.ui.takeImage(1, srcs[1]), false, "another image's src must not take this one");
  assert.equal(c.ui.takeImage(99, srcs[0]), false);
  assert.equal(c.ui.attachmentCount(), 2);
  assert.equal(c.ui.takeImage(1, srcs[0]), true);
  assert.equal(c.ui.attachmentCount(), 1);
  assert.equal(srcOf(c.tray.childNodes[0].find("attachment__img")), srcs[1]);
  assert.equal(c.ui.takeImage(1, srcs[0]), false, "already taken stays taken");
});

test("sheets follow tray images, pair note keeps real numbers and Attached files intact", async () => {
  api.uploadFiles = async (files) => ({
    files: files.map((file) => ({
      name: file.name,
      path: `docs/${file.name}`,
      url: `/api/workspace/files/docs/${file.name}`,
    })),
  });
  const c = setup({ uploadsEnabled: true });
  await c.paste([
    imageFile("tray"),
    { name: "notes.txt", type: "text/plain", size: 5, marker: "doc", slice: () => ({ arrayBuffer: async () => new ArrayBuffer(16) }) },
  ]);
  const { hooks, calls } = fakePanel({
    sheetImages: () => ({
      images: ["data:sheet/original", "data:sheet/marked", "data:sheet/second"],
      pairs: [0],
    }),
  });
  c.ui.attachNotebook(hooks);
  c.input.value = "look at this";
  c.ui.submit();
  assert.equal(c.sent.length, 1);
  const [text, images, delivery, ack] = c.sent[0];
  assert.equal(delivery, null);
  assert.deepEqual(images, [
    "data:image/jpeg;base64,tray",
    "data:sheet/original",
    "data:sheet/marked",
    "data:sheet/second",
  ]);
  assert.match(text, /Images 2 and 3: 2 is the original, 3 is its marked-up copy\./);
  const beforeFiles = text.split("Attached files:")[0];
  assert.match(beforeFiles, /Images 2 and 3/, "pair note stands before the files block");
  assert.deepEqual(splitFiles(text).files, [
    { name: "notes.txt", path: "docs/notes.txt", url: "/api/workspace/files/docs/notes.txt" },
  ]);
  assert.equal(calls.sends[0].imagesCount, 4);
  assert.equal(calls.sends[0].sheetCount, 3);
  assert.equal(c.input.value, "look at this", "nothing is cleared before acceptance");
  assert.equal(c.ui.attachmentCount(), 2);
  ack.onAccepted({ contextId: "chat-1" });
  assert.equal(calls.accepted, 1);
});

test("several pairs get sequential real numbers; bogus pair indexes are ignored", async () => {
  const c = setup();
  await c.paste([imageFile("tray")]);
  const { hooks } = fakePanel({
    sheetImages: () => ({
      images: ["data:sheet/o1", "data:sheet/m1", "data:sheet/o2", "data:sheet/m2"],
      pairs: [2, 0, 2, 99, -1],
    }),
  });
  c.ui.attachNotebook(hooks);
  c.ui.submit();
  assert.equal(c.sent.length, 1);
  const [text, images] = c.sent[0];
  assert.equal(images.length, 5);
  assert.match(text, /Images 2 and 3: 2 is the original, 3 is its marked-up copy\./);
  assert.match(text, /Images 4 and 5: 4 is the original, 5 is its marked-up copy\./);
});

test("the shared limit of 8 refuses the whole send before anything is cleared", async () => {
  const c = setup();
  await c.paste(["a", "b", "c", "d", "e", "f", "g"].map(imageFile));
  let sheets = ["data:sheet/a", "data:sheet/b"];
  const { hooks, calls } = fakePanel({ sheetImages: () => ({ images: sheets, pairs: [] }) });
  c.ui.attachNotebook(hooks);
  c.input.value = "too many";
  c.ui.submit();
  assert.deepEqual(c.sent, []);
  assert.deepEqual(calls.sends, [], "beginSend is not called for a refused send");
  assert.equal(c.input.value, "too many");
  assert.equal(c.ui.attachmentCount(), 7);
  sheets = ["data:sheet/a"];
  c.ui.submit();
  assert.equal(c.sent.length, 1, "exactly 8 images goes through");
  assert.equal(c.sent[0][1].length, 8);
});

test("broken sheet export refuses everything, nothing is sent partially", async () => {
  const c = setup();
  await c.paste([imageFile("tray")]);
  let impl = () => { throw new Error("canvas tainted"); };
  const { hooks, calls } = fakePanel({ sheetImages: () => impl() });
  c.ui.attachNotebook(hooks);
  c.input.value = "keep me";
  c.ui.submit();
  assert.deepEqual(c.sent, []);
  impl = () => ({ images: ["data:sheet/ok", null], pairs: [] });
  c.ui.submit();
  assert.deepEqual(c.sent, [], "a null export is an error, not a skipped sheet");
  impl = () => ({ images: ["data:sheet/ok"], pairs: "oops" });
  c.ui.submit();
  assert.deepEqual(c.sent, []);
  assert.deepEqual(calls.sends, []);
  assert.equal(c.input.value, "keep me");
  assert.equal(c.ui.attachmentCount(), 1);
  impl = () => ({ images: ["data:sheet/ok"], pairs: [] });
  c.ui.submit();
  assert.equal(c.sent.length, 1);
  assert.deepEqual(c.sent[0][1], ["data:image/jpeg;base64,tray", "data:sheet/ok"]);
});

test("beforeSubmit returning false blocks sending the original mid-edit", async () => {
  const c = setup();
  await c.paste([imageFile("original")]);
  let gate = () => false;
  const { hooks, calls } = fakePanel({
    beforeSubmit: () => gate(),
    sheetImages: () => ({ images: ["data:sheet/original", "data:sheet/marked"], pairs: [0] }),
  });
  c.ui.attachNotebook(hooks);
  c.input.value = "send?";
  c.sendButton.click();
  assert.deepEqual(c.sent, [], "the original in the tray is not sent while editing");
  assert.deepEqual(calls.sends, []);
  assert.equal(c.input.value, "send?");
  assert.equal(c.ui.attachmentCount(), 1);
  gate = () => { throw new Error("panel is busy"); };
  c.ui.submit();
  assert.deepEqual(c.sent, [], "a throwing gate also refuses rather than sending");
  gate = () => undefined;
  c.ui.submit();
  assert.equal(c.sent.length, 1, "only strict false blocks");
  assert.deepEqual(c.sent[0][1], [
    "data:image/jpeg;base64,original",
    "data:sheet/original",
    "data:sheet/marked",
  ]);
});

test("pending send blocks resubmit; refusal keeps the draft for another try", async () => {
  const c = setup();
  const { hooks, calls } = fakePanel({
    sheetImages: () => ({ images: ["data:sheet/a"], pairs: [] }),
  });
  c.ui.attachNotebook(hooks);
  c.input.value = "draft text";
  c.ui.submit();
  assert.equal(c.sent.length, 1);
  assert.equal(c.input.value, "draft text", "sheet sends are not cleared locally");
  c.ui.submit();
  assert.equal(c.sent.length, 1, "second submit waits for the first outcome");
  c.sent[0][3].onRefused({ contextId: "chat-1" });
  assert.equal(calls.refused, 1);
  assert.equal(c.input.value, "draft text");
  c.ui.submit();
  assert.equal(c.sent.length, 2, "after refusal the same draft can be sent again");
  c.sent[1][3].onAccepted({ contextId: "chat-1" });
  assert.equal(calls.accepted, 1);
});

test("hasInk drives the Send button, with hasSheet as fallback", async () => {
  const withInk = setup();
  withInk.ui.attachNotebook(fakePanel({
    sheetImages: () => ({ images: ["data:sheet/a"], pairs: [] }),
  }).hooks);
  withInk.ui.refresh();
  assert.equal(withInk.sendButton.disabled, false, "ink alone enables Send on empty text");

  const noInk = setup();
  noInk.ui.attachNotebook(fakePanel({
    hasInk: () => false,
    hasSheet: () => true,
    sheetImages: () => ({ images: ["data:sheet/a"], pairs: [] }),
  }).hooks);
  noInk.ui.refresh();
  assert.equal(noInk.sendButton.disabled, true, "hasInk wins over the legacy hasSheet");
});

test("legacy sheetImage() still sends as the single last image", async () => {
  const c = setup();
  const sends = [];
  c.ui.attachNotebook({
    hasSheet: () => true,
    sheetImage: () => "data:sheet/legacy",
    beginSend: (snap) => {
      sends.push(snap);
      return { onAccepted() {}, onRefused() {} };
    },
  });
  c.ui.refresh();
  assert.equal(c.sendButton.disabled, false);
  c.ui.submit();
  assert.equal(c.sent.length, 1);
  assert.deepEqual(c.sent[0][1], ["data:sheet/legacy"]);
  assert.equal(sends[0].sheetCount, 1);
});

test("sheet thumbnails share the tray with attachments: pencil left, cross right, routed edits, previews never sent", async () => {
  api.uploadFiles = async (files) => ({
    files: files.map((file) => ({
      name: file.name,
      path: `docs/${file.name}`,
      url: `/api/workspace/files/docs/${file.name}`,
    })),
  });
  const c = setup({ uploadsEnabled: true });
  await c.paste([
    imageFile("tray"),
    { name: "notes.txt", type: "text/plain", size: 5, marker: "doc", slice: () => ({ arrayBuffer: async () => new ArrayBuffer(16) }) },
  ]);
  const sheetEdits = [];
  const sheetRemoves = [];
  let sheetItems = [
    { id: "doc-1", src: "data:preview/one", name: "Notebook sheet 1" },
    { id: "doc-2", src: "data:preview/two", name: "Notebook sheet 2" },
    { id: "doc-broken", src: "", name: "Notebook sheet broken" },
    { src: "data:preview/noid", name: "Notebook sheet noid" },
  ];
  const { hooks, calls } = fakePanel({
    sheetImages: () => ({ images: ["data:sheet/marked1", "data:sheet/marked2"], pairs: [] }),
    traySheets: () => sheetItems,
    editSheet: (id) => sheetEdits.push(id),
    removeSheet: (id) => sheetRemoves.push(id),
  });
  c.ui.attachNotebook(hooks);

  // Единая лента: обычная картинка, файл и две миниатюры листов в одном tray;
  // битые элементы хука (без src или без id) в ленту не попадают.
  assert.equal(c.tray.hidden, false);
  assert.equal(c.tray.childNodes.length, 4, "image + file + two sheet thumbs, broken ones filtered out");
  const sheetTray = c.tray.childNodes.slice(2);
  for (const [index, item] of sheetTray.entries()) {
    const [edit, img, remove] = item.childNodes;
    assert.ok(edit.classList.contains("attachment__edit"), `sheet ${index}: pencil first (left)`);
    assert.ok(img.classList.contains("attachment__img"), `sheet ${index}: thumbnail second`);
    assert.ok(remove.classList.contains("attachment__remove"), `sheet ${index}: cross last (right)`);
    assert.equal(srcOf(img), `data:preview/${index === 0 ? "one" : "two"}`);
    assert.equal(edit.getAttribute("aria-label"), `Edit Notebook sheet ${index + 1}`);
    assert.equal(remove.getAttribute("aria-label"), `Remove Notebook sheet ${index + 1}`);
  }

  // Карандаш миниатюры листа открывает правку именно этого документа,
  // клик по самой миниатюре листа — тоже; крестик удаляет именно его.
  sheetTray[0].find("attachment__edit").click();
  sheetTray[1].find("attachment__img").click();
  sheetTray[1].find("attachment__remove").click();
  assert.deepEqual(sheetEdits, ["doc-1", "doc-2"]);
  assert.deepEqual(sheetRemoves, ["doc-2"]);
  assert.deepEqual(calls.edits, [], "sheet pencil never falls through to editAttachment");

  // Отправка одна и штатная: в payload уходят обычная картинка лотка и
  // разметка sheetImages(), а превью миниатюр — ни разу.
  c.input.value = "hi";
  c.ui.submit();
  assert.equal(c.sent.length, 1);
  assert.deepEqual(c.sent[0][1], ["data:image/jpeg;base64,tray", "data:sheet/marked1", "data:sheet/marked2"]);
  c.sent[0][3].onRefused({ contextId: "chat-1" });

  // Пропали листы — пропали и их миниатюры; обычные вложения остаются.
  sheetItems = [];
  c.ui.refreshTray();
  assert.equal(c.tray.childNodes.length, 2, "only the ordinary attachments remain after sheets vanish");
  assert.equal(c.tray.hidden, false);
});

test("sheets alone in an otherwise empty tray keep it visible until they are gone", async () => {
  const c = setup();
  let sheetItems = [{ id: "doc-1", src: "data:preview/one", name: "Notebook sheet 1" }];
  c.ui.attachNotebook(fakePanel({ traySheets: () => sheetItems }).hooks);
  assert.equal(c.tray.hidden, false, "tray shows even with no ordinary attachments");
  assert.equal(c.tray.childNodes.length, 1);
  sheetItems = [];
  c.ui.refreshTray();
  assert.equal(c.tray.childNodes.length, 0);
  assert.equal(c.tray.hidden, true, "empty tray hides again once the last sheet is gone");
});
