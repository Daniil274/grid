/**
 * Реестр инструкций проекта: полноразмерное рабочее пространство правил.
 *
 * Открывается диалогом на весь экран; внутри — отдельные экраны (не правая
 * панель и не вложенный модал): список правил по разделам, экран одного
 * правила с историей, экран предложений агента с точечным сравнением.
 * Назад из детали/предложений возвращает к списку с прежними поиском,
 * прокруткой и фокусом; черновик правила при этом не теряется.
 *
 * Контракт сервера (web_chat/js/net/api.js):
 *   GET  /api/projects/{id}/instruction-registry
 *     -> {revision, archived, sections:[{id,title}],
 *         rules:[{id,section_id,title,content,enabled,origin}],
 *         proposals:[{id,operation,rule_id,before,after,reason,author}],
 *         history:[{id,rule_id,action,author,before,after}]}
 *     (before/after — правило или null; section_id null = «Общие»)
 *   POST туда же: {base_revision, action: "create_rule"|"update_rule"|
 *     "create_section"|"accept"|"reject"|"restore_rule", rule_id?,
 *     section_id?, title?, content?, enabled?, proposal_id?, history_id?}
 *     -> тот же объект; 409 — ревизия на сервере уже другая.
 */

import { h, replace } from "../lib/dom.js";
import { api } from "../net/api.js";

// -- Локализация ---------------------------------------------------------------
// В остальном UI общий i18n отсутствует, поэтому панель несёт свой словарь
// en/ru и выбирает язык из явного параметра, затем из языка браузера.

