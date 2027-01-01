/**
 * Publishing a project: the link a guest opens, and what they may do with it.
 *
 * A project is a folder of files, its media and its chats. Publishing it
 * (web_chat/project_share_api.py) does not copy anything: `/p/{token}` serves
 * the project's own space, and the two modes of the link are two different
 * promises:
 *
 * - **Viewer** - read only. The folder tree, the media player at the file's own
 *   quality and the chats as they are. Nobody joins, nobody writes, no byte is
 *   accepted.
 * - **Contributor** - guests of the project. Files one at a time through the
 *   resumable uploader, folders of their own (`docs/notes`), and the project's
 *   chats to write in. An invite code is optional; the limits of the file and
 *   of the space are the owner's.
 *
 * The dialog therefore shows a settings block for *one* mode at a time: an
 * invite code or a quota means nothing on a read-only link, and a switch to
 * Viewer sends the contributor flags off with it, so a stored link can never
 * claim to be read-only while still accepting writes.
 *
 * Everything the server answers is shown as it is; every failure is a sentence
 * in the dialog, not a silent no-op.
 */

import { h } from "../lib/dom.js";
import { api } from "../net/api.js";
import { copyText, toast } from "./toast.js";

/**
 * The ceilings a link may be raised to, as the server declares them
 * (`MAX_SHARE_FILE_MB` / `MAX_SHARE_QUOTA_MB` in web_chat/project_share_api.py,
 * themselves the bounds of `schemas.schemas.UploadsPolicy`), and the smaller
 * values a link starts with.
 */
export const MAX_FILE_MB = 102400;
export const MAX_QUOTA_MB = 10485760;
export const DEFAULT_FILE_MB = 32 * 1024;
export const DEFAULT_QUOTA_MB = 1024 * 1024;

/** `1024` -> `"1 GB"`: a bound as a person reads it. */
const gigabytes = (mb) => {
  const value = Number(mb);
  if (!Number.isFinite(value) || value <= 0) return "";
  const gb = value / 1024;
  return `${Number.isInteger(gb) ? gb : gb.toFixed(1)} GB`;
};

const absolute = (path) => {
  if (!path) return "";
  try {
    return new URL(path, globalThis.location?.origin ?? "http://localhost").href;
  } catch {
    return path;
  }
};

const clamp = (value, smallest, largest, fallback) => {
  const number = Number(value);
  if (!Number.isFinite(number)) return fallback;
  return Math.max(smallest, Math.min(largest, Math.round(number)));
};

const plural = (count, one, many) => `${count} ${count === 1 ? one : many}`;

/**
 * @param {object} options
 * @param {{id: string, title?: string}} options.project the project to publish
 * @returns {HTMLDialogElement} the open dialog; it removes itself once closed
 */
