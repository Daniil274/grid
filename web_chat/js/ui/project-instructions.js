/**
 * Панель инструкций проекта: правила пользователя, действующие агентские
 * инструкции, предложения агента на ревью, история и восстановление.
 *
 * Контракт сервера (web_chat/js/net/api.js):
 *   GET  /api/projects/{id}/instructions
 *     -> {revision, user_text, agent_text, proposals[], history[]}
 *   POST /api/projects/{id}/instructions
 *     {base_revision, action: "save"|"accept"|"reject"|"restore",
 *      user_text?, proposal_id?, target_revision?} -> тот же объект
 *
 * Правила панели:
 * - Правится только блок пользователя; агентский блок показывается как есть.
 * - Предложение показывается парой «до/после»: действующий агентский текст
 *   рядом с предлагаемым содержимым (accept заменяет агентский блок).
 * - Черновик защищён: несохранённый текст не теряется при конфликте 409,
 *   при закрытии (confirm), при попытке принять/отклонить/восстановить
 *   поверх несохранённого и при перезагрузке страницы (beforeunload).
 * - Изменения вступают в силу со следующего запроса основного чата.
 */

import { h, replace } from "../lib/dom.js";
import { api } from "../net/api.js";

/** Жёсткий предел сервера на каждый текстовый блок. */
export const MAX_INSTRUCTIONS_CHARS = 4000;

// -- Локализация ---------------------------------------------------------------
// В остальном UI общий i18n отсутствует, поэтому панель несёт свой словарь
// en/ru и выбирает язык из явного параметра, затем из языка браузера.

const STRINGS = {
  en: {
    title: (name) => `Project instructions${name ? ` — ${name}` : ""}`,
    heading: "Project instructions",
    intro:
      "Rules for this project's chats. Changes apply from the next request in the main chat.",
    myInstructions: "My instructions",
    myHint:
      "What you tell the agent to follow in this project. Only you edit this text.",
    myPlaceholder: "e.g. Answer in Russian; keep code comments in Russian…",
    agentInstructions: "Agent instructions (in effect)",
    agentHint: "The agent instructions currently in effect. Read-only.",
    empty: "(empty)",
    proposals: "Proposals",
    proposalsHint:
      "Proposed changes to the agent instructions. Compare before and after, then accept or reject.",
    noProposals: "No proposals waiting for review.",
    before: "Before",
    after: "After",
    accept: "Accept",
    reject: "Reject",
    history: "History",
    historyHint: "Earlier revisions. Restoring replaces the current instructions.",
    noHistory: "No history yet.",
    restore: "Restore",
    currentRevision: "current",
    showTexts: "Show texts",
    revisionLine: (revision) => `Revision ${revision}`,
    baseLine: (revision) => `based on revision ${revision}`,
    author: (author) => `by ${author}`,
    save: "Save",
    revert: "Revert changes",
    reload: "Reload",
    close: "Close",
    loading: "Loading instructions…",
    loaded: "Instructions loaded.",
    saved: "Your instructions are saved. They apply from the next request in the main chat.",
    accepted: "Proposal accepted. It applies from the next request in the main chat.",
    rejected: "Proposal rejected.",
    restored: "Revision restored. It applies from the next request in the main chat.",
    saving: "Saving…",
    working: "Working…",
    reloading: "Reloading…",
    conflict:
      "These instructions changed on the server (409). Your draft is kept as-is — " +
      "use “Reload” to see the server version, then re-apply your changes.",
    loadFailed: "The instructions could not be loaded.",
    actionFailed: "The change could not be saved.",
    draftBlock:
      "You have unsaved changes. Save them or revert them before accepting, rejecting or restoring.",
    discardConfirm: "Discard your unsaved changes and close?",
    restoreConfirm: (revision) =>
      `Restore revision ${revision}? The current instructions will be replaced. This cannot be undone.`,
    dirtyNote: "Unsaved changes",
    overLimit: (limit) => `Too long: the limit is ${limit} characters per block.`,
    chars: (count, limit) => `${count} / ${limit}`,
  },
  ru: {
    title: (name) => `Инструкции проекта${name ? ` — ${name}` : ""}`,
    heading: "Инструкции проекта",
    intro:
      "Правила чатов этого проекта. Изменения применяются со следующего запроса основного чата.",
    myInstructions: "Мои инструкции",
    myHint: "Что вы просите агента соблюдать в этом проекте. Этот текст редактируете только вы.",
    myPlaceholder: "например: отвечать по-русски; комментарии в коде — по-русски…",
    agentInstructions: "Действующие агентские инструкции",
    agentHint: "Агентские инструкции, действующие сейчас. Только просмотр.",
    empty: "(пусто)",
    proposals: "Предложения",
    proposalsHint:
      "Предлагаемые изменения агентских инструкций. Сравните «до» и «после», затем примите или отклоните.",
    noProposals: "Нет предложений, ожидающих ревью.",
    before: "До",
    after: "После",
    accept: "Принять",
    reject: "Отклонить",
    history: "История",
    historyHint: "Ранние ревизии. Восстановление заменяет текущие инструкции.",
    noHistory: "Истории пока нет.",
    restore: "Восстановить",
    currentRevision: "текущая",
    showTexts: "Показать тексты",
    revisionLine: (revision) => `Ревизия ${revision}`,
    baseLine: (revision) => `на основе ревизии ${revision}`,
    author: (author) => `автор: ${author}`,
    save: "Сохранить",
    revert: "Сбросить изменения",
    reload: "Обновить",
    close: "Закрыть",
    loading: "Загружаю инструкции…",
    loaded: "Инструкции загружены.",
    saved: "Ваши инструкции сохранены. Они применятся со следующего запроса основного чата.",
    accepted: "Предложение принято. Оно применится со следующего запроса основного чата.",
    rejected: "Предложение отклонено.",
    restored: "Ревизия восстановлена. Она применится со следующего запроса основного чата.",
    saving: "Сохраняю…",
    working: "Работаю…",
    reloading: "Обновляю…",
    conflict:
      "Эти инструкции изменились на сервере (409). Ваш черновик сохранён как есть — " +
      "нажмите «Обновить», чтобы увидеть серверную версию, и внесите изменения заново.",
    loadFailed: "Не удалось загрузить инструкции.",
    actionFailed: "Не удалось сохранить изменение.",
    draftBlock:
      "У вас есть несохранённые изменения. Сохраните или сбросьте их, прежде чем принимать, отклонять или восстанавливать.",
    discardConfirm: "Отбросить несохранённые изменения и закрыть панель?",
    restoreConfirm: (revision) =>
      `Восстановить ревизию ${revision}? Текущие инструкции будут заменены. Это действие нельзя отменить.`,
    dirtyNote: "Несохранённые изменения",
    overLimit: (limit) => `Слишком длинно: предел — ${limit} символов на блок.`,
    chars: (count, limit) => `${count} / ${limit}`,
  },
};

