/**
 * The dialog that publishes a project (web_chat/js/ui/project-share-dialog.js).
 *
 * What these tests hold the dialog to is the promise the two modes make: a
 * viewer link carries nothing a contributor's link has, a contributor's
 * settings are only on screen while that mode is chosen, and the body that
 * reaches the server is exactly the mode the owner sees.
 */

import { test } from "node:test";
import assert from "node:assert/strict";
import { installFakeDom } from "./fake_dom.mjs";

installFakeDom();

const { openProjectShareDialog, MAX_FILE_MB, MAX_QUOTA_MB, DEFAULT_FILE_MB, DEFAULT_QUOTA_MB } = await import(
  "../apps/web_chat/js/ui/project-share-dialog.js"
);

const tick = () => new Promise((resolve) => setImmediate(resolve));

/** A server that answers each request in turn; every call is kept. */
function serve(...answers) {
  const calls = [];
  const originalFetch = globalThis.fetch;
  globalThis.fetch = async (url, options = {}) => {
    calls.push({ url, method: options.method ?? "GET", body: options.body ? JSON.parse(options.body) : null });
    const answer = answers.length ? answers.shift() : {};
    return { ok: true, status: 200, json: async () => answer };
  };
  calls.restore = () => {
    globalThis.fetch = originalFetch;
  };
  return calls;
}

const project = { id: "p1", title: "Project Alpha" };

async function opened(...answers) {
  const calls = serve(...answers);
  const dialog = openProjectShareDialog({ project });
  await tick();
  await tick();
  return { dialog, calls };
}

const post = (calls) => calls.filter((call) => call.method === "POST");

test("an unpublished project opens as a read-only link with nothing to configure", async () => {
  const { dialog, calls } = await opened({ shared: false });
  try {
    assert.equal(calls[0].url, "/api/projects/p1/share");
    assert.equal(dialog.dataset.mode, "viewer");
    assert.equal(dialog.find("projectShareDialog__contributor").hidden, true);
    assert.equal(dialog.find("projectShareDialog__shared").hidden, true);
    assert.equal(dialog.find("projectShareDialog__status").textContent, "Project is not published yet.");
    // Nothing is created until the owner asks for it.
    assert.equal(dialog.findAll("btn--primary")[0].textContent, "Create link");
    assert.deepEqual(post(calls), []);
  } finally {
    calls.restore();
  }
});

test("a viewer link sends only the read-only promise", async () => {
  const { dialog, calls } = await opened({ shared: false }, { shared: true, token: "t1", path: "/p/t1" });
  try {
    dialog.findAll("btn--primary")[0].click();
    await tick();
    await tick();
    assert.deepEqual(post(calls)[0].body, { mode: "viewer", allow_uploads: false, allow_guest_chat: false });
    assert.deepEqual(post(calls)[0].url, "/api/projects/p1/share");
  } finally {
    calls.restore();
  }
});

test("choosing contributors shows their settings and sends them", async () => {
  const { dialog, calls } = await opened({ shared: false }, { shared: true, token: "t1", path: "/p/t1" });
  try {
    const modes = dialog.find("projectShareDialog__modes");
    assert.equal(dialog.find("projectShareDialog__contributor").hidden, true);

    modes.listeners.change[0]({ target: { value: "contributor" } });
    assert.equal(dialog.dataset.mode, "contributor");
    assert.equal(dialog.find("projectShareDialog__contributor").hidden, false);

    dialog.find("projectShareDialog__invite").value = "  INVITE-123 ";
    dialog.find("projectShareDialog__check").checked = true;
    const limits = dialog.findAll("projectShareDialog__number");
    limits[0].value = "1024";
    limits[1].value = "4096";

    dialog.findAll("btn--primary")[0].click();
    await tick();
    await tick();

    assert.deepEqual(post(calls)[0].body, {
      mode: "contributor",
      allow_uploads: true,
      allow_guest_chat: false,
      max_file_mb: 1024,
      quota_mb: 4096,
      invite_code: "INVITE-123",
    });
  } finally {
    calls.restore();
  }
});

test("going back to viewer drops the contributor flags the screen still holds", async () => {
  const { dialog, calls } = await opened({ shared: false }, { shared: true, token: "t1", path: "/p/t1" });
  try {
    const modes = dialog.find("projectShareDialog__modes");
    modes.listeners.change[0]({ target: { value: "contributor" } });
    dialog.find("projectShareDialog__check").checked = true;
    modes.listeners.change[0]({ target: { value: "viewer" } });

    assert.equal(dialog.find("projectShareDialog__contributor").hidden, true);
    dialog.findAll("btn--primary")[0].click();
    await tick();
    await tick();
    assert.deepEqual(post(calls)[0].body, { mode: "viewer", allow_uploads: false, allow_guest_chat: false });
  } finally {
    calls.restore();
  }
});

test("a file larger than the project's room is a sentence, not a request", async () => {
  const { dialog, calls } = await opened({ shared: false });
  try {
    dialog.find("projectShareDialog__modes").listeners.change[0]({ target: { value: "contributor" } });
    const limits = dialog.findAll("projectShareDialog__number");
    limits[0].value = "20000";
    limits[1].value = "1000";

    dialog.findAll("btn--primary")[0].click();
    await tick();

    assert.deepEqual(post(calls), []);
    const status = dialog.find("projectShareDialog__status");
    assert.equal(status.dataset.tone, "error");
    assert.match(status.textContent, /quota/i);
  } finally {
    calls.restore();
  }
});

test("a published project shows its link, its guests and a way to stop", async () => {
  const { dialog, calls } = await opened({
    shared: true,
    path: "/p/tok-42",
    token: "tok-42",
    mode: "contributor",
    allow_uploads: true,
    allow_guest_chat: true,
    max_file_mb: 10240,
    quota_mb: 102400,
    invite_required: true,
    guests: [{ display_name: "Alice" }, { display_name: "Bob" }],
  });
  try {
    assert.equal(dialog.dataset.mode, "contributor");
    assert.equal(dialog.find("projectShareDialog__shared").hidden, false);
    assert.match(dialog.find("projectShareDialog__link").value, /\/p\/tok-42$/);
    assert.match(dialog.find("projectShareDialog__guests").textContent, /Alice, Bob/);
    assert.equal(dialog.find("projectShareDialog__invite").placeholder, "A code is set; leave empty to keep it");
    assert.equal(dialog.findAll("btn--primary")[0].textContent, "Save changes");
  } finally {
    calls.restore();
  }
});

test("the ceilings are the server's own, and a link starts below them", () => {
  assert.equal(MAX_FILE_MB, 102400);
  assert.equal(MAX_QUOTA_MB, 10485760);
  assert.ok(DEFAULT_FILE_MB <= MAX_FILE_MB);
  assert.ok(DEFAULT_QUOTA_MB <= MAX_QUOTA_MB);
  assert.ok(DEFAULT_FILE_MB <= DEFAULT_QUOTA_MB);
});