export function openProjectShareDialog({ project }) {
  const title = project?.title || "Project";
  const projectId = project?.id;

  const state = {
    shared: false,
    path: "",
    token: "",
    mode: "viewer",
    allow_uploads: false,
    allow_guest_chat: false,
    invite_required: false,
    max_file_mb: DEFAULT_FILE_MB,
    quota_mb: DEFAULT_QUOTA_MB,
    guests: [],
    updated_at: "",
  };
  let busy = false;
  let mutated = false;

  // -- the mode of the link --------------------------------------------------
  const modeInput = (value, heading, description) => {
    const input = h("input.projectShareDialog__radio", { type: "radio", name: "project-share-mode", value });
    const label = h(
      "label.projectShareDialog__mode",
      { dataset: { mode: value } },
      input,
      h("span.projectShareDialog__modeText", {}, h("strong", { text: heading }), h("span.projectShareDialog__modeHint", { text: description })),
    );
    // The radio itself travels with the label, so a repaint never has to look
    // one up by its classes again.
    label.input = input;
    return label;
  };
  const viewerMode = modeInput("viewer", "Viewer (Read & Watch only)", "Can read files and chats and watch video at original quality. Cannot change anything.");
  const contributorMode = modeInput(
    "contributor",
    "Contributor (Files & Chat)",
    "Can upload files, create folders, and participate in project chats.",
  );
  const modeGroup = h("div.projectShareDialog__modes", { role: "radiogroup", "aria-label": "Who the link is for" }, viewerMode, contributorMode);

  // -- what a contributor may do (hidden on a viewer link) -------------------
  const invite = h("input.control.projectShareDialog__invite", {
    type: "text",
    maxlength: 200,
    autocomplete: "off",
    spellcheck: "false",
    placeholder: "Leave empty for a link anyone may join",
    "aria-label": "Invite code",
  });
  const uploads = h("input.projectShareDialog__check", { type: "checkbox" });
  const guestChat = h("input.projectShareDialog__check", { type: "checkbox" });
  const maxFile = h("input.control.projectShareDialog__number", {
    type: "number",
    min: "1",
    max: String(MAX_FILE_MB),
    step: "1",
    "aria-label": "Largest file, MB",
  });
  const quota = h("input.control.projectShareDialog__number", {
    type: "number",
    min: "1",
    max: String(MAX_QUOTA_MB),
    step: "1",
    "aria-label": "Project quota, MB",
  });

  const contributor = h(
    "fieldset.projectShareDialog__contributor",
    {},
    h("legend.projectShareDialog__legend", { text: "What contributors may do" }),
    h(
      "label.projectShareDialog__field",
      {},
      h("span.projectShareDialog__label", { text: "Invite code (optional)" }),
      invite,
      h("span.projectShareDialog__note", {
        text: "With a code, only the people you told it to can join. Clearing it lets anyone with the link in.",
      }),
    ),
    h(
      "label.projectShareDialog__toggle",
      {},
      uploads,
      h("span", {}, h("strong", { text: "Allow uploads" }), h("span.projectShareDialog__note", { text: `Up to ${gigabytes(MAX_FILE_MB)} a file, sent in resumable chunks: a dropped connection resumes where it stopped.` })),
    ),
    h(
      "label.projectShareDialog__toggle",
      {},
      guestChat,
      h("span", {}, h("strong", { text: "Allow guest chat" }), h("span.projectShareDialog__note", { text: "Guests represent themselves by name and write in the project's chats." })),
    ),
    h(
      "div.projectShareDialog__limits",
      {},
      h("label.projectShareDialog__field", {}, h("span.projectShareDialog__label", { text: "Largest file, MB" }), maxFile),
      h("label.projectShareDialog__field", {}, h("span.projectShareDialog__label", { text: "Project quota, MB" }), quota),
    ),
  );

  // -- the link --------------------------------------------------------------
  const linkInput = h("input.control.projectShareDialog__link", {
    type: "text",
    readonly: true,
    spellcheck: "false",
    "aria-label": "Public link",
  });
  const linkRow = h("div.projectShareDialog__linkRow", {}, linkInput);
  const openLink = h("a.btn.btn--ghost", {
    href: "#",
    target: "_blank",
    rel: "noopener noreferrer",
    text: "Open",
  });
  const guestsLine = h("p.projectShareDialog__guests");
  const shared = h("section.projectShareDialog__shared", { hidden: true }, linkRow, h("div.projectShareDialog__linkActions", {}, openLink), guestsLine);

  const status = h("p.projectShareDialog__status", { role: "status", "aria-live": "polite" });
  const publish = h("button.btn.btn--primary", { type: "submit", text: "Create link" });
  const copy = h("button.btn.btn--ghost", { type: "button", text: "Copy link", hidden: true });
  const rotate = h("button.btn.btn--ghost", { type: "button", text: "Rotate link", hidden: true });
  const stop = h("button.btn.btn--danger", { type: "button", text: "Stop sharing", hidden: true });
  const cancel = h("button.btn.btn--ghost", { type: "button", text: "Close" });

  const dialog = h(
    "dialog.projectShareDialog",
    { "aria-label": `Share “${title}”` },
    h(
      "form.projectShareDialog__form",
      { method: "dialog" },
      h("h2.projectShareDialog__heading", { text: "Share project" }),
      h("p.projectShareDialog__hint", { text: title }),
      h("p.projectShareDialog__hint", {
        text:
          "The link opens the project's own files and chats - nothing is copied. " +
          "Stop sharing at any time and the link stops answering at once.",
      }),
      modeGroup,
      contributor,
      shared,
      status,
      h("div.projectShareDialog__actions", {}, stop, rotate, copy, cancel, publish),
    ),
  );

  // -- painting --------------------------------------------------------------
  const busyWith = (label) => {
    busy = true;
    for (const node of [publish, copy, rotate, stop]) node.disabled = true;
    status.dataset.tone = "";
    status.textContent = label;
  };

  const settled = () => {
    busy = false;
    publish.disabled = false;
    publish.textContent = state.shared ? "Save changes" : "Create link";
    copy.hidden = !state.shared;
    rotate.hidden = !state.shared;
    stop.hidden = !state.shared;
    copy.disabled = !state.shared;
    rotate.disabled = !state.shared;
    stop.disabled = !state.shared;
  };

  /** Only the fields of the chosen mode exist on screen, and only those are sent. */
  const paintMode = () => {
    const hosting = state.mode === "contributor";
    viewerMode.input.checked = !hosting;
    contributorMode.input.checked = hosting;
    contributor.hidden = !hosting;
    dialog.dataset.mode = state.mode;
  };

  const paint = () => {
    paintMode();
    invite.value = "";
    invite.placeholder = state.invite_required
      ? "A code is set; leave empty to keep it"
      : "Leave empty for a link anyone may join";
    uploads.checked = state.allow_uploads;
    guestChat.checked = state.allow_guest_chat;
    maxFile.value = String(state.max_file_mb);
    quota.value = String(state.quota_mb);
    shared.hidden = !state.shared;
    if (state.shared) {
      const url = absolute(state.path);
      linkInput.value = url;
      openLink.href = state.path || "#";
      guestsLine.textContent = state.guests?.length
        ? `${plural(state.guests.length, "guest joined", "guests joined")}: ` +
          state.guests.map((guest) => guest.display_name).join(", ")
        : "Nobody has joined yet.";
    }
    settled();
  };

  const failure = (error) => {
    status.dataset.tone = "error";
    status.textContent = error?.message || "The link could not be saved.";
    settled();
  };

  const apply = (answer) => {
    state.shared = Boolean(answer?.shared);
    state.path = answer?.path || "";
    state.token = answer?.token || "";
    state.mode = answer?.mode || "viewer";
    state.allow_uploads = Boolean(answer?.allow_uploads);
    state.allow_guest_chat = Boolean(answer?.allow_guest_chat);
    state.invite_required = Boolean(answer?.invite_required);
    state.max_file_mb = Number(answer?.max_file_mb) || DEFAULT_FILE_MB;
    state.quota_mb = Number(answer?.quota_mb) || DEFAULT_QUOTA_MB;
    state.guests = answer?.guests ?? [];
    state.updated_at = answer?.updated_at || "";
  };

  /** The body of this mode: a viewer link carries nothing a contributor has. */
  const body = () => {
    if (state.mode !== "contributor") {
      return { mode: "viewer", allow_uploads: false, allow_guest_chat: false };
    }
    const largest = clamp(maxFile.value, 1, MAX_FILE_MB, state.max_file_mb);
    const room = clamp(quota.value, 1, MAX_QUOTA_MB, state.quota_mb);
    if (largest > room) throw new Error("A file cannot be larger than the project's quota.");
    const code = invite.value.trim();
    return {
      mode: "contributor",
      allow_uploads: uploads.checked,
      allow_guest_chat: guestChat.checked,
      max_file_mb: largest,
      quota_mb: room,
      // Omitted keeps the code the link has; empty removes it.
      ...(code ? { invite_code: code } : {}),
    };
  };

  // -- actions ---------------------------------------------------------------
  modeGroup.addEventListener("change", (event) => {
    const chosen = event.target?.value;
    if (chosen !== "viewer" && chosen !== "contributor") return;
    state.mode = chosen;
    if (chosen === "viewer") {
      state.allow_uploads = false;
      state.allow_guest_chat = false;
    }
    paint();
    status.dataset.tone = "";
    status.textContent =
      chosen === "viewer"
        ? "Read-only link: files, video and chats."
        : "Contributors can upload files and write in the project chats.";
  });

  const save = async (extra = {}, message = "") => {
    if (busy) return;
    let payload;
    try {
      payload = { ...body(), ...extra };
    } catch (error) {
      failure(error);
      return;
    }
    mutated = true;
    busyWith(state.shared ? "Saving the link…" : "Publishing the project…");
    try {
      apply(await api.saveProjectShare(projectId, payload));
      paint();
      status.dataset.tone = "";
      status.textContent = message || "Link saved.";
      if (!state.shared) toast("Project published", { tone: "success" });
    } catch (error) {
      failure(error);
    }
  };

  publish.addEventListener("click", (event) => {
    event.preventDefault();
    void save();
  });

  copy.addEventListener("click", () => {
    if (state.shared) void copyText(linkInput.value, "Link copied");
  });

  rotate.addEventListener("click", () => {
    if (busy) return;
    if (!confirm("Rotate the link? The old address stops working and everyone with it sees nothing.")) return;
    void save({ rotate: true }, "A new link was created; the old one no longer works.");
  });

  stop.addEventListener("click", async () => {
    if (busy) return;
    if (!confirm(`Stop sharing “${title}”? The link will stop working at once.`)) return;
    mutated = true;
    busyWith("Stopping…");
    try {
      await api.revokeProjectShare(projectId);
      state.shared = false;
      state.path = "";
      state.token = "";
      state.guests = [];
      paint();
      status.dataset.tone = "";
      status.textContent = "Sharing stopped. The old link no longer answers.";
      toast("Sharing stopped", { tone: "success" });
    } catch (error) {
      failure(error);
    }
  });

  cancel.addEventListener("click", () => (typeof dialog.close === "function" ? dialog.close() : dialog.remove()));
  dialog.addEventListener("close", () => dialog.remove());
  dialog.addEventListener("cancel", () => dialog.remove());
  dialog.querySelector("form")?.addEventListener("submit", (event) => event.preventDefault());

  document.body.append(dialog);
  // A modal where the platform has one; a page under Node's fake DOM (the
  // tests) just gets an open dialog.
  if (typeof dialog.showModal === "function") dialog.showModal();
  else dialog.open = true;
  paint();
  status.textContent = "Checking the link…";
  api
    .getProjectShare(projectId)
    .then((answer) => {
      if (mutated || !dialog.open) return;
      apply(answer);
      paint();
      status.dataset.tone = "";
      status.textContent = state.shared ? "Project is published." : "Project is not published yet.";
    })
    .catch((error) => {
      if (mutated || !dialog.open) return;
      failure(error);
    });
  return dialog;
}
