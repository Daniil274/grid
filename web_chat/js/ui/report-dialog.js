/**
 * "Report a bug or an idea": one textarea, no type switch.
 *
 * The dialog is the same everywhere on the site - under an answer, from the
 * bug button in a header, from an error toast or from the early-version
 * notice - and it always asks the same thing: what happened, or what would
 * you change. The triage agents (web_chat/review) decide on their own whether
 * it is a bug, an idea, a UX problem or a question; the reader never has to.
 *
 * A report filed from a page (not under an answer) also carries the page's
 * address and the last errors the browser saw, so the agents have something
 * to read beyond the note. A native <dialog>: focus stays inside, Escape
 * closes it.
 */

import { h, icon } from "../lib/dom.js";
import { api } from "../net/api.js";
import { ICONS } from "./icons.js";
import { onErrorReport, toast } from "./toast.js";

const MAX_NOTE = 2000;
/** How many of the browser's last errors a report carries. */
const MAX_ERRORS = 20;
const MAX_ERROR_LENGTH = 400;

const NOTES = {
  title: "Сообщить о баге или идее",
  hint:
    "Напишите, что случилось или что хотелось бы улучшить: ошибка, пожелание, идея или непонятное место. "
    + "Агент сам определит, к какому типу это относится.",
  placeholder: "Что случилось или что хотелось бы изменить…",
  consent:
    "Отчёт увидит администратор сервера вместе с техническими данными, которые агент соберёт сам "
    + "(страница, последние ошибки браузера, ход чата — если отчёт про конкретный ответ). "
    + "Секреты вырезаются перед сохранением.",
};

/* -- what the browser recorded ------------------------------------------------ */
/** The last errors of this page: a ring buffer, oldest dropped first. */
const clientErrors = [];

/** @param {string} message */
export function recordClientError(message) {
  const text = String(message ?? "").trim().replace(/\s+/g, " ");
  if (!text) return;
  const at = new Date().toISOString().slice(11, 19);
  clientErrors.push(`${at} ${text}`.slice(0, MAX_ERROR_LENGTH));
  while (clientErrors.length > MAX_ERRORS) clientErrors.shift();
}

/** A copy of the recent errors, for the report. */
export function getClientErrors() {
  return [...clientErrors];
}

if (typeof window !== "undefined") {
  window.addEventListener("error", (event) => {
    const where = event.filename ? ` (${event.filename}:${event.lineno ?? 0})` : "";
    recordClientError(`${event.message || "Script error"}${where}`);
  });
  window.addEventListener("unhandledrejection", (event) => {
    const reason = event.reason;
    recordClientError(`Unhandled rejection: ${reason?.message ?? String(reason ?? "")}`);
  });
}

/* -- the dialog ---------------------------------------------------------------- */
/**
 * @param {object} options
 *   send files the report; a rejection is shown in the dialog, which stays open
 * @param {(note: string) => Promise<void>} options.send
 * @param {string} [options.title]
 * @param {string} [options.hint]
 * @param {string} [options.placeholder]
 * @param {string} [options.consent] what the reader is told before sending
 * @param {string} [options.initialNote] text already in the field
 * @returns {HTMLDialogElement} the open dialog; it removes itself once closed
 */
export function openReportDialog({ send, title = NOTES.title, hint = NOTES.hint, placeholder = NOTES.placeholder, consent = NOTES.consent, initialNote = "" }) {
  const note = h("textarea.reportDialog__note", {
    rows: 5,
    maxLength: MAX_NOTE,
    placeholder,
    "aria-label": "Что случилось",
  });
  note.value = initialNote;
  const status = h("p.reportDialog__status", { role: "status" });
  const submit = h("button.btn.btn--primary", { type: "submit", text: "Отправить" });
  const cancel = h("button.btn.btn--ghost", { type: "button", text: "Отмена" });

  const form = h(
    "form.reportDialog__form",
    { method: "dialog" },
    h("h2.reportDialog__title", { text: title }),
    h("p.reportDialog__hint", { text: hint }),
    note,
    h("p.reportDialog__consent", { text: consent }),
    status,
    h("div.reportDialog__actions", {}, cancel, submit),
  );
  const dialog = h("dialog.reportDialog", { "aria-label": title }, form);

  cancel.addEventListener("click", () => dialog.close());
  dialog.addEventListener("close", () => dialog.remove());
  form.addEventListener("submit", async (event) => {
    event.preventDefault();
    const text = note.value.trim();
    if (!text) {
      status.dataset.tone = "";
      status.textContent = "Напишите хотя бы пару слов о том, что случилось.";
      note.focus();
      return;
    }
    submit.disabled = true;
    status.dataset.tone = "";
    status.textContent = "Отправляем…";
    try {
      await send(text);
      dialog.close();
    } catch (error) {
      status.dataset.tone = "error";
      status.textContent = error?.message ?? "Отчёт не ушёл. Попробуйте ещё раз.";
      submit.disabled = false;
    }
  });

  document.body.append(dialog);
  dialog.showModal();
  note.focus();
  return dialog;
}

/**
 * The site's own report: a bug, an idea or a question about the page on screen.
 * With `contextId` (and optionally `messageId`) it is about that conversation
 * or that answer; without it, the triage agents get the page and the errors.
 */
export function openBugReport({ contextId = "", messageId = "", initialNote = "", page = "" } = {}) {
  return openReportDialog({
    initialNote,
    send: async (note) => {
      await api.submitReport({
        note,
        contextId,
        messageId: contextId ? messageId : "",
        page: page || `${location.pathname}${location.search}`,
        // The page's own title names the screen even when the address is
        // behind a proxy prefix (/grid/...), which the triage agents must not
        // mistake for a route of the site.
        pageTitle: document.title,
        clientErrors: getClientErrors(),
      });
      toast("Спасибо! Отчёт отправлен агенту на разбор", { tone: "success" });
    },
  });
}

/**
 * Wire every bug button on the page: a node marked `data-bug-report` (the id
 * `bug-report-btn` / `open-bug-report` counts too) opens the report dialog.
 * An icon the markup asked for with `data-icon` is left to whoever paints
 * icons; otherwise the bug glyph is put in here.
 *
 * @param {{scope?: ParentNode}} [options]
 */
export function bindBugReportTriggers({ scope = document } = {}) {
  const nodes = scope.querySelectorAll("[data-bug-report], #bug-report-btn, #open-bug-report");
  for (const node of nodes) {
    // Markup may name the glyph (`data-icon="bug"`) for whoever paints icons;
    // a page without that pass gets it here instead.
    if (!node.querySelector("svg")) {
      node.prepend(icon(ICONS.bug, { size: Number(node.dataset.iconSize) || 15 }));
      delete node.dataset.icon;
    }
    if (node.dataset.bugBound) continue;
    node.dataset.bugBound = "1";
    node.addEventListener("click", (event) => {
      event?.preventDefault?.();
      openBugReport();
    });
  }
  return nodes.length;
}

/** An error toast's bug button files that error, opened on the page's own dialog. */
onErrorReport((text) => openBugReport({ initialNote: `Что случилось:\n${text}\n\nЧто я делал(а):\n` }));