const STRINGS = {
  en: {
    title: (name) => `Project instructions${name ? ` — ${name}` : ""}`,
    heading: "Project instructions",
    intro: "Rules this project follows. Changes apply from the next request in the main chat.",
    back: "Back",
    close: "Close",
    reload: "Reload",
    save: "Save",
    revert: "Revert changes",
    searchLabel: "Search rules",
    searchPlaceholder: "Search by title or text…",
    general: "General",
    newSection: "New section",
    newSectionPlaceholder: "Section title",
    sectionTitleRequired: "Enter a section title.",
    addSection: "Add section",
    addRule: "Add rule",
    addRulePlaceholder: "Add a rule and press Enter…",
    untitled: "(untitled)",
    empty: "(empty)",
    none: "(none)",
    noRules: "No rules in this section yet.",
    noSearchResults: "Nothing matches the search.",
    originUser: "User",
    originAgent: "Agent",
    enabledOn: "On",
    enabledOff: "Off",
    toggleRule: (name, on) => `Turn “${name}” ${on ? "off" : "on"}`,
    pendingProposal: "proposal waiting",
    viewProposal: "View the proposal",
    ruleTitle: "Title",
    ruleTitlePlaceholder: "Optional title",
    ruleContent: "Rule text",
    ruleContentPlaceholder: "What should hold in this project…",
    proposals: "Proposals",
    proposalsHint: "Agent proposals. Only the changed fields are compared; accept or reject each one.",
    noProposals: "No proposals waiting for review.",
    accept: "Accept",
    reject: "Reject",
    before: "Before",
    after: "After",
    noChanges: "No field changes.",
    fieldTitle: "Title",
    fieldContent: "Text",
    fieldEnabled: "Enabled",
    fieldSection: "Section",
    operations: { create: "Create", update: "Update", delete: "Delete", replace_block: "Block update" },
    history: "History",
    historyHint: "Earlier versions of this rule. Rolling back replaces the current version.",
    noRuleHistory: "No history for this rule yet.",
    showVersion: "Show version",
    restore: "Roll back",
    restoreConfirm: "Roll this rule back to that version? The current version will be replaced.",
    actionLabels: {
      create: "Created", update: "Updated", delete: "Deleted",
      restore: "Rolled back", enable: "Enabled", disable: "Disabled",
    },
    author: (author) => `by ${author}`,
    archivedBadge: "Archived",
    loading: "Loading instructions…",
    loaded: "Instructions loaded.",
    saved: "Saved. It applies from the next request in the main chat.",
    created: "Rule added.",
    sectionCreated: "Section added.",
    accepted: "Proposal accepted. It applies from the next request in the main chat.",
    rejected: "Proposal rejected.",
    restored: "Rolled back. It applies from the next request in the main chat.",
    working: "Working…",
    conflict:
      "These instructions changed on the server (409). Your drafts are kept as-is — " +
      "use “Reload” to see the server version, then re-apply your changes.",
    loadFailed: "The instructions could not be loaded.",
    actionFailed: "The change could not be saved.",
    draftBlock: "You have unsaved changes in this rule. Save or revert them first.",
    discardConfirm: "Discard your unsaved changes and close the panel?",
    dirtyNote: "Unsaved changes",
    overLimit: (limit) => `Too long: a rule text may be at most ${limit} characters.`,
  },
  ru: {
    title: (name) => `Инструкции проекта${name ? ` — ${name}` : ""}`,
    heading: "Инструкции проекта",
    intro: "Правила этого проекта. Изменения применяются со следующего запроса основного чата.",
    back: "Назад",
    close: "Закрыть",
    reload: "Обновить",
    save: "Сохранить",
    revert: "Сбросить изменения",
    searchLabel: "Поиск правил",
    searchPlaceholder: "Искать по названию или тексту…",
    general: "Общие",
    newSection: "Новый раздел",
    newSectionPlaceholder: "Название раздела",
    sectionTitleRequired: "Введите название раздела.",
    addSection: "Добавить раздел",
    addRule: "Добавить правило",
    addRulePlaceholder: "Добавить правило и нажать Enter…",
    untitled: "(без названия)",
    empty: "(пусто)",
    none: "(нет)",
    noRules: "В этом разделе правил пока нет.",
    noSearchResults: "По поиску ничего не найдено.",
    originUser: "Пользователь",
    originAgent: "Агент",
    enabledOn: "Включено",
    enabledOff: "Выключено",
    toggleRule: (name, on) => `${on ? "Выключить" : "Включить"} правило «${name}»`,
    pendingProposal: "есть предложение",
    viewProposal: "Смотреть предложение",
    ruleTitle: "Заголовок",
    ruleTitlePlaceholder: "Необязательный заголовок",
    ruleContent: "Текст правила",
    ruleContentPlaceholder: "Что должно соблюдаться в этом проекте…",
    proposals: "Предложения",
    proposalsHint: "Предложения агента. Сравниваются только изменившиеся поля; каждое можно принять или отклонить.",
    noProposals: "Нет предложений, ожидающих ревью.",
    accept: "Принять",
    reject: "Отклонить",
    before: "До",
    after: "После",
    noChanges: "Изменений полей нет.",
    fieldTitle: "Заголовок",
    fieldContent: "Текст",
    fieldEnabled: "Активность",
    fieldSection: "Раздел",
    operations: { create: "Создание", update: "Изменение", delete: "Удаление", replace_block: "Замена блока" },
    history: "История",
    historyHint: "Ранние версии этого правила. Откат заменяет текущую версию.",
    noRuleHistory: "Истории этого правила пока нет.",
    showVersion: "Показать версию",
    restore: "Откатить",
    restoreConfirm: "Откатить это правило к той версии? Текущая версия будет заменена.",
    actionLabels: {
      create: "Создано", update: "Изменено", delete: "Удалено",
      restore: "Откачено", enable: "Включено", disable: "Выключено",
    },
    author: (author) => `автор: ${author}`,
    archivedBadge: "Архив",
    loading: "Загружаю инструкции…",
    loaded: "Инструкции загружены.",
    saved: "Сохранено. Применится со следующего запроса основного чата.",
    created: "Правило добавлено.",
    sectionCreated: "Раздел добавлен.",
    accepted: "Предложение принято. Оно применится со следующего запроса основного чата.",
    rejected: "Предложение отклонено.",
    restored: "Откачено. Применится со следующего запроса основного чата.",
    working: "Работаю…",
    conflict:
      "Эти инструкции изменились на сервере (409). Ваши черновики сохранены как есть — " +
      "нажмите «Обновить», чтобы увидеть серверную версию, и внесите изменения заново.",
    loadFailed: "Не удалось загрузить инструкции.",
    actionFailed: "Не удалось сохранить изменение.",
    draftBlock: "У этого правила есть несохранённые изменения. Сначала сохраните или сбросьте их.",
    discardConfirm: "Отбросить несохранённые изменения и закрыть панель?",
    dirtyNote: "Несохранённые изменения",
    overLimit: (limit) => `Слишком длинно: текст правила — не более ${limit} символов.`,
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

const GENERAL_KEY = "__general";

/** Предел сервера на текст одного правила и заголовка (instruction_registry.py). */
export const MAX_RULE_CHARS = 4000;
export const MAX_TITLE_CHARS = 120;
const sectionKeyOf = (id) => (id == null ? GENERAL_KEY : String(id));
const firstLine = (text) => String(text ?? "").split("\n", 1)[0].trim();

/**
 * Открывает рабочее пространство инструкций проекта.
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

  // Состояние: серверный снимок, текущий экран, черновики по правилам.
  let state = { revision: 0, archived: false, sections: [], rules: [], proposals: [], history: [] };
  let loaded = false;
  let busy = false;
  let cleaned = false;
  let loadSeq = 0;
  let view = "list"; // "list" | "detail" | "proposals"
  let selectedRuleId = null;
  let proposalsReturn = "list"; // экран, куда вернёт «Назад» из предложений
  let query = "";
  let listReturnFocusKey = null; // строка правила, куда вернуть фокус из детали
  const collapsed = new Set();
  const drafts = new Map(); // ruleId -> {title, content}
  const addDrafts = new Map(); // sectionKey -> текст inline-добавления
  const scrolls = { list: 0, detail: 0, proposals: 0 };

  const ruleById = (id) => state.rules.find((rule) => rule.id === id) ?? null;
  const sectionTitleOf = (id) =>
    id == null ? t.general : state.sections.find((section) => section.id === id)?.title ?? t.general;
  const displayTitle = (rule) => rule?.title?.trim() || firstLine(rule?.content) || t.untitled;
  const originLabel = (origin) =>
    origin === "agent" ? t.originAgent : origin === "user" ? t.originUser : String(origin ?? "");
  const pendingCountByRule = () => {
    const counts = new Map();
    for (const proposal of state.proposals) {
      if (proposal.rule_id != null) counts.set(proposal.rule_id, (counts.get(proposal.rule_id) ?? 0) + 1);
    }
    return counts;
  };
  const ensureDraft = (rule) => {
    if (!drafts.has(rule.id)) drafts.set(rule.id, { title: rule.title ?? "", content: rule.content ?? "" });
    return drafts.get(rule.id);
  };
  const isRuleDirty = (rule) => {
    const draft = drafts.get(rule.id);
    return Boolean(draft && (draft.title !== (rule.title ?? "") || draft.content !== (rule.content ?? "")));
  };
  const anyDirty = () => state.rules.some(isRuleDirty);
  // Черновик, совпадающий с сервером, больше не черновик; правило исчезло — черновик не нужен.
  const pruneDrafts = () => {
    for (const [id, draft] of [...drafts]) {
      const rule = ruleById(id);
      if (!rule || (draft.title === (rule.title ?? "") && draft.content === (rule.content ?? ""))) {
        drafts.delete(id);
      }
    }
  };

  // -- Статичный каркас: шапка, статус и три экрана в одном скролле ----------

  const status = h("p.instructionRegistry__status", { role: "status", "aria-live": "polite" });
  const showText = (text, tone) => {
    status.dataset.tone = tone ?? "";
    status.setAttribute?.("role", tone === "error" ? "alert" : "status");
    status.textContent = text ?? "";
  };
  const showError = (text) => showText(text, "error");
  const showOk = (text) => showText(text, "");

  const backBtn = h("button.btn.btn--ghost.instructionRegistry__back", {
    type: "button", text: `← ${t.back}`, hidden: true, dataset: { focusKey: "back" },
  });
  const headingEl = h("h2.instructionRegistry__heading", {
    text: t.heading, tabindex: "-1", dataset: { focusKey: "heading" },
  });
  const archivedBadge = h("span.instructionRegistry__badge", { text: t.archivedBadge, hidden: true });
  const proposalsBtn = h("button.btn.btn--ghost.instructionRegistry__proposalsBtn", {
    type: "button", text: t.proposals, dataset: { focusKey: "proposals-open" },
  });
  const reloadBtn = h("button.btn.btn--ghost.instructionRegistry__reload", {
    type: "button", text: t.reload, dataset: { focusKey: "reload" },
  });
  const closeBtn = h("button.btn.btn--ghost.instructionRegistry__close", {
    type: "button", text: "×", "aria-label": t.close, dataset: { focusKey: "close" },
  });
  const header = h(
    "header.instructionRegistry__header",
    {},
    backBtn,
    h(
      "div.instructionRegistry__headingWrap",
      {},
      headingEl,
      projectTitle ? h("p.instructionRegistry__project", { text: projectTitle }) : null,
    ),
    archivedBadge,
    proposalsBtn,
    reloadBtn,
    closeBtn,
  );

  // Экран списка: поиск и создание раздела — статичны, перерендериваются только разделы.
  const searchInput = h("input.control.instructionRegistry__search", {
    type: "search",
    placeholder: t.searchPlaceholder,
    "aria-label": t.searchLabel,
    dataset: { focusKey: "search" },
  });
  const sectionsBox = h("div.instructionRegistry__sections");
  const newSectionInput = h("input.control.instructionRegistry__newSectionTitle", {
    placeholder: t.newSectionPlaceholder,
    "aria-label": t.newSectionPlaceholder,
    maxlength: String(MAX_TITLE_CHARS),
    dataset: { focusKey: "new-section" },
  });
  const newSectionBtn = h("button.btn.btn--ghost.instructionRegistry__newSectionBtn", {
    type: "button", text: t.addSection, dataset: { focusKey: "new-section-btn", mutation: "1" },
  });
  const listScreen = h(
    "section.instructionRegistry__screen",
    { "aria-label": t.heading },
    h("p.instructionRegistry__hint", { text: t.intro }),
    h("label.field.instructionRegistry__searchField", {}, searchInput),
    sectionsBox,
    h(
      "div.instructionRegistry__newSection",
      {},
      h("h3.instructionRegistry__subheading", { text: t.newSection }),
      h("div.instructionRegistry__newSectionRow", {}, newSectionInput, newSectionBtn),
    ),
  );

  // Экран одного правила: поля статичны (черновик в Map), история перерендеривается.
  const titleInput = h("input.control.instructionRegistry__title", {
    placeholder: t.ruleTitlePlaceholder,
    "aria-label": t.ruleTitle,
    maxlength: String(MAX_TITLE_CHARS),
    dataset: { focusKey: "rule-title" },
  });
  const contentInput = h("textarea.control.control--area.instructionRegistry__editor", {
    rows: 10,
    maxlength: String(MAX_RULE_CHARS),
    placeholder: t.ruleContentPlaceholder,
    "aria-label": t.ruleContent,
    spellcheck: "false",
    dataset: { focusKey: "rule-content" },
  });
  const detailMeta = h("p.instructionRegistry__meta", { text: "" });
  const detailDirty = h("span.instructionRegistry__dirty", { text: t.dirtyNote, hidden: true });
  const pendingBtn = h("button.btn.btn--ghost.instructionRegistry__pending", {
    type: "button", text: t.viewProposal, hidden: true, dataset: { focusKey: "pending-open" },
  });
  const detailSaveBtn = h("button.btn.btn--primary.instructionRegistry__save", {
    type: "button", text: t.save, dataset: { focusKey: "rule-save", mutation: "1" },
  });
  const detailRevertBtn = h("button.btn.btn--ghost.instructionRegistry__revert", {
    type: "button", text: t.revert, dataset: { focusKey: "rule-revert" },
  });
  const historyBox = h("div.instructionRegistry__historyList");
  const detailScreen = h(
    "section.instructionRegistry__screen",
    { "aria-label": t.ruleContent, hidden: true },
    h("label.field", {}, h("span.instructionRegistry__label", { text: t.ruleTitle }), titleInput),
    h("label.field", {}, h("span.instructionRegistry__label", { text: t.ruleContent }), contentInput),
    h("div.instructionRegistry__detailMetaRow", {}, detailMeta, detailDirty),
    h("div.instructionRegistry__detailActions", {}, pendingBtn, detailRevertBtn, detailSaveBtn),
    h("h3.instructionRegistry__subheading", { text: t.history }),
    h("p.instructionRegistry__hint", { text: t.historyHint }),
    historyBox,
  );

  const proposalsBox = h("div.instructionRegistry__proposalsList");
  const proposalsScreen = h(
    "section.instructionRegistry__screen",
    { "aria-label": t.proposals, hidden: true },
    h("p.instructionRegistry__hint", { text: t.proposalsHint }),
    proposalsBox,
  );

  const scroller = h(
    "main.instructionRegistry__scroll",
    {},
    h("div.instructionRegistry__content", {}, listScreen, detailScreen, proposalsScreen),
  );
  const shell = h("div.instructionRegistry__shell", {}, header, status, scroller);
  const dialog = h("dialog.instructionRegistry", { "aria-label": t.title(projectTitle) }, shell);

  // -- Состояния кнопок и фокус ------------------------------------------------

  const updateDetailUI = () => {
    const rule = ruleById(selectedRuleId);
    const dirty = Boolean(
      rule && (titleInput.value !== (rule.title ?? "") || contentInput.value !== (rule.content ?? "")),
    );
    detailDirty.hidden = !dirty;
    detailSaveBtn.disabled = busy || !loaded || !dirty || state.archived;
    detailRevertBtn.disabled = busy || !dirty;
  };

  const syncDisabled = () => {
    for (const button of dialog.querySelectorAll("button")) {
      button.disabled = busy || (state.archived && button.dataset.mutation === "1");
    }
    // Inline-поля добавления создаются в renderList с disabled=busy; без
    // этого прохода они остались бы отключены после загрузки/действия.
    for (const input of dialog.querySelectorAll(".instructionRegistry__addInput")) {
      input.disabled = busy || state.archived || !loaded;
    }
    newSectionInput.disabled = busy || state.archived || !loaded;
    titleInput.disabled = busy || state.archived || !ruleById(selectedRuleId);
    contentInput.disabled = busy || state.archived || !ruleById(selectedRuleId);
    updateDetailUI();
  };

  // Ищет элемент по data-focus-key своим обходом: работает и в браузере, и в fake DOM тестов.
  const findByFocusKey = (root, key) => {
    let found = null;
    const walk = (node) => {
      if (!node || found) return;
      if (node.dataset?.focusKey === key) {
        found = node;
        return;
      }
      for (const child of node.childNodes ?? []) walk(child);
    };
    walk(root);
    return found;
  };
  const activeFocusKey = () => document.activeElement?.dataset?.focusKey ?? null;
  const restoreFocus = (key) => {
    if (!key) return false;
    const el = findByFocusKey(dialog, key);
    if (!el) return false;
    el.focus?.();
    return true;
  };

  // -- Рендер ------------------------------------------------------------------

  const renderHeader = () => {
    const selected = ruleById(selectedRuleId);
    headingEl.textContent =
      view === "detail" && selected ? displayTitle(selected) : view === "proposals" ? t.proposals : t.heading;
    backBtn.hidden = view === "list";
    archivedBadge.hidden = !state.archived;
    proposalsBtn.textContent = `${t.proposals} (${state.proposals.length})`;
  };

  const matchesQuery = (rule, q) =>
    !q ||
    [rule.title, rule.content, sectionTitleOf(rule.section_id)]
      .join("\n")
      .toLowerCase()
      .includes(q);

  const ruleRow = (rule, pending) => {
    const title = displayTitle(rule);
    const preview = rule.title?.trim() ? firstLine(rule.content) : "";
    const openBtn = h(
      "button.instructionRegistry__rowOpen",
      {
        type: "button",
        dataset: { focusKey: `open:${rule.id}` },
      },
      h("span.instructionRegistry__rowTitle", { text: title }),
      preview ? h("span.instructionRegistry__rowPreview", { text: preview }) : null,
    );
    openBtn.addEventListener("click", () => openRule(rule.id));
    const toggle = h(
      "button.instructionRegistry__switch",
      {
        type: "button",
        role: "switch",
        "aria-checked": String(rule.enabled),
        "aria-label": t.toggleRule(title, rule.enabled),
        title: rule.enabled ? t.enabledOn : t.enabledOff,
        dataset: { focusKey: `toggle:${rule.id}`, mutation: "1" },
      },
      h("span.instructionRegistry__knob", {}),
    );
    toggle.disabled = busy || state.archived || !loaded;
    toggle.addEventListener("click", () => {
      if (busy || state.archived || !loaded) return;
      void act(
        { action: "update_rule", rule_id: rule.id, enabled: !rule.enabled },
        t.saved,
        `toggle:${rule.id}`,
      );
    });
    return h(
      "div.instructionRegistry__row",
      { class: rule.enabled ? "" : "is-disabled" },
      openBtn,
      h(
        "span.instructionRegistry__rowMeta",
        {},
        h("span.instructionRegistry__origin", {
          text: originLabel(rule.origin),
          class: rule.origin === "agent" ? "is-agent" : "is-user",
        }),
        h("span.instructionRegistry__state", { text: rule.enabled ? t.enabledOn : t.enabledOff }),
        pending ? h("span.instructionRegistry__pendingBadge", { text: t.pendingProposal }) : null,
      ),
      toggle,
    );
  };

  const addRuleForm = (sectionId, key) => {
    const input = h("input.control.instructionRegistry__addInput", {
      placeholder: t.addRulePlaceholder,
      "aria-label": `${t.addRule} — ${sectionTitleOf(sectionId)}`,
      maxlength: String(MAX_RULE_CHARS),
      dataset: { focusKey: `add:${key}` },
    });
    input.value = addDrafts.get(key) ?? "";
    input.disabled = busy || state.archived || !loaded;
    const submit = () => void submitAddRule(sectionId, key, input);
    input.addEventListener("input", () => addDrafts.set(key, input.value));
    input.addEventListener("keydown", (event) => {
      if (event?.key === "Enter") {
        event?.preventDefault?.();
        submit();
      }
    });
    const addBtn = h(
      "button.btn.btn--ghost.instructionRegistry__addBtn",
      {
        type: "button",
        text: "+",
        "aria-label": t.addRule,
        dataset: { focusKey: `add-btn:${key}`, mutation: "1" },
      },
    );
    addBtn.disabled = busy || state.archived || !loaded;
    addBtn.addEventListener("click", submit);
    return h("div.instructionRegistry__addRow", {}, input, addBtn);
  };

  const renderList = () => {
    const q = query.trim().toLowerCase();
    const pending = pendingCountByRule();
    const groups = [
      { key: GENERAL_KEY, id: null, title: t.general },
      ...state.sections.map((section) => ({ key: sectionKeyOf(section.id), id: section.id, title: section.title })),
    ];
    const rendered = [];
    for (const group of groups) {
      const all = state.rules.filter((rule) => (rule.section_id ?? null) === group.id);
      const visible = q ? all.filter((rule) => matchesQuery(rule, q)) : all;
      if (q && !visible.length) continue;
      const folded = !q && collapsed.has(group.key);
      const toggle = h(
        "button.instructionRegistry__sectionToggle",
        {
          type: "button",
          "aria-expanded": String(!folded),
          dataset: { focusKey: `section-toggle:${group.key}` },
        },
        h("span.instructionRegistry__chevron", { text: folded ? "▸" : "▾" }),
        h("span.instructionRegistry__sectionName", { text: group.title }),
        h("span.instructionRegistry__sectionCount", { text: `(${visible.length})` }),
      );
      toggle.addEventListener("click", () => {
        if (collapsed.has(group.key)) collapsed.delete(group.key);
        else collapsed.add(group.key);
        const fk = activeFocusKey() ?? `section-toggle:${group.key}`;
        renderList();
        restoreFocus(fk);
      });
      const bodyChildren = [];
      if (!visible.length) bodyChildren.push(h("p.instructionRegistry__empty", { text: t.noRules }));
      for (const rule of visible) bodyChildren.push(ruleRow(rule, pending.get(rule.id) ?? 0));
      bodyChildren.push(addRuleForm(group.id, group.key));
      const body = h("div.instructionRegistry__sectionBody", { hidden: folded || undefined }, ...bodyChildren);
      body.hidden = folded;
      rendered.push(
        h("section.instructionRegistry__section", { "aria-label": group.title }, toggle, body),
      );
    }
    replace(
      sectionsBox,
      ...(rendered.length
        ? rendered
        : [h("p.instructionRegistry__empty", { text: q ? t.noSearchResults : t.noRules })]),
    );
  };

  // Текст версии правила одним блоком: заголовок и текст; null — версии не было.
  const ruleText = (rule) =>
    rule == null ? t.none : [rule.title, rule.content].filter(Boolean).join("\n") || t.empty;

  // Пара «до/после» для сравнения: два блока рядом, на узком экране — столбиком.
  const compareBlock = (beforeText, afterText) =>
    h(
      "div.instructionRegistry__compare",
      {},
      h(
        "figure.instructionRegistry__side",
        {},
        h("figcaption.instructionRegistry__sideLabel", { text: t.before }),
        h("pre.instructionRegistry__pre", { text: beforeText || t.empty }),
      ),
      h(
        "figure.instructionRegistry__side",
        {},
        h("figcaption.instructionRegistry__sideLabel", { text: t.after }),
        h("pre.instructionRegistry__pre", { text: afterText || t.empty }),
      ),
    );

  const metaLine = (parts) => parts.filter(Boolean).join(" · ");

  const renderHistory = (rule) => {
    const entries = state.history.filter((entry) => entry.rule_id === rule.id);
    if (!entries.length) {
      replace(historyBox, h("p.instructionRegistry__empty", { text: t.noRuleHistory }));
      return;
    }
    replace(
      historyBox,
      entries.map((entry) => {
        const restoreBtn = h("button.btn.btn--ghost.instructionRegistry__restore", {
          type: "button",
          text: t.restore,
          dataset: { focusKey: `restore:${entry.id}`, mutation: "1" },
        });
        restoreBtn.disabled = busy || state.archived || !loaded;
        restoreBtn.addEventListener("click", () => {
          if (busy || state.archived || !loaded) return;
          if (isRuleDirty(rule)) {
            showError(t.draftBlock);
            contentInput.focus?.();
            return;
          }
          if (!ask(t.restoreConfirm)) return;
          void act(
            { action: "restore_rule", rule_id: rule.id, history_id: entry.id },
            t.restored,
            `restore:${entry.id}`,
          );
        });
        const switchLine = (version) =>
          version == null ? null : metaLine([version.enabled ? t.enabledOn : t.enabledOff, sectionTitleOf(version.section_id)]);
        const texts = h(
          "details.instructionRegistry__texts",
          {},
          h("summary.instructionRegistry__summary", { text: t.showVersion }),
          compareBlock(
            [ruleText(entry.before), switchLine(entry.before)].filter(Boolean).join("\n"),
            [ruleText(entry.after), switchLine(entry.after)].filter(Boolean).join("\n"),
          ),
        );
        return h(
          "article.instructionRegistry__card",
          {},
          h(
            "div.instructionRegistry__cardHead",
            {},
            h("strong.instructionRegistry__actionName", {
              text: t.actionLabels[entry.action] ?? String(entry.action ?? ""),
            }),
            entry.author ? h("span.instructionRegistry__cardMeta", { text: t.author(entry.author) }) : null,
          ),
          texts,
          h("div.instructionRegistry__cardActions", {}, restoreBtn),
        );
      }),
    );
  };

  const renderDetail = () => {
    const rule = ruleById(selectedRuleId);
    if (!rule) {
      titleInput.value = "";
      contentInput.value = "";
      detailMeta.textContent = "";
      pendingBtn.hidden = true;
      replace(historyBox, h("p.instructionRegistry__empty", { text: t.noRuleHistory }));
      updateDetailUI();
      return;
    }
    const draft = drafts.get(rule.id);
    titleInput.value = draft ? draft.title : (rule.title ?? "");
    contentInput.value = draft ? draft.content : (rule.content ?? "");
    detailMeta.textContent = metaLine([
      sectionTitleOf(rule.section_id),
      originLabel(rule.origin),
      rule.enabled ? t.enabledOn : t.enabledOff,
    ]);
    pendingBtn.hidden = !(pendingCountByRule().get(rule.id) > 0);
    renderHistory(rule);
    updateDetailUI();
  };

  // Точечное сравнение предложения: только изменившиеся поля, до и после.
  const COMPARE_FIELDS = [
    ["title", "fieldTitle"],
    ["content", "fieldContent"],
    ["enabled", "fieldEnabled"],
    ["section_id", "fieldSection"],
  ];
  const fieldValue = (field, rule) => {
    if (rule == null) return null;
    if (field === "title" || field === "content") return rule[field] || null;
    if (field === "enabled") return rule.enabled == null ? null : Boolean(rule.enabled);
    return rule.section_id ?? null;
  };
  const formatField = (field, rule) => {
    if (rule == null) return t.none;
    if (field === "title") return rule.title || t.empty;
    if (field === "content") return rule.content || t.empty;
    if (field === "enabled") return rule.enabled ? t.enabledOn : t.enabledOff;
    return sectionTitleOf(rule.section_id);
  };
  const changedCompares = (before, after) =>
    COMPARE_FIELDS.filter(([field]) => String(fieldValue(field, before)) !== String(fieldValue(field, after))).map(
      ([field, labelKey]) =>
        h(
          "div.instructionRegistry__diff",
          {},
          h("p.instructionRegistry__diffLabel", { text: t[labelKey] }),
          compareBlock(formatField(field, before), formatField(field, after)),
        ),
    );

  const renderProposals = () => {
    if (!state.proposals.length) {
      replace(proposalsBox, h("p.instructionRegistry__empty", { text: t.noProposals }));
      return;
    }
    replace(
      proposalsBox,
      state.proposals.map((proposal) => {
        const acceptBtn = h("button.btn.btn--primary.instructionRegistry__accept", {
          type: "button",
          text: t.accept,
          dataset: { focusKey: `accept:${proposal.id}`, mutation: "1" },
        });
        const rejectBtn = h("button.btn.btn--ghost.instructionRegistry__reject", {
          type: "button",
          text: t.reject,
          dataset: { focusKey: `reject:${proposal.id}`, mutation: "1" },
        });
        acceptBtn.disabled = busy || state.archived || !loaded;
        rejectBtn.disabled = busy || state.archived || !loaded;
        acceptBtn.addEventListener("click", () => {
          if (busy || state.archived || !loaded) return;
          void act({ action: "accept", proposal_id: proposal.id }, t.accepted, `accept:${proposal.id}`);
        });
        rejectBtn.addEventListener("click", () => {
          if (busy || state.archived || !loaded) return;
          void act({ action: "reject", proposal_id: proposal.id }, t.rejected, `reject:${proposal.id}`);
        });
        const rule = ruleById(proposal.rule_id);
        const name = displayTitle(proposal.after ?? proposal.before ?? rule);
        const diffs = changedCompares(proposal.before ?? null, proposal.after ?? null);
        return h(
          "article.instructionRegistry__card",
          {},
          h(
            "div.instructionRegistry__cardHead",
            {},
            h("strong.instructionRegistry__proposalName", { text: name }),
            h("span.instructionRegistry__cardMeta", {
              text: metaLine([
                proposal.operation
                  ? (t.operations[proposal.operation] ?? String(proposal.operation))
                  : null,
                proposal.author ? t.author(proposal.author) : null,
              ]),
            }),
          ),
          proposal.reason ? h("p.instructionRegistry__reason", { text: proposal.reason }) : null,
          ...(diffs.length ? diffs : [h("p.instructionRegistry__empty", { text: t.noChanges })]),
          h("div.instructionRegistry__cardActions", {}, acceptBtn, rejectBtn),
        );
      }),
    );
  };

  const renderAll = ({ focusKey = null } = {}) => {
    const fk = focusKey ?? activeFocusKey();
    if (view === "detail" && !ruleById(selectedRuleId)) {
      view = "list";
      selectedRuleId = null;
    }
    listScreen.hidden = view !== "list";
    detailScreen.hidden = view !== "detail";
    proposalsScreen.hidden = view !== "proposals";
    renderHeader();
    renderList();
    renderDetail();
    renderProposals();
    syncDisabled();
    if (fk) restoreFocus(fk);
  };

  // Переход между экранами: прежняя прокрутка запоминается, экран детали начинается сверху.
  const showView = (next, { focusKey = null, focusHeading = false } = {}) => {
    scrolls[view] = scroller.scrollTop || 0;
    view = next;
    listScreen.hidden = view !== "list";
    detailScreen.hidden = view !== "detail";
    proposalsScreen.hidden = view !== "proposals";
    renderHeader();
    renderList();
    renderDetail();
    renderProposals();
    syncDisabled();
    scroller.scrollTop = scrolls[view] || 0;
    if (focusKey) restoreFocus(focusKey);
    else if (focusHeading) headingEl.focus?.();
  };

  const openRule = (id) => {
    selectedRuleId = id;
    listReturnFocusKey = `open:${id}`;
    showView("detail", { focusKey: "rule-title" });
  };

  // «Назад»: экран ниже с прежними поиском, прокруткой и фокусом; черновик детали не трогаем.
  const goBack = () => {
    if (view === "detail") showView("list", { focusKey: listReturnFocusKey });
    else if (view === "proposals") {
      showView(proposalsReturn, {
        focusKey: proposalsReturn === "detail" ? "rule-title" : listReturnFocusKey,
      });
    }
  };

  // -- Серверное состояние и действия ------------------------------------------

  const applyState = (answer, focusKey = null) => {
    state = {
      revision: Number(answer?.revision) || 0,
      archived: Boolean(answer?.archived),
      sections: Array.isArray(answer?.sections)
        ? answer.sections.map((section) => ({ id: section.id, title: String(section.title ?? "") }))
        : [],
      rules: Array.isArray(answer?.rules)
        ? answer.rules.map((rule) => ({
            id: rule.id,
            section_id: rule.section_id ?? null,
            title: String(rule.title ?? ""),
            content: String(rule.content ?? ""),
            enabled: rule.enabled == null ? true : Boolean(rule.enabled),
            origin: rule.origin ?? "user",
          }))
        : [],
      proposals: Array.isArray(answer?.proposals) ? answer.proposals : [],
      history: Array.isArray(answer?.history) ? answer.history : [],
    };
    loaded = true;
    pruneDrafts();
    renderAll({ focusKey });
  };

  // 409 — явная ошибка: черновики не трогаем, серверную версию видно после Reload.
  const showFailure = (error, fallback) => {
    if (error?.status === 409) showError(t.conflict);
    else showError(error?.message || fallback);
  };

  const act = async (extra, successMessage, focusKey = null) => {
    if (busy || !loaded) return false;
    const fk = focusKey ?? activeFocusKey();
    busy = true;
    syncDisabled();
    showText(t.working, "");
    try {
      const answer = await client.saveInstructionRegistry(projectId, {
        base_revision: state.revision,
        ...extra,
      });
      applyState(answer, fk);
      showOk(successMessage);
      return true;
    } catch (error) {
      showFailure(error, t.actionFailed);
      return false;
    } finally {
      busy = false;
      syncDisabled();
      if (fk && !restoreFocus(fk)) headingEl.focus?.();
    }
  };

  const load = async () => {
    const seq = ++loadSeq;
    busy = true;
    syncDisabled();
    showText(t.loading, "");
    try {
      const answer = await client.instructionRegistry(projectId);
      if (seq !== loadSeq) return;
      applyState(answer);
      showOk(t.loaded);
    } catch (error) {
      if (seq !== loadSeq) return;
      showFailure(error, t.loadFailed);
    } finally {
      if (seq === loadSeq) {
        busy = false;
        syncDisabled();
      }
    }
  };

  // Inline-добавление: текст уходит как content, название не требуется.
  // При неудаче введённый текст возвращается в поле того же раздела.
  const submitAddRule = async (sectionId, key, input) => {
    if (busy || state.archived || !loaded) return;
    const text = input.value.trim();
    if (!text) return;
    if (text.length > MAX_RULE_CHARS) {
      showError(t.overLimit(MAX_RULE_CHARS));
      return;
    }
    addDrafts.delete(key);
    const ok = await act(
      { action: "create_rule", section_id: sectionId, content: text },
      t.created,
      `add:${key}`,
    );
    const el = findByFocusKey(dialog, `add:${key}`);
    if (!ok) {
      addDrafts.set(key, text);
      renderList();
      const restored = findByFocusKey(dialog, `add:${key}`);
      if (restored) {
        restored.value = text;
        restored.focus?.();
      }
    } else if (el) {
      el.value = "";
    }
  };

  const submitNewSection = async () => {
    if (busy || state.archived || !loaded) return;
    const title = newSectionInput.value.trim();
    if (!title) {
      showError(t.sectionTitleRequired);
      newSectionInput.focus?.();
      return;
    }
    const known = new Set(state.sections.map((section) => String(section.id)));
    const ok = await act({ action: "create_section", title }, t.sectionCreated, "new-section");
    if (!ok) return;
    newSectionInput.value = "";
    const fresh = state.sections.find((section) => !known.has(String(section.id)));
    if (fresh) {
      collapsed.delete(sectionKeyOf(fresh.id));
      renderAll({ focusKey: `add:${sectionKeyOf(fresh.id)}` });
    }
  };

  // -- Защита черновиков ---------------------------------------------------------

  const onBeforeUnload = (event) => {
    if (!anyDirty()) return;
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

  const tryClose = () => {
    if (busy) return false;
    if (anyDirty() && !ask(t.discardConfirm)) {
      if (view === "detail") contentInput.focus?.();
      return false;
    }
    closeDialog();
    return true;
  };

  // requestClose: с экрана детали/предложений это «Назад», со списка — закрытие.
  const requestClose = () => {
    if (busy) return false;
    if (view !== "list") {
      goBack();
      return false;
    }
    return tryClose();
  };

  // -- События статичных контролов ----------------------------------------------

  searchInput.addEventListener("input", () => {
    query = searchInput.value;
    const y = scroller.scrollTop || 0;
    renderList();
    scroller.scrollTop = y;
  });
  searchInput.addEventListener("keydown", (event) => {
    if (event?.key === "Enter") event?.preventDefault?.();
    else if (event?.key === "Escape" && searchInput.value) {
      event?.preventDefault?.();
      event?.stopPropagation?.();
      searchInput.value = "";
      query = "";
      renderList();
    }
  });
  newSectionInput.addEventListener("keydown", (event) => {
    if (event?.key === "Enter") {
      event?.preventDefault?.();
      void submitNewSection();
    }
  });
  newSectionBtn.addEventListener("click", () => void submitNewSection());

  backBtn.addEventListener("click", () => goBack());
  proposalsBtn.addEventListener("click", () => {
    if (busy) return;
    proposalsReturn = view;
    showView("proposals", { focusHeading: true });
  });
  pendingBtn.addEventListener("click", () => {
    if (busy) return;
    proposalsReturn = "detail";
    showView("proposals", { focusHeading: true });
  });
  reloadBtn.addEventListener("click", () => {
    if (busy) return;
    if (anyDirty() && !ask(t.discardConfirm)) return;
    drafts.clear();
    void load();
  });
  closeBtn.addEventListener("click", () => tryClose());

  titleInput.addEventListener("input", () => {
    const rule = ruleById(selectedRuleId);
    if (!rule) return;
    ensureDraft(rule).title = titleInput.value;
    updateDetailUI();
  });
  contentInput.addEventListener("input", () => {
    const rule = ruleById(selectedRuleId);
    if (!rule) return;
    ensureDraft(rule).content = contentInput.value;
    updateDetailUI();
  });
  detailSaveBtn.addEventListener("click", async () => {
    const rule = ruleById(selectedRuleId);
    if (!rule || busy || state.archived) return;
    if (contentInput.value.length > MAX_RULE_CHARS) {
      showError(t.overLimit(MAX_RULE_CHARS));
      updateDetailUI();
      return;
    }
    const ok = await act(
      { action: "update_rule", rule_id: rule.id, title: titleInput.value, content: contentInput.value },
      t.saved,
      "rule-save",
    );
    if (ok) {
      drafts.delete(rule.id);
      updateDetailUI();
    }
  });
  detailRevertBtn.addEventListener("click", () => {
    const rule = ruleById(selectedRuleId);
    if (!rule || busy) return;
    drafts.delete(rule.id);
    renderDetail();
    showText("", "");
    titleInput.focus?.();
  });

  dialog.addEventListener("cancel", (event) => {
    if (view !== "list") {
      event?.preventDefault?.();
      goBack();
      return;
    }
    if (anyDirty() && !ask(t.discardConfirm)) {
      event?.preventDefault?.();
      return;
    }
    cleanup();
  });
  dialog.addEventListener("close", () => {
    cleanup();
    dialog.remove();
  });

  // Для тестов и вызывающего кода: «Назад»/закрытие с защитой черновика, проверка грязи.
  dialog.requestClose = requestClose;
  dialog.isDirty = anyDirty;
  dialog.goBack = goBack;

  document.body.append(dialog);
  // Модальный диалог, где платформа умеет; под fake DOM тестов — просто открытый.
  if (typeof dialog.showModal === "function") dialog.showModal();
  else dialog.open = true;
  try {
    globalThis.addEventListener?.("beforeunload", onBeforeUnload);
  } catch {
    // Без beforeunload остаётся confirm при закрытии.
  }
  renderAll();
  void load();
  return dialog;
}
