// What the page shows around an image: the model that answered the turn, and a
// picture listed once instead of twice.
//
// The server hands an image to the very first request (web_chat/session.py,
// core.fallback_model) and names the model that answered it with a "model"
// frame (web_chat/observer.py). Here is what the reader sees of that: the chip
// in the message's meta line, a switch marked as one, and the image's line in
// the closing "Attached files:" block folded into the preview above it.

import { test } from "node:test";
import assert from "node:assert/strict";
import { installFakeDom } from "./fake_dom.mjs";
import { isKeptImage, withFiles, withoutPreviews } from "../apps/web_chat/js/lib/files.js";
import { createMessage } from "../apps/web_chat/js/ui/message.js";

installFakeDom();

// attachments.py keeps a picture's own bytes as uploads/image-<stamp>-<id>-<n>.<ext>
const kept = (n, ext = "png") => ({
  name: `image-20260101-120000-abcdef12-${n}.${ext}`,
  path: `uploads/image-20260101-120000-abcdef12-${n}.${ext}`,
  url: `/api/workspace/files/uploads/image-20260101-120000-abcdef12-${n}.${ext}?context=chat-1`,
});
const report = { name: "report.csv", path: "uploads/report.csv",
  url: "/api/workspace/files/uploads/report.csv" };

test("a kept image is told from a document, whatever its folder", () => {
  assert.equal(isKeptImage(kept(1)), true);
  assert.equal(isKeptImage(kept(2, "jpeg")), true);
  assert.equal(isKeptImage(report), false);
  // Only the copy attachments.py writes under uploads/ counts, not a lookalike.
  assert.equal(isKeptImage({ path: "uploads/picture.png" }), false);
  assert.equal(isKeptImage({ path: "notes/uploads/image-20260101-120000-abcdef12-1.png" }), false);
  assert.equal(isKeptImage({ path: "uploads/image-20260101-120000-ABCDEF12-1.png" }), false);
});

test("one line goes per preview, and nothing is dropped without a preview", () => {
  const files = [report, kept(1), kept(2)];
  assert.deepEqual(withoutPreviews(files, 0), files); // no preview: every line stays
  assert.deepEqual(withoutPreviews(files, 1), [report, kept(2)]);
  assert.deepEqual(withoutPreviews(files, 2), [report]);
  assert.deepEqual(withoutPreviews(files, 5), [report]); // more previews than image lines
  assert.deepEqual(withoutPreviews([report], 3), [report]); // a document always keeps its row
  assert.deepEqual(withoutPreviews(files, "2"), [report]); // a count that arrives as text
});

test("a message that shows an image does not list the same image as a file", () => {
  const image = kept(1);
  const content = withFiles("what is this?", [report, image]);
  const message = createMessage({ role: "user", content, messageId: "u1", images: [image.url] });

  const rows = message.el.findAll("msgFile").map((node) => node.getAttribute("href"));
  assert.deepEqual(rows, [report.url]); // the picture is the preview above, not a second row
  assert.equal(message.el.find("msg__files").hidden, false);
  // The agent still reads the picture's workspace path from the message.
  assert.ok(message.text.includes(image.path));
});

test("an image with no preview keeps its row", () => {
  const image = kept(1);
  const message = createMessage({ role: "user", content: withFiles("look", [image]), messageId: "u2" });
  assert.deepEqual(message.el.findAll("msgFile").map((node) => node.getAttribute("href")), [image.url]);
  // Nothing to show in its place means the line is not hidden.
  assert.equal(message.el.find("msg__files").hidden, false);
});

test("the model that answered is named beside the author, and a switch says so", () => {
  const message = createMessage({ role: "assistant", content: "A green square.", messageId: "a1" });
  const chip = message.el.find("msg__model");
  assert.equal(chip.hidden, true); // nothing to say until the server names one

  message.setModel("glm-4.6");
  assert.equal(chip.hidden, false);
  assert.equal(chip.textContent, "glm-4.6");
  assert.equal(chip.classList.contains("is-switched"), false);
  assert.match(chip.title, /The model that answered this turn: glm-4\.6/);

  // The first model could not take the request (a picture it does not see, a
  // route that failed) and the chain moved on: that is shown, not hidden.
  message.setModel("gpt-5", "glm-4.6");
  assert.equal(chip.textContent, "gpt-5");
  assert.equal(chip.classList.contains("is-switched"), true);
  assert.match(chip.title, /after glm-4\.6 could not take this request/);

  // A frame that names the model it already runs on is no switch.
  message.setModel("gpt-5", "gpt-5");
  assert.equal(chip.classList.contains("is-switched"), false);

  message.setModel("");
  assert.equal(chip.hidden, true);
  assert.equal(chip.title, "");
});
