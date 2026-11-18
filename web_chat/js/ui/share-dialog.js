/**
 * The share dialog: publish a chat as a read-only page, copy its link, refresh
 * the copy or stop sharing.
 *
 * A shared chat is a snapshot (web_chat.shares): the recipient reads the
 * messages as they were published, cannot continue them and never reaches the
 * agent or the workspace. "Update shared copy" is therefore a deliberate act,
 * not something that happens when the chat goes on.
 */

import { h } from "../lib/dom.js";
import { api } from "../net/api.js";
import { copyText, toast } from "./toast.js";

const absolute = (path) => {
  try {
    return new URL(path, globalThis.location?.origin ?? "http://localhost").href;
  } catch {
    return path;
  }
};

/**
 * @param {object} options
 * @param {{id: string, title?: string}} options.conversation the chat to share
 * @returns {HTMLDialogElement} the open dialog; it removes itself once closed
 */
export function openShareDialog({ conversation }) {
  const title = conversation.title || "New chat";
  const heading = h("h2.shareDialog__heading", { text: "Share chat" });
  const hint = h("p.shareDialog__hint", {
    text:
      "Publishing makes a read-only copy at a private link, with the same messages and tool calls " +
      "as this chat. Anyone with the link can read it; they cannot continue the chat, send messages, " +
      "edit or fork it, or see your files and workspace.",
  });
  const status = h("p.shareDialog__status", { role: "status", "aria-live": "polite" });
  const linkInput = h("input.control", {
    type: "text",
    readonly: true,
    "aria-label": "Public link",
    spellcheck: "false",
  });
  const linkRow = h("div.shareDialog__linkRow", {}, linkInput);
  linkRow.hidden = true;

  const copy = h("button.btn.btn--ghost", { type: "button", text: "Copy link" });
  const open = h("a.btn.btn--ghost", { href: "#", target: "_blank", rel: "noopener noreferrer", text: "Open" });
  const refresh = h("button.btn.btn--ghost", { type: "button", text: "Update shared copy" });
  const stop = h("button.btn.btn--danger", { type: "button", text: "Stop sharing" });
  const publish = h("button.btn.btn--primary", { type: "submit", text: "Create link" });
  const cancel = h("button.btn.btn--ghost", { type: "button", text: "Close" });

  const actions = h("div.shareDialog__actions", {}, stop, refresh, copy, open, cancel, publish);
  const form = h(
    "form.shareDialog__form",
    { method: "dialog" },
    heading,
    h("p.shareDialog__hint", { text: `“${title}”` }),
    hint,
    linkRow,
    status,
    actions,
  );
  const dialog = h("dialog.shareDialog", { "aria-label": `Share “${title}”` }, form);

  let state = { shared: false, path: "", updated_at: "" };
  let busy = false;

  const busyWith = (label) => {
    busy = true;
    for (const node of [copy, refresh, stop, publish]) if (node.tagName === "BUTTON") node.disabled = true;
    status.dataset.tone = "";
    status.textContent = label;
  };
  const settled = () => {
    busy = false;
    publish.disabled = false;
    stop.disabled = !state.shared;
    refresh.disabled = !state.shared;
    copy.disabled = !state.shared;
    open.hidden = !state.shared;
  };

  const paint = ({ quiet = false } = {}) => {
    linkRow.hidden = !state.shared;
    if (state.shared) {
      linkInput.value = absolute(state.path);
      open.href = state.path || "#";
      publish.hidden = true;
      stop.hidden = false;
      refresh.hidden = false;
      copy.hidden = false;
      if (!quiet) {
        status.dataset.tone = "";
        status.textContent = state.updated_at
          ? `Published; this copy is from ${new Date(state.updated_at).toLocaleString()}.`
          : "Published.";
      }
    } else {
      linkInput.value = "";
      publish.hidden = false;
      stop.hidden = true;
      refresh.hidden = true;
      copy.hidden = true;
      open.hidden = true;
      if (!quiet) status.textContent = "";
    }
    settled();
  };

  const failure = (error) => {
    status.dataset.tone = "error";
    status.textContent = error?.message || "Sharing failed. Please try again.";
    settled();
  };

  let mutated = false;
  publish.addEventListener("click", async (event) => {
    event.preventDefault();
    if (busy) return;
    mutated = true;
    busyWith("Publishing…");
    try {
      state = await api.shareConversation(conversation.id);
      paint({ quiet: true });
      status.dataset.tone = "";
      status.textContent = "Link created. Anyone with it can read this copy.";
      void copyText(linkInput.value, "Link copied");
    } catch (error) {
      failure(error);
    }
  });

  refresh.addEventListener("click", async () => {
    if (busy) return;
    mutated = true;
    busyWith("Updating the shared copy…");
    try {
      state = await api.shareConversation(conversation.id, true);
      paint({ quiet: true });
      status.dataset.tone = "";
      status.textContent = "The shared copy now has the latest messages.";
    } catch (error) {
      failure(error);
    }
  });

  stop.addEventListener("click", async () => {
    if (busy) return;
    if (!confirm(`Stop sharing “${title}”? The link will stop working.`)) return;
    mutated = true;
    busyWith("Stopping…");
    try {
      await api.stopSharingConversation(conversation.id);
      state = { shared: false, path: "", updated_at: "" };
      paint({ quiet: true });
      status.dataset.tone = "";
      status.textContent = "Sharing stopped. The old link no longer works.";
      toast("Sharing stopped", { tone: "success" });
    } catch (error) {
      failure(error);
    }
  });

  copy.addEventListener("click", () => {
    if (state.shared) void copyText(linkInput.value, "Link copied");
  });
  cancel.addEventListener("click", () => dialog.close());
  dialog.addEventListener("close", () => dialog.remove());
  form.addEventListener("submit", (event) => event.preventDefault());

  document.body.append(dialog);
  dialog.showModal();
  paint({ quiet: true });
  status.textContent = "Checking…";
  api
    .conversationShare(conversation.id)
    .then((answer) => {
      if (mutated || !dialog.open) return;
      state = answer;
      paint();
    })
    .catch((error) => { if (!mutated && dialog.open) failure(error); });
  return dialog;
}
