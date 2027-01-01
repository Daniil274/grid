/**
 * A published chat, rendered with the chat's own components.
 *
 * The page is read-only by construction: it builds a transcript with no
 * callback for editing, deleting, forking, continuing, reporting or sending,
 * and it never opens a socket. The messages keep their full shape - reasoning,
 * tool calls and results, presented interfaces - because the transcript reads
 * the same stored message objects the chat does. The one interaction that
 * stays is the chat's own view switch between segmented and combined work.
 *
 * The snapshot is fetched once; when its link is stopped the request answers
 * 404 and the page says so instead of showing a stale copy.
 */

import { $ } from "./lib/dom.js";
import { createTranscript } from "./ui/transcript.js";
import { applyStoredTheme, createThemeToggle } from "./ui/theme.js";

const WORK_MODE_KEY = "grid.chat.work-mode";
const CHILD_MESSAGES_OUTSIDE_KEY = "grid.chat.child-messages-outside";

function readWorkMode() {
  try {
    return globalThis.localStorage?.getItem(WORK_MODE_KEY) === "combined" ? "combined" : "segmented";
  } catch {
    return "segmented";
  }
}

function readChildMessagesOutside() {
  try {
    return globalThis.localStorage?.getItem(CHILD_MESSAGES_OUTSIDE_KEY) !== "0";
  } catch {
    return true;
  }
}

function writeWorkMode(mode) {
  try {
    globalThis.localStorage?.setItem(WORK_MODE_KEY, mode);
  } catch {
    /* Storage is optional. */
  }
}

/** The token in `/s/<token>`; anything else is not a share page. */
function tokenFromPath() {
  const match = /^\/s\/([A-Za-z0-9_-]+)\/?$/.exec(globalThis.location?.pathname ?? "");
  return match ? match[1] : null;
}

function showError(message) {
  const loading = $("#share-loading");
  if (loading) loading.hidden = true;
  const error = $("#share-error");
  if (!error) return;
  if (message) {
    const note = error.querySelector("p");
    if (note) note.textContent = message;
  }
  error.hidden = false;
  $("#share-title").textContent = "Link not available";
  $("#share-meta").textContent = "";
}

function mountTheme() {
  applyStoredTheme();
  const button = $("#theme-toggle");
  if (!button) return;
  createThemeToggle(button);
}

async function main() {
  mountTheme();
  const token = tokenFromPath();
  if (!token) {
    showError("This address is not a shared chat.");
    return;
  }

  let workMode = readWorkMode();
  let childMessagesOutside = readChildMessagesOutside();
  const transcript = createTranscript({
    container: $("#chat-scroll"),
    emptyState: $("#share-welcome"),
    jumpButton: $("#jump-latest"),
    executionMode: workMode,
    readOnly: true,
    // A view preference, not a change to the chat: the same switch the
    // conversation has, and the same remembered choice.
    onExecutionModeToggle: () => {
      workMode = workMode === "combined" ? "segmented" : "combined";
      writeWorkMode(workMode);
      transcript.setExecutionMode(workMode);
    },
    childMessagesOutside,
    // The same remembered choice as in the conversation.
    onChildMessagesOutsideToggle: () => {
      childMessagesOutside = !childMessagesOutside;
      try { globalThis.localStorage?.setItem(CHILD_MESSAGES_OUTSIDE_KEY, childMessagesOutside ? "1" : "0"); } catch { /* Storage is optional. */ }
      transcript.setChildMessagesOutside(childMessagesOutside);
    },
  });

  let payload;
  try {
    const answer = await fetch(`/api/public/shares/${encodeURIComponent(token)}`, { cache: "no-store" });
    if (!answer.ok) {
      showError(
        answer.status === 404
          ? "The chat was not shared, or its owner stopped sharing it. Ask them for a new link."
          : "The shared chat could not be loaded. Please try again.",
      );
      return;
    }
    payload = await answer.json();
  } catch {
    showError("The shared chat could not be loaded. Check your connection and try again.");
    return;
  }

  const snapshot = payload?.document ?? {};
  const messages = Array.isArray(snapshot.messages) ? snapshot.messages : [];
  const title = snapshot.title || "Shared chat";
  document.title = `${title} · Grid`;
  $("#share-title").textContent = title;
  const loading = $("#share-loading");
  if (loading) loading.remove();
  $("#share-error")?.remove();
  transcript.render(messages, { loadStep: null, reveal: true });
}

void main();