/** Словарь панели для языка `locale` («ru» или всё остальное — английские строки). */
export function projectInstructionsStrings(locale) {
  return STRINGS[locale === "ru" ? "ru" : "en"];
}

/** Язык панели: явный параметр, иначе язык браузера, иначе английский. */
export function pickInstructionsLocale(explicit) {
  if (explicit === "ru" || explicit === "en") return explicit;
  const browser = String(globalThis.navigator?.language ?? "").toLowerCase();
  if (browser.startsWith("ru")) return "ru";
  const page = String(globalThis.document?.documentElement?.lang ?? "").toLowerCase();
  return page.startsWith("ru") ? "ru" : "en";
}

// -- Панель --------------------------------------------------------------------

/**
 * Открывает панель инструкций проекта.
 *
 * @param {object} options
 * @param {{id: string, title?: string}|string} options.project проект или его id
 * @param {object} [options.client] API-клиент; по умолчанию net/api.js
 * @param {"ru"|"en"} [options.locale] язык панели
 * @param {(message: string) => boolean} [options.confirmAction] подтверждение
 * @returns {HTMLDialogElement} открытый диалог; удаляет себя при закрытии
 */
export function openProjectInstructionsDialog({ project, client = api, locale, confirmAction } = {}) {
  const t = projectInstructionsStrings(pickInstructionsLocale(locale));
  const projectId = typeof project === "string" ? project : project?.id;
  const projectTitle = typeof project === "string" ? "" : project?.title ?? "";
  const ask = (message) => {
    if (typeof confirmAction === "function") return Boolean(confirmAction(message));
    return typeof globalThis.confirm === "function" ? Boolean(globalThis.confirm(message)) : true;
  };

  // Состояние: снимок сервера и несохранённый черновик в textarea.
  let snapshot = { revision: 0, user_text: "", agent_text: "" };
  let proposals = [];
  let history = [];
  let loaded = false;
  let busy = false;
  let cleaned = false;
  let loadSeq = 0;

  const isDirty = () => loaded && userArea.value !== snapshot.user_text;

  const status = h("p.projectInstructions__status", { role: "status", "aria-live": "polite" });
  const showText = (text, tone) => {
    status.dataset.tone = tone ?? "";
    status.setAttribute?.("role", tone === "error" ? "alert" : "status");
    status.textContent = text ?? "";
  };
  const showError = (text) => showText(text, "error");
  const showOk = (text) => showText(text, "");

  const counter = h("span.projectInstructions__counter", {
    id: "project-instructions-count",
    text: t.chars(0, MAX_INSTRUCTIONS_CHARS),
  });
  const dirtyNote = h("span.projectInstructions__dirty", { text: t.dirtyNote, hidden: true });
  const userArea = h("textarea.control.control--area.projectInstructions__editor", {
    id: "project-instructions-user",
    rows: 8,
    maxlength: String(MAX_INSTRUCTIONS_CHARS),
    placeholder: t.myPlaceholder,
    spellcheck: "false",
    "aria-label": t.myInstructions,
    "aria-describedby": "project-instructions-count",
    disabled: true,
  });
  const agentArea = h("textarea.control.control--area.projectInstructions__editor", {
    rows: 8,
    readonly: true,
    spellcheck: "false",
    "aria-label": t.agentInstructions,
    "aria-describedby": "project-instructions-count",
  });
  const revisionLine = h("p.projectInstructions__revision", { text: "" });
  // В настоящем DOM textarea начинается с пустой строки; fake DOM — нет.
  userArea.value = "";
  agentArea.value = "";
  const proposalsBox = h("div.projectInstructions__list");
  const historyBox = h("div.projectInstructions__list");

  const saveBtn = h("button.btn.btn--primary.projectInstructions__save", { type: "button", text: t.save });
  const revertBtn = h("button.btn.btn--ghost.projectInstructions__revert", { type: "button", text: t.revert });
  const reloadBtn = h("button.btn.btn--ghost.projectInstructions__reload", { type: "button", text: t.reload });
  const closeBtn = h("button.btn.btn--ghost.projectInstructions__close", { type: "button", text: t.close });

  const form = h(
    "form.projectInstructions__form",
    { method: "dialog" },
    h("h2.projectInstructions__heading", { text: t.heading }),
    h("p.projectInstructions__hint", { text: projectTitle }),
    h("p.projectInstructions__hint", { text: t.intro }),
    revisionLine,
    status,
    h(
      "section.projectInstructions__section",
      { "aria-label": t.myInstructions },
      h("h3.projectInstructions__subheading", { text: t.myInstructions }),
      h("p.projectInstructions__hint", { text: t.myHint }),
      h("label.field", { for: "project-instructions-user" }, userArea),
      h("div.projectInstructions__meta", {}, counter, dirtyNote),
    ),
    h(
      "section.projectInstructions__section",
      { "aria-label": t.agentInstructions },
      h("h3.projectInstructions__subheading", { text: t.agentInstructions }),
      h("p.projectInstructions__hint", { text: t.agentHint }),
      h("label.field", {}, agentArea),
    ),
    h(
      "section.projectInstructions__section",
      { "aria-label": t.proposals },
      h("h3.projectInstructions__subheading", { text: t.proposals }),
      h("p.projectInstructions__hint", { text: t.proposalsHint }),
      proposalsBox,
    ),
    h(
      "section.projectInstructions__section",
      { "aria-label": t.history },
      h("h3.projectInstructions__subheading", { text: t.history }),
      h("p.projectInstructions__hint", { text: t.historyHint }),
      historyBox,
    ),
    h("div.projectInstructions__actions", {}, reloadBtn, revertBtn, closeBtn, saveBtn),
  );
  const dialog = h("dialog.projectInstructions", { "aria-label": t.title(projectTitle) }, form);

  const updateDirtyUI = () => {
    const dirty = isDirty();
    const over = userArea.value.length > MAX_INSTRUCTIONS_CHARS;
    counter.textContent = t.chars(userArea.value.length, MAX_INSTRUCTIONS_CHARS);
    counter.classList.toggle("is-over", over);
    userArea.classList.toggle("is-over", over);
    dirtyNote.hidden = !dirty;
    saveBtn.disabled = busy || !loaded || !dirty || over;
    revertBtn.disabled = busy || !dirty;
  };
  const setBusy = () => {
    for (const button of dialog.querySelectorAll("button")) button.disabled = busy;
    if (!busy) updateDirtyUI();
  };

  // Пара «до/после» одним блоком: текущий текст рядом с предлагаемым.
  const compareBlock = (beforeText, afterText) =>
    h(
      "div.projectInstructions__compare",
      {},
      h(
        "figure.projectInstructions__side",
        {},
        h("figcaption.projectInstructions__sideLabel", { text: t.before }),
        h("pre.projectInstructions__pre", { text: beforeText || t.empty }),
      ),
      h(
        "figure.projectInstructions__side",
        {},
        h("figcaption.projectInstructions__sideLabel", { text: t.after }),
        h("pre.projectInstructions__pre", { text: afterText || t.empty }),
      ),
    );

  const metaLine = (parts) => parts.filter(Boolean).join(" · ");

  const renderProposals = () => {
    if (!loaded) return;
    if (!proposals.length) {
      replace(proposalsBox, h("p.projectInstructions__empty", { text: t.noProposals }));
      return;
    }
    replace(
      proposalsBox,
      proposals.map((proposal) => {
        const acceptBtn = h("button.btn.btn--primary.projectInstructions__accept", {
          type: "button",
          text: t.accept,
        });
        const rejectBtn = h("button.btn.btn--ghost.projectInstructions__reject", {
          type: "button",
          text: t.reject,
        });
        acceptBtn.addEventListener("click", () =>
          void act({ action: "accept", proposal_id: proposal.id }, t.accepted),
        );
        rejectBtn.addEventListener("click", () =>
          void act({ action: "reject", proposal_id: proposal.id }, t.rejected),
        );
        return h(
          "article.projectInstructions__card",
          {},
          h("p.projectInstructions__cardMeta", {
            text: metaLine([
              proposal.author ? t.author(proposal.author) : null,
              proposal.base_revision != null ? t.baseLine(proposal.base_revision) : null,
            ]),
          }),
          proposal.reason ? h("p.projectInstructions__reason", { text: proposal.reason }) : null,
          // Предложение меняет агентский блок: «до» — действующий agent_text.
          compareBlock(snapshot.agent_text, String(proposal.content ?? "")),
          h("div.projectInstructions__cardActions", {}, acceptBtn, rejectBtn),
        );
      }),
    );
  };

  const renderHistory = () => {
    if (!loaded) return;
    if (!history.length) {
      replace(historyBox, h("p.projectInstructions__empty", { text: t.noHistory }));
      return;
    }
    replace(
      historyBox,
      history.map((entry) => {
        const isCurrent = entry.revision === snapshot.revision;
        const restoreBtn = h("button.btn.btn--ghost.projectInstructions__restore", {
          type: "button",
          text: t.restore,
          disabled: isCurrent || undefined,
        });
        restoreBtn.disabled = isCurrent;
        restoreBtn.addEventListener("click", () => {
          if (busy || isCurrent) return;
          if (!ask(t.restoreConfirm(entry.revision))) return;
          void act({ action: "restore", target_revision: entry.revision }, t.restored);
        });
        const texts = h(
          "details.projectInstructions__texts",
          {},
          h("summary.projectInstructions__summary", { text: t.showTexts }),
          h("p.projectInstructions__sideLabel", { text: t.myInstructions }),
          h("pre.projectInstructions__pre", { text: String(entry.user_text ?? "") || t.empty }),
          h("p.projectInstructions__sideLabel", { text: t.agentInstructions }),
          h("pre.projectInstructions__pre", { text: String(entry.agent_text ?? "") || t.empty }),
        );
        return h(
          "article.projectInstructions__card",
          {},
          h(
            "div.projectInstructions__cardHead",
            {},
            h("strong.projectInstructions__revisionName", { text: t.revisionLine(entry.revision) }),
            entry.author ? h("span.projectInstructions__cardMeta", { text: t.author(entry.author) }) : null,
            isCurrent ? h("span.projectInstructions__badge", { text: t.currentRevision }) : null,
          ),
          texts,
          h("div.projectInstructions__cardActions", {}, restoreBtn),
        );
      }),
    );
  };

  const applyState = (answer) => {
    snapshot = {
      revision: Number(answer?.revision) || 0,
      user_text: String(answer?.user_text ?? ""),
      agent_text: String(answer?.agent_text ?? ""),
    };
    proposals = Array.isArray(answer?.proposals) ? answer.proposals : [];
    history = Array.isArray(answer?.history) ? answer.history : [];
    loaded = true;
    userArea.value = snapshot.user_text;
    agentArea.value = snapshot.agent_text;
    userArea.disabled = false;
    revisionLine.textContent = t.revisionLine(snapshot.revision);
    renderProposals();
    renderHistory();
    updateDirtyUI();
  };

  // 409 — явная ошибка: черновик не трогаем, серверную версию видно после Reload.
  const showFailure = (error, fallback) => {
    if (error?.status === 409) showError(t.conflict);
    else showError(error?.message || fallback);
  };

  const act = async (extra, successMessage) => {
    if (busy || !loaded) return;
    // Черновик не перезаписываем чужими действиями молча.
    if (extra.action !== "save" && isDirty()) {
      showError(t.draftBlock);
      userArea.focus?.();
      return;
    }
    busy = true;
    setBusy();
    showText(extra.action === "save" ? t.saving : t.working, "");
    try {
      const answer = await client.saveProjectInstructions(projectId, {
        base_revision: snapshot.revision,
        ...extra,
      });
      applyState(answer);
      showOk(successMessage);
    } catch (error) {
      showFailure(error, t.actionFailed);
    } finally {
      busy = false;
      setBusy();
    }
  };

  const load = async () => {
    const seq = ++loadSeq;
    busy = true;
    setBusy();
    showText(t.loading, "");
    try {
      const answer = await client.projectInstructions(projectId);
      if (seq !== loadSeq) return;
      applyState(answer);
      showOk(t.loaded);
    } catch (error) {
      if (seq !== loadSeq) return;
      loaded = false;
      showFailure(error, t.loadFailed);
    } finally {
      if (seq === loadSeq) {
        busy = false;
        setBusy();
        updateDirtyUI();
      }
    }
  };

  // -- Защита черновика ---------------------------------------------------------

  const onBeforeUnload = (event) => {
    if (!isDirty()) return;
    event.preventDefault();
    event.returnValue = "";
  };

  const cleanup = () => {
    if (cleaned) return;
    cleaned = true;
    loadSeq += 1;
    try {
      globalThis.removeEventListener?.("beforeunload", onBeforeUnload);
    } catch {
      // Страница уже уходит; снимать слушатель некому и не нужно.
    }
  };

  const closeDialog = () => {
    cleanup();
    if (typeof dialog.close === "function") dialog.close();
    else {
      dialog.open = false;
      dialog.remove();
    }
  };

  const requestClose = () => {
    if (busy) return false;
    if (isDirty() && !ask(t.discardConfirm)) {
      userArea.focus?.();
      return false;
    }
    closeDialog();
    return true;
  };

  // -- События ------------------------------------------------------------------

  userArea.addEventListener("input", () => updateDirtyUI());

  form.addEventListener("submit", (event) => event.preventDefault());

  saveBtn.addEventListener("click", () => {
    if (userArea.value.length > MAX_INSTRUCTIONS_CHARS) {
      showError(t.overLimit(MAX_INSTRUCTIONS_CHARS));
      updateDirtyUI();
      return;
    }
    void act({ action: "save", user_text: userArea.value }, t.saved);
  });

  revertBtn.addEventListener("click", () => {
    if (busy) return;
    userArea.value = snapshot.user_text;
    showText("", "");
    updateDirtyUI();
    userArea.focus?.();
  });

  reloadBtn.addEventListener("click", () => {
    if (busy) return;
    if (isDirty() && !ask(t.discardConfirm)) return;
    void load();
  });

  closeBtn.addEventListener("click", () => requestClose());

  dialog.addEventListener("cancel", (event) => {
    if (isDirty() && !ask(t.discardConfirm)) {
      event?.preventDefault?.();
      return;
    }
    cleanup();
  });
  dialog.addEventListener("close", () => {
    cleanup();
    dialog.remove();
  });

  // Для тестов и вызывающего кода: закрыть с защитой черновика, спросить грязь.
  dialog.requestClose = requestClose;
  dialog.isDirty = isDirty;

  document.body.append(dialog);
  // Модальный диалог, где платформа умеет; под fake DOM тестов — просто открытый.
  if (typeof dialog.showModal === "function") dialog.showModal();
  else dialog.open = true;
  try {
    globalThis.addEventListener?.("beforeunload", onBeforeUnload);
  } catch {
    // Без beforeunload остаётся confirm при закрытии.
  }
  updateDirtyUI();
  void load();
  return dialog;
}
