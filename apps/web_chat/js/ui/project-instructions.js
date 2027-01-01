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
 *         rules:[{id,section_id,title,content,enabled,origin,delivery_systems}],
 *         systems:[{key,name}] (системы межсистемной передачи правила),
 *         proposals:[{id,operation,rule_id,before,after,reason,author}],
 *         history:[{id,rule_id,action,author,before,after}]}
 *     (before/after — правило или null; section_id null = «Общие»)
 *   POST туда же: {base_revision, action: "create_rule"|"update_rule"|
 *     "create_section"|"accept"|"reject"|"restore_rule", rule_id?,
 *     section_id?, title?, content?, enabled?, proposal_id?, history_id?}
 *     -> тот же объект; 409 — ревизия на сервере уже другая.
 */

import { h, icon, replace } from "../lib/dom.js";
import { api } from "../net/api.js";
import { ICONS } from "./icons.js";

// -- Локализация ---------------------------------------------------------------
// В остальном UI общий i18n отсутствует, поэтому панель несёт свой словарь
// en/ru и выбирает язык из явного параметра, затем из языка браузера.

const STRINGS = {
  en: {
    title: (name) => `Project instructions${name ? ` — ${name}` : ""}`,
    heading: "Instructions",
    intro: "Rules this project follows. Changes apply from the next request in the main chat.",
    back: "Back",
    allInstructions: "All instructions",
    cancel: "Cancel",
    create: "Create",
    add: "Add",
    group: "Group",
    addRuleIn: (name) => `Add a rule to ${name}`,
    appliesNext: "Changes apply from the next message",
    close: "Close",
    reload: "Reload",
    save: "Save",
    revert: "Revert changes",
    searchLabel: "Search rules",
    searchPlaceholder: "Search by title or text",
    general: "General",
    newSection: "New section",
    newSectionPlaceholder: "Group title",
    sectionTitleRequired: "Enter a group title.",
    addSection: "Add section",
    addRule: "Add rule",
    addRulePlaceholder: "Add a rule and press Enter…",
    untitled: "(untitled)",
    empty: "(empty)",
    none: "(none)",
    noRules: "No rules in this section yet.",
    noSearchResults: "Nothing matches the search.",
    originUser: "From you",
    originAgent: "From an agent",
    originAgentNamed: (name) => `From an agent · ${name}`,
    provenanceUser: "From you. This shows where the rule came from — not who edited it last.",
    provenanceAgent: (name) =>
      `From an agent${name ? ` (${name})` : ""}. This shows where the rule came from — not who edited it last.`,
    provenanceUnknown: "Where this rule came from is not specified; it does not say who edited it last.",
    authorAgent: "agent",
    authorAgentNamed: (name) => `agent · ${name}`,
    authorYou: "you",
    openRule: (name) => `Open rule: ${name}`,
    enabledOn: "On",
    enabledOff: "Off",
    toggleRule: (name, on) => `Turn “${name}” ${on ? "off" : "on"}`,
    pendingProposal: "proposal waiting",
    viewProposal: "View the proposal",
    ruleTitle: "Title",
    ruleTitlePlaceholder: "Optional title",
    ruleContent: "Rule text",
    ruleContentPlaceholder: "What should hold in this project…",
    delivery: "Transfer to other systems",
    deliveryHint:
      "Internal executors always receive every published active rule. Ticked systems only limit transfer to other systems; none ticked — the rule is not transferred to any other system.",
    deliveryNoSystems: "No systems available to choose from.",
    proposals: "Proposals",
    proposalsHint:
      "A proposal changes nothing until you accept it. Its author is shown separately from the rule it would change.",
    proposalAuthor: (who) => `Proposal author: ${who}`,
    currentOriginUser: "Current rule: from you",
    currentOriginAgent: "Current rule: from an agent",
    noProposals: "No proposals waiting for review.",
    accept: "Accept",
    reject: "Reject",
    before: "Before",
    after: "After",
    noChanges: "No field changes.",
    fieldTitle: "Title",
    fieldContent: "Text",
    fieldEnabled: "Enabled",
    fieldSection: "Group",
    fieldDelivery: "Transfer to other systems",
    operations: {
      create: "Create", create_rule: "Create", update: "Update", update_rule: "Update",
      delete: "Delete", archive_rule: "Archive", replace_block: "Block update",
    },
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
    heading: "Инструкции",
    intro: "Правила этого проекта. Изменения применяются со следующего запроса основного чата.",
    back: "Назад",
    allInstructions: "Все инструкции",
    cancel: "Отмена",
    create: "Создать",
    add: "Добавить",
    group: "Группа",
    addRuleIn: (name) => `Добавить правило в «${name}»`,
    appliesNext: "Изменения применятся со следующего сообщения",
    close: "Закрыть",
    reload: "Обновить",
    save: "Сохранить",
    revert: "Сбросить изменения",
    searchLabel: "Поиск правил",
    searchPlaceholder: "Поиск по названию или тексту",
    general: "Общие",
    newSection: "Новый раздел",
    newSectionPlaceholder: "Название группы",
    sectionTitleRequired: "Введите название группы.",
    addSection: "Добавить раздел",
    addRule: "Добавить правило",
    addRulePlaceholder: "Добавить правило и нажать Enter…",
    untitled: "(без названия)",
    empty: "(пусто)",
    none: "(нет)",
    noRules: "В этом разделе правил пока нет.",
    noSearchResults: "По поиску ничего не найдено.",
    originUser: "От вас",
    originAgent: "От агента",
    originAgentNamed: (name) => `От агента · ${name}`,
    provenanceUser: "От вас. Подпись показывает, откуда правило появилось в реестре, а не кто менял его последним.",
    provenanceAgent: (name) =>
      `От агента${name ? ` ${name}` : ""}. Подпись показывает, откуда правило появилось в реестре, а не кто менял его последним.`,
    provenanceUnknown: "Откуда появилось это правило, не указано; это не говорит, кто менял его последним.",
    authorAgent: "агент",
    authorAgentNamed: (name) => `агент · ${name}`,
    authorYou: "вы",
    openRule: (name) => `Открыть правило: ${name}`,
    enabledOn: "Включено",
    enabledOff: "Выключено",
    toggleRule: (name, on) => `${on ? "Выключить" : "Включить"} правило «${name}»`,
    pendingProposal: "есть предложение",
    viewProposal: "Смотреть предложение",
    ruleTitle: "Заголовок",
    ruleTitlePlaceholder: "Необязательный заголовок",
    ruleContent: "Текст правила",
    ruleContentPlaceholder: "Что должно соблюдаться в этом проекте…",
    delivery: "Передача в другие системы",
    deliveryHint:
      "Внутренние исполнители всегда получают все опубликованные активные правила. Отмеченные системы лишь ограничивают передачу в другие системы; ничего не отмечено — правило не передаётся ни в одну другую систему.",
    deliveryNoSystems: "Нет доступных систем для выбора.",
    proposals: "Предложения",
    proposalsHint:
      "Предложение ничего не меняет, пока вы его не примете. Его автор показан отдельно от правила, которое оно изменит.",
    proposalAuthor: (who) => `Автор предложения: ${who}`,
    currentOriginUser: "Текущее правило: от вас",
    currentOriginAgent: "Текущее правило: от агента",
    noProposals: "Нет предложений, ожидающих ревью.",
    accept: "Принять",
    reject: "Отклонить",
    before: "До",
    after: "После",
    noChanges: "Изменений полей нет.",
    fieldTitle: "Заголовок",
    fieldContent: "Текст",
    fieldEnabled: "Активность",
    fieldSection: "Группа",
    fieldDelivery: "Передача в другие системы",
    operations: {
      create: "Создание", create_rule: "Создание", update: "Изменение", update_rule: "Изменение",
      delete: "Удаление", archive_rule: "В архив", replace_block: "Замена блока",
    },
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
  let state = { revision: 0, archived: false, sections: [], systems: [], rules: [], proposals: [], history: [] };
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
  let groupFormOpen = false; // inline-форма «+ Группа» открыта по кнопке, не постоянная
  let openAddKey = null; // раздел, где открыт inline-ввод правила (по «+»), иначе null
  const drafts = new Map(); // ruleId -> {title, content, section_id}
  const addDrafts = new Map(); // sectionKey -> текст inline-добавления
  const scrolls = { list: 0, detail: 0, proposals: 0 };

  const ruleById = (id) => state.rules.find((rule) => rule.id === id) ?? null;
  const sectionTitleOf = (id) =>
    id == null ? t.general : state.sections.find((section) => section.id === id)?.title ?? t.general;
  const displayTitle = (rule) => rule?.title?.trim() || firstLine(rule?.content) || t.untitled;
  // Происхождение правила (origin) — не последний редактор: подпись «От вас»/
  // «От агента» берётся только из origin; имя — только из created_by вида
  // agent:
  // Непрозрачные технические пометки (длинные hex/uuid) именем не показываем.
  const readableName = (raw) => {
    const name = String(raw ?? "").trim();
    if (!name || /[:/\\]/.test(name) || /^(?:[0-9a-f]{8,}(?:-[0-9a-f]{4,})*|[0-9a-f]{16,}|\d+)$/i.test(name)) return "";
    return name;
  };
  const agentNameOf = (value) => {
    const match = /^agent:(.+)$/.exec(String(value ?? "").trim());
    return match ? readableName(match[1]) : "";
  };
  const originInfo = (rule) => {
    if (!rule || (rule.origin !== "user" && rule.origin !== "agent")) return { kind: null, name: "" };
    return { kind: rule.origin, name: rule.origin === "agent" ? agentNameOf(rule.created_by) : "" };
  };
  const originLabel = (rule) => {
    const { kind, name } = originInfo(rule);
    if (kind === "user") return t.originUser;
    if (kind === "agent") return name ? t.originAgentNamed(name) : t.originAgent;
    return "";
  };
  const provenanceText = (rule) => {
    const { kind, name } = originInfo(rule);
    if (kind === "user") return t.provenanceUser;
    if (kind === "agent") return t.provenanceAgent(name);
    return t.provenanceUnknown;
  };
  // Автор предложения/истории — отдельной строкой; технические коды не показываем.
  const formatActor = (raw) => {
    const value = String(raw ?? "").trim();
    if (!value) return "";
    const named = agentNameOf(value);
    if (named) return t.authorAgentNamed(named);
    if (/^agent:/.test(value)) return t.authorAgent;
    if (value === "agent") return t.authorAgent;
    if (value === "user") return t.authorYou;
    return readableName(value);
  };
  const pendingCountByRule = () => {
    const counts = new Map();
    for (const proposal of state.proposals) {
      if (proposal.rule_id != null) counts.set(proposal.rule_id, (counts.get(proposal.rule_id) ?? 0) + 1);
    }
    return counts;
  };
  // Списки ключей систем сравниваем как множества (порядок не важен).
  const sameKeys = (a, b) => {
    const left = Array.isArray(a) ? a : [];
    const right = Array.isArray(b) ? b : [];
    return left.length === right.length && left.every((key) => right.includes(key));
  };
  const ensureDraft = (rule) => {
    if (!drafts.has(rule.id)) {
      drafts.set(rule.id, {
        title: rule.title ?? "", content: rule.content ?? "", section_id: rule.section_id ?? null,
        delivery_systems: [...(rule.delivery_systems ?? [])],
      });
    }
    return drafts.get(rule.id);
  };
  const draftMatchesRule = (draft, rule) =>
    draft.title === (rule.title ?? "") &&
    draft.content === (rule.content ?? "") &&
    (draft.section_id ?? null) === (rule.section_id ?? null) &&
    sameKeys(draft.delivery_systems, rule.delivery_systems);
  const isRuleDirty = (rule) => {
    const draft = drafts.get(rule.id);
    return Boolean(draft && !draftMatchesRule(draft, rule));
  };
  const anyDirty = () => state.rules.some(isRuleDirty);
  // Черновик, совпадающий с сервером, больше не черновик; правило исчезло — черновик не нужен.
  const pruneDrafts = () => {
    for (const [id, draft] of [...drafts]) {
      const rule = ruleById(id);
      if (!rule || draftMatchesRule(draft, rule)) {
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

  // Верхняя панель прототипа: GRID / проект, справа — обновление и закрытие.
  const archivedBadge = h("span.instructionRegistry__badge", { text: t.archivedBadge, hidden: true });
  const reloadBtn = h(
    "button.iconBtn.instructionRegistry__reload",
    { type: "button", "aria-label": t.reload, title: t.reload, dataset: { focusKey: "reload" } },
    icon(ICONS.repeat, 16),
  );
  const closeBtn = h(
    "button.iconBtn.instructionRegistry__close",
    { type: "button", "aria-label": t.close, title: t.close, dataset: { focusKey: "close" } },
    icon(ICONS.close, 16),
  );
  const header = h(
    "header.instructionRegistry__header",
    {},
    h("span.instructionRegistry__brand", { text: "GRID" }),
    h("span.instructionRegistry__crumbSep", { text: "/", "aria-hidden": "true" }),
    h("span.instructionRegistry__crumb", { text: projectTitle || t.heading, title: projectTitle }),
    h("span.instructionRegistry__spacer", {}),
    archivedBadge,
    reloadBtn,
    closeBtn,
  );

  const backLink = (label, className, focusKey) =>
    h(
      `button.${className}`,
      { type: "button", dataset: { focusKey } },
      h("span.instructionRegistry__backIcon", {}, icon(ICONS.chevron, 15)),
      label,
    );

  // Экран списка: заголовок и тулбар статичны; постоянны только поиск и кнопки.
  // Ввод группы и правила — inline, по нажатию кнопок, без постоянных форм.
  const headingEl = h("h1.instructionRegistry__heading", {
    text: t.heading, tabindex: "-1", dataset: { focusKey: "heading" },
  });
  const searchInput = h("input.instructionRegistry__search", {
    type: "search",
    placeholder: t.searchPlaceholder,
    "aria-label": t.searchLabel,
    dataset: { focusKey: "search" },
  });
  const proposalsBtn = h("button.instructionRegistry__proposalsBtn", {
    type: "button", dataset: { focusKey: "proposals-open" },
  }, t.proposals);
  const addGroupBtn = h(
    "button.btn.btn--primary.instructionRegistry__addGroupBtn.instructionRegistry__newSectionBtn",
    { type: "button", dataset: { focusKey: "add-group", mutation: "1" } },
    icon(ICONS.plus, 14),
    t.group,
  );
  const sectionsBox = h("div.instructionRegistry__sections");
  const newSectionInput = h("input.control.instructionRegistry__newSectionTitle", {
    placeholder: t.newSectionPlaceholder,
    "aria-label": t.newSectionPlaceholder,
    maxlength: String(MAX_TITLE_CHARS),
    dataset: { focusKey: "new-section" },
  });
  const newSectionBtn = h("button.btn.btn--primary.instructionRegistry__createGroupBtn", {
    type: "button", text: t.create, dataset: { focusKey: "group-create", mutation: "1" },
  });
  const cancelGroupBtn = h("button.btn.btn--ghost.instructionRegistry__cancelGroupBtn", {
    type: "button", text: t.cancel, dataset: { focusKey: "group-cancel" },
  });
  const groupForm = h(
    "div.instructionRegistry__groupForm",
    { hidden: true },
    newSectionInput,
    newSectionBtn,
    cancelGroupBtn,
  );
  const listScreen = h(
    "section.instructionRegistry__screen",
    { "aria-label": t.heading },
    h(
      "div.instructionRegistry__head",
      {},
      headingEl,
      h(
        "div.instructionRegistry__toolbar",
        {},
        h(
          "label.instructionRegistry__searchField",
          {},
          h("span.instructionRegistry__searchIcon", {}, icon(ICONS.search, 16)),
          searchInput,
        ),
        proposalsBtn,
        addGroupBtn,
      ),
      groupForm,
    ),
    sectionsBox,
  );

  // Экран одного правила — документ: заголовок и текст без рамок форм,
  // происхождение и выбор группы — отдельными строками под заголовком.
  const backBtn = backLink(t.allInstructions, "instructionRegistry__back", "back");
  const titleInput = h("textarea.instructionRegistry__title", {
    rows: "1",
    placeholder: t.ruleTitlePlaceholder,
    "aria-label": t.ruleTitle,
    maxlength: String(MAX_TITLE_CHARS),
    dataset: { focusKey: "rule-title" },
  });
  const detailMeta = h("p.instructionRegistry__meta", { text: "" });
  const detailDirty = h("span.instructionRegistry__dirty", { text: t.dirtyNote, hidden: true });
  const pendingBtn = h(
    "button.instructionRegistry__pending",
    { type: "button", hidden: true, dataset: { focusKey: "pending-open" } },
    t.viewProposal,
    h("span.instructionRegistry__pendingIcon", {}, icon(ICONS.chevron, 13)),
  );
  const detailProvenance = h("p.instructionRegistry__provenance", { text: "" });
  const sectionSelect = h("select.control.instructionRegistry__sectionSelect", {
    "aria-label": t.group,
    dataset: { focusKey: "rule-section" },
  });
  const contentInput = h("textarea.instructionRegistry__editor", {
    rows: 10,
    maxlength: String(MAX_RULE_CHARS),
    placeholder: t.ruleContentPlaceholder,
    "aria-label": t.ruleContent,
    spellcheck: "false",
    dataset: { focusKey: "rule-content" },
  });
  const deliveryBox = h("div.instructionRegistry__deliveryOptions", {});
  let deliveryInputs = [];
  const deliveryField = h(
    "div.field.instructionRegistry__deliveryField",
    {},
    h("span.instructionRegistry__label", { text: t.delivery }),
    deliveryBox,
    h("p.instructionRegistry__hint", { text: t.deliveryHint }),
  );
  const detailNote = h("span.instructionRegistry__note", { text: t.appliesNext });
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
    backBtn,
    titleInput,
    h("div.instructionRegistry__detailMetaRow", {}, detailMeta, detailDirty),
    pendingBtn,
    detailProvenance,
    h(
      "label.field.instructionRegistry__groupField",
      {},
      h("span.instructionRegistry__label", { text: t.group }),
      sectionSelect,
    ),
    contentInput,
    deliveryField,
    h("div.instructionRegistry__detailActions", {}, detailNote, detailRevertBtn, detailSaveBtn),
    h("hr.instructionRegistry__docRule", {}),
    h("h3.instructionRegistry__subheading", { text: t.history }),
    historyBox,
  );

  const proposalsBox = h("div.instructionRegistry__proposalsList");
  const proposalsHeadingEl = h("h2.instructionRegistry__proposalsHeading", {
    text: t.proposals, tabindex: "-1", dataset: { focusKey: "proposals-heading" },
  });
  const proposalsScreen = h(
    "section.instructionRegistry__screen",
    { "aria-label": t.proposals, hidden: true },
    backLink(t.back, "instructionRegistry__proposalsBack", "proposals-back"),
    proposalsHeadingEl,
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

  // Значение селекта группы: "" — «Общие» (section_id null).
  const selectedSectionId = () => (sectionSelect.value ? String(sectionSelect.value) : null);
  const selectedDeliverySystems = () =>
    deliveryInputs.filter((input) => input.checked).map((input) => String(input.value));
  const systemNameOf = (key) =>
    state.systems.find((system) => system.key === key)?.name || key;

  const updateDetailUI = () => {
    const rule = ruleById(selectedRuleId);
    const dirty = Boolean(
      rule &&
        (titleInput.value !== (rule.title ?? "") ||
          contentInput.value !== (rule.content ?? "") ||
          selectedSectionId() !== (rule.section_id ?? null) ||
          !sameKeys(selectedDeliverySystems(), rule.delivery_systems ?? [])),
    );
    detailDirty.hidden = !dirty;
    detailSaveBtn.disabled = busy || !loaded || !dirty || state.archived;
    detailRevertBtn.disabled = busy || !dirty;
  };

  const syncDisabled = () => {
    for (const button of dialog.querySelectorAll("button")) {
      // Мутирующие кнопки требуют загруженного состояния; навигация и
      // «Обновить» остаются доступны, чтобы можно было повторить загрузку.
      const mutation = button.dataset.mutation === "1";
      button.disabled = busy || (mutation && (state.archived || !loaded));
    }
    // Inline-поля добавления создаются в renderList с disabled=busy; без
    // этого прохода они остались бы отключены после загрузки/действия.
    for (const input of dialog.querySelectorAll(".instructionRegistry__addInput")) {
      input.disabled = busy || state.archived || !loaded;
    }
    newSectionInput.disabled = busy || state.archived || !loaded;
    titleInput.disabled = busy || state.archived || !ruleById(selectedRuleId);
    contentInput.disabled = busy || state.archived || !ruleById(selectedRuleId);
    sectionSelect.disabled = busy || state.archived || !ruleById(selectedRuleId);
    for (const input of deliveryInputs) {
      input.disabled = busy || state.archived || !ruleById(selectedRuleId);
    }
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
  // Фокус на заголовок текущего экрана, когда восстанавливать нечего.
  const focusScreenHeading = () => {
    if (view === "detail") titleInput.focus?.();
    else if (view === "proposals") proposalsHeadingEl.focus?.();
    else headingEl.focus?.();
  };

  // -- Рендер ------------------------------------------------------------------

  const renderHeader = () => {
    archivedBadge.hidden = !state.archived;
    proposalsBtn.textContent = "";
    proposalsBtn.append(t.proposals);
    if (state.proposals.length) {
      proposalsBtn.append(
        h("span.instructionRegistry__count", { text: String(state.proposals.length) }),
      );
    }
  };

  const matchesQuery = (rule, q) =>
    !q ||
    [rule.title, rule.content, sectionTitleOf(rule.section_id)]
      .join("\n")
      .toLowerCase()
      .includes(q);

  const ruleRow = (rule, pending) => {
    const title = displayTitle(rule);
    const openBtn = h(
      "button.instructionRegistry__rowOpen",
      {
        type: "button",
        "aria-label": t.openRule(title),
        dataset: { focusKey: `open:${rule.id}` },
      },
      h("span.instructionRegistry__rowTitle", { text: title }),
    );
    openBtn.addEventListener("click", () => openRule(rule.id));
    const toggle = h(
      "button.instructionRegistry__switch",
      {
        type: "button",
        role: "switch",
        "aria-checked": String(rule.enabled),
        "aria-label": t.toggleRule(title, rule.enabled),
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
    const origin = originLabel(rule);
    const meta = h(
      "span.instructionRegistry__rowMeta",
      {},
      origin
        ? h("span.instructionRegistry__origin", {
            text: origin,
            class: rule.origin === "agent" ? "is-agent" : "is-user",
          })
        : null,
      pending ? h("span.instructionRegistry__pendingBadge", { text: t.pendingProposal }) : null,
    );
    return h(
      "div.instructionRegistry__row",
      { class: rule.enabled ? "" : "is-off" },
      openBtn,
      meta.childNodes.length ? meta : null,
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
      } else if (event?.key === "Escape") {
        event?.preventDefault?.();
        openAddKey = null;
        renderList();
        restoreFocus(`add-open:${key}`);
      }
    });
    const addBtn = h(
      "button.btn.btn--primary.instructionRegistry__addBtn",
      {
        type: "button",
        text: t.add,
        "aria-label": t.addRuleIn(sectionTitleOf(sectionId)),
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
        h("span.instructionRegistry__chevron", {}, icon(ICONS.chevronDown, 14)),
        h("span.instructionRegistry__sectionName", { text: group.title }),
        h("span.instructionRegistry__sectionCount", { text: String(visible.length) }),
      );
      toggle.addEventListener("click", () => {
        if (collapsed.has(group.key)) collapsed.delete(group.key);
        else collapsed.add(group.key);
        const fk = activeFocusKey() ?? `section-toggle:${group.key}`;
        renderList();
        restoreFocus(fk);
      });
      // Плюс у каждой группы открывает inline-ввод правила в ней (не постоянная форма).
      const plusBtn = h(
        "button.iconBtn.instructionRegistry__addRuleBtn",
        {
          type: "button",
          "aria-label": t.addRuleIn(group.title),
          title: t.addRuleIn(group.title),
          dataset: { focusKey: `add-open:${group.key}`, mutation: "1" },
        },
        icon(ICONS.plus, 16),
      );
      plusBtn.disabled = busy || state.archived || !loaded;
      plusBtn.addEventListener("click", () => {
        if (busy || state.archived || !loaded) return;
        collapsed.delete(group.key);
        openAddKey = openAddKey === group.key ? null : group.key;
        renderList();
        restoreFocus(openAddKey === group.key ? `add:${group.key}` : `add-open:${group.key}`);
      });
      const bodyChildren = [];
      if (!visible.length) bodyChildren.push(h("p.instructionRegistry__empty", { text: t.noRules }));
      for (const rule of visible) bodyChildren.push(ruleRow(rule, pending.get(rule.id) ?? 0));
      if (openAddKey === group.key) bodyChildren.push(addRuleForm(group.id, group.key));
      const body = h("div.instructionRegistry__sectionBody", { hidden: folded || undefined }, ...bodyChildren);
      body.hidden = folded;
      rendered.push(
        h(
          "section.instructionRegistry__section",
          { "aria-label": group.title },
          h("div.instructionRegistry__sectionHead", {}, toggle, plusBtn),
          body,
        ),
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
        // Строка истории документа: действие, отдельный автор (если читаем),
        // превью версии и откат; полное сравнение — под «Показать версию».
        const actor = entry.author ? formatActor(entry.author) : "";
        const previewSource = entry.after ?? entry.before ?? null;
        const preview = previewSource ? firstLine(previewSource.content || previewSource.title) : "";
        return h(
          "article.instructionRegistry__historyEntry",
          {},
          h(
            "div.instructionRegistry__historyRow",
            {},
            h("span.instructionRegistry__historyWhat", {
              text: t.actionLabels[entry.action] ?? "",
            }),
            actor ? h("span.instructionRegistry__historyAuthor", { text: t.author(actor) }) : null,
            preview ? h("span.instructionRegistry__historyPreview", { text: `«${preview}»` }) : null,
            restoreBtn,
          ),
          texts,
        );
      }),
    );
  };

  const renderDetail = () => {
    const rule = ruleById(selectedRuleId);
    if (!rule) {
      titleInput.value = "";
      contentInput.value = "";
      sectionSelect.value = "";
      replace(sectionSelect);
      deliveryInputs = [];
      replace(deliveryBox, h("p.instructionRegistry__hint", { text: t.deliveryNoSystems }));
      detailMeta.textContent = "";
      detailProvenance.textContent = "";
      pendingBtn.hidden = true;
      replace(historyBox, h("p.instructionRegistry__empty", { text: t.noRuleHistory }));
      updateDetailUI();
      return;
    }
    const draft = drafts.get(rule.id);
    titleInput.value = draft ? draft.title : (rule.title ?? "");
    contentInput.value = draft ? draft.content : (rule.content ?? "");
    // Группа правила: «Общие» (null) первым пунктом, дальше разделы сервера.
    // Fake DOM не синхронизирует option.value с атрибутом — значение ставим селекту.
    const currentSection = draft ? (draft.section_id ?? null) : (rule.section_id ?? null);
    replace(
      sectionSelect,
      h("option", { value: "" }, t.general),
      ...state.sections.map((section) => h("option", { value: String(section.id) }, section.title)),
    );
    sectionSelect.value = currentSection == null ? "" : String(currentSection);
    // Межсистемная передача: системы пространства + ключи текущего выбора (система могла
    // исчезнуть из реестра — её ключ не теряем, владелец снимет сам).
    const currentDelivery = draft ? (draft.delivery_systems ?? []) : (rule.delivery_systems ?? []);
    const deliveryOptions = [...state.systems];
    for (const key of currentDelivery) {
      if (!deliveryOptions.some((system) => system.key === key)) {
        deliveryOptions.push({ key, name: key });
      }
    }
    deliveryInputs = [];
    const deliveryLabels = deliveryOptions.map((system) => {
      const input = h("input.instructionRegistry__deliveryInput", {
        type: "checkbox",
        dataset: { focusKey: `delivery:${system.key}` },
      });
      input.value = system.key;
      input.checked = currentDelivery.includes(system.key);
      input.addEventListener("change", () => {
        const current = ruleById(selectedRuleId);
        if (!current) return;
        ensureDraft(current).delivery_systems = selectedDeliverySystems();
        updateDetailUI();
      });
      deliveryInputs.push(input);
      return h(
        "label.instructionRegistry__deliveryOption",
        {},
        input,
        h("span", { text: systemNameOf(system.key) }),
      );
    });
    replace(
      deliveryBox,
      ...(deliveryLabels.length
        ? deliveryLabels
        : [h("p.instructionRegistry__hint", { text: t.deliveryNoSystems })]),
    );
    detailMeta.textContent = rule.enabled ? t.enabledOn : t.enabledOff;
    detailProvenance.textContent = provenanceText(rule);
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
    ["delivery_systems", "fieldDelivery"],
  ];
  const fieldValue = (field, rule) => {
    if (rule == null) return null;
    if (field === "title" || field === "content") return rule[field] || null;
    if (field === "enabled") return rule.enabled == null ? null : Boolean(rule.enabled);
    if (field === "delivery_systems") return (rule.delivery_systems ?? []).join("\n");
    return rule.section_id ?? null;
  };
  const formatField = (field, rule) => {
    if (rule == null) return t.none;
    if (field === "title") return rule.title || t.empty;
    if (field === "content") return rule.content || t.empty;
    if (field === "enabled") return rule.enabled ? t.enabledOn : t.enabledOff;
    if (field === "delivery_systems") {
      const keys = rule.delivery_systems ?? [];
      return keys.length ? keys.map(systemNameOf).join(", ") : t.none;
    }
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
        // Автор предложения и происхождение текущего правила — разные строки:
        // принятие предложения не делает его автора автором правила задним числом.
        const actor = proposal.author ? formatActor(proposal.author) : "";
        const operation = proposal.operation ? (t.operations[proposal.operation] ?? "") : "";
        const currentOrigin =
          rule?.origin === "user"
            ? t.currentOriginUser
            : rule?.origin === "agent"
              ? t.currentOriginAgent
              : "";
        return h(
          "article.instructionRegistry__card",
          {},
          h(
            "div.instructionRegistry__cardHead",
            {},
            h("strong.instructionRegistry__proposalName", { text: name }),
            operation ? h("span.instructionRegistry__cardMeta", { text: operation }) : null,
          ),
          actor ? h("p.instructionRegistry__proposalAuthor", { text: t.proposalAuthor(actor) }) : null,
          currentOrigin ? h("p.instructionRegistry__currentOrigin", { text: currentOrigin }) : null,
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
    else if (focusHeading) focusScreenHeading();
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
      systems: Array.isArray(answer?.systems)
        ? answer.systems
            .map((system) => ({ key: String(system?.key ?? ""), name: String(system?.name ?? system?.key ?? "") }))
            .filter((system) => system.key)
        : [],
      rules: Array.isArray(answer?.rules)
        ? answer.rules.map((rule) => ({
            id: rule.id,
            section_id: rule.section_id ?? null,
            title: String(rule.title ?? ""),
            content: String(rule.content ?? ""),
            enabled: rule.enabled == null ? true : Boolean(rule.enabled),
            // Происхождение не выдумываем: нет поля — нет подписи в UI.
            origin: typeof rule.origin === "string" ? rule.origin : null,
            created_by: rule.created_by == null ? "" : String(rule.created_by),
            delivery_systems: Array.isArray(rule.delivery_systems)
              ? rule.delivery_systems.map((key) => String(key))
              : [],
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
      if (fk && !restoreFocus(fk)) focusScreenHeading();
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
    openAddKey = key;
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
    groupFormOpen = false;
    groupForm.hidden = true;
    const fresh = state.sections.find((section) => !known.has(String(section.id)));
    if (fresh) {
      collapsed.delete(sectionKeyOf(fresh.id));
      openAddKey = sectionKeyOf(fresh.id);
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
    } else if (event?.key === "Escape") {
      event?.preventDefault?.();
      groupFormOpen = false;
      groupForm.hidden = true;
      addGroupBtn.focus?.();
    }
  });
  newSectionBtn.addEventListener("click", () => void submitNewSection());
  // «+ Группа» всегда в тулбаре (и на пустом экране, и на мобильном):
  // открывает inline-ввод; повторное нажатие закрывает форму.
  addGroupBtn.addEventListener("click", () => {
    if (busy || state.archived || !loaded) return;
    groupFormOpen = !groupFormOpen;
    groupForm.hidden = !groupFormOpen;
    if (groupFormOpen) newSectionInput.focus?.();
  });
  cancelGroupBtn.addEventListener("click", () => {
    groupFormOpen = false;
    groupForm.hidden = true;
    addGroupBtn.focus?.();
  });

  backBtn.addEventListener("click", () => goBack());
  dialog.querySelector(".instructionRegistry__proposalsBack")?.addEventListener("click", () => goBack());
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
  sectionSelect.addEventListener("change", () => {
    const rule = ruleById(selectedRuleId);
    if (!rule) return;
    ensureDraft(rule).section_id = selectedSectionId();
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
    const body = {
      action: "update_rule", rule_id: rule.id, title: titleInput.value, content: contentInput.value,
    };
    // Группа меняется только при явном выборе в детали; null = «Общие».
    const nextSection = selectedSectionId();
    if (nextSection !== (rule.section_id ?? null)) body.section_id = nextSection;
    // Выбор систем межсистемной передачи меняется только явным выбором владельца в детали; внутренние исполнители от него не зависят.
    const nextDelivery = selectedDeliverySystems();
    if (!sameKeys(nextDelivery, rule.delivery_systems ?? [])) body.delivery_systems = nextDelivery;
    const ok = await act(body, t.saved, "rule-save");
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
