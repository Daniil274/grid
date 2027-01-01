/**
 * Реестр инструкций проекта (web_chat/js/ui/project-instructions.js).
 *
 * Что здесь проверяется: контракт GET/POST /api/projects/{id}/instruction-registry,
 * отдельные экраны списка/детали/предложений, поиск, разделы, inline-добавление
 * без названия, переключатель активности, черновик детали при «Назад»,
 * точечное сравнение предложений, откат по истории, 409 без потери черновика
 * и русская локаль. Оба размера экрана — CSSMedia в wiring-тесте.
 */

import { test } from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { installFakeDom } from "../fake_dom.mjs";

installFakeDom();
globalThis.location = { hash: "", pathname: "/", search: "", assign() {} };

const {
  openProjectInstructionsDialog,
  pickInstructionsLocale,
  projectInstructionsStrings,
  MAX_RULE_CHARS,
} = await import("../../apps/web_chat/js/ui/project-instructions.js");

const tick = () => new Promise((resolve) => setImmediate(resolve));

/** Сервер, отвечающий по очереди; запись `{__status, __body}` — ошибка. */
function serve(...answers) {
  const calls = [];
  const originalFetch = globalThis.fetch;
  globalThis.fetch = async (url, options = {}) => {
    calls.push({ url, method: options.method ?? "GET", body: options.body ? JSON.parse(options.body) : null });
    const answer = answers.length ? answers.shift() : {};
    const status = answer.__status ?? 200;
    return { ok: Math.floor(status / 100) === 2, status, json: async () => answer.__body ?? answer };
  };
  calls.restore = () => {
    globalThis.fetch = originalFetch;
  };
  return calls;
}

const posts = (calls) => calls.filter((call) => call.method === "POST");
const project = { id: "p1", title: "Project Alpha" };

const RULE_R1 = {
  id: "r1", section_id: null, title: "Be terse", content: "Be terse in answers.",
  enabled: true, origin: "user",
};

const baseState = () => ({
  revision: 3,
  archived: false,
  sections: [{ id: "s1", title: "Code" }],
  rules: [
    { ...RULE_R1 },
    { id: "r2", section_id: "s1", title: "", content: "Comments in Russian", enabled: true, origin: "agent", created_by: "agent:codex" },
    { id: "r3", section_id: "s1", title: "No tests", content: "Do not run tests", enabled: false, origin: "user" },
  ],
  proposals: [
    {
      id: "pr1", operation: "update", rule_id: "r1",
      before: { ...RULE_R1 },
      after: { ...RULE_R1, title: "Be terse and clear", enabled: false, section_id: "s1" },
      reason: "Missing clarity", author: "agent:codex",
    },
    {
      id: "pr2", operation: "create", rule_id: null,
      before: null,
      after: { id: "r9", section_id: "s1", title: "", content: "New agent rule.", enabled: true, origin: "agent" },
      reason: "Gap found", author: "agent",
    },
  ],
  history: [
    {
      id: "h1", rule_id: "r1", action: "update", author: "agent",
      before: { ...RULE_R1, title: "Old title" }, after: { ...RULE_R1 },
    },
    {
      id: "h2", rule_id: "r2", action: "create", author: "user",
      before: null, after: { id: "r2", section_id: "s1", title: "", content: "Comments in Russian", enabled: true, origin: "agent" },
    },
  ],
});

async function opened(answers, options = {}) {
  const calls = serve(...answers);
  const dialog = openProjectInstructionsDialog({
    project,
    locale: "en",
    confirmAction: () => true,
    ...options,
  });
  await tick();
  await tick();
  return { dialog, calls };
}

const screens = (dialog) => dialog.findAll("instructionRegistry__screen");
const rows = (dialog) => dialog.findAll("instructionRegistry__row");
const fire = (el, type, event = {}) => {
  for (const fn of el.listeners[type] ?? []) fn({ target: el, preventDefault() {}, stopPropagation() {}, ...event });
};
const typeInto = (el, text) => {
  el.value = text;
  fire(el, "input");
};
const pressEnter = (el) => fire(el, "keydown", { key: "Enter" });
const pressEscape = (el) => fire(el, "keydown", { key: "Escape" });
const choose = (el, value) => {
  el.value = value;
  fire(el, "change");
};
// «+» у группы: открывает inline-ввод правила именно в этой группе.
const openAddFor = (dialog, index) => {
  dialog.findAll("instructionRegistry__addRuleBtn")[index].click();
  return dialog.find("instructionRegistry__addInput");
};

test("loads the registry: general section first, one row per rule with author and state", async () => {
  const { dialog, calls } = await opened([baseState()]);
  try {
    assert.equal(calls[0].url, "/api/projects/p1/instruction-registry");
    assert.equal(calls[0].method, "GET");
    const toggles = dialog.findAll("instructionRegistry__sectionToggle").map((n) => n.textContent);
    assert.match(toggles[0], /General/);
    assert.match(toggles[1], /Code/);
    assert.equal(rows(dialog).length, 3);
    const openTitles = dialog.findAll("instructionRegistry__rowOpen").map((n) => n.textContent);
    assert.match(openTitles[0], /Be terse/);
    // Без заголовка ряд показывает первую строку текста правила.
    assert.match(openTitles[1], /Comments in Russian/);
    const origins = dialog.findAll("instructionRegistry__origin").map((n) => n.textContent);
    // Подпись происхождения, не последний редактор; имя агента — из created_by.
    assert.deepEqual(origins, ["From you", "From an agent · codex", "From you"]);
    // Одна строка на правило: ни превью второй строкой, ни текста состояния рядом.
    assert.equal(dialog.findAll("instructionRegistry__rowPreview").length, 0);
    assert.equal(dialog.findAll("instructionRegistry__state").length, 0);
    assert.doesNotMatch(dialog.textContent, /agent:codex/);
    assert.ok(dialog.find("instructionRegistry__pendingBadge"));
    const switches = dialog.findAll("instructionRegistry__switch");
    assert.deepEqual(switches.map((s) => s.getAttribute("aria-checked")), ["true", "true", "false"]);
    assert.equal(dialog.find("instructionRegistry__count").textContent, "2");
    // Постоянных форм нет: ввод правила и группы появляются только по кнопкам.
    assert.equal(dialog.findAll("instructionRegistry__addInput").length, 0);
    assert.equal(dialog.find("instructionRegistry__groupForm").hidden, true);
    assert.equal(dialog.findAll("instructionRegistry__addRuleBtn").length, 2);
    const addGroup = dialog.find("instructionRegistry__addGroupBtn");
    assert.match(addGroup.textContent, /Group/);
    assert.equal(addGroup.hidden, false);
    // Экран списка виден, детали и предложения скрыты.
    assert.equal(screens(dialog)[0].hidden, false);
    assert.equal(screens(dialog)[1].hidden, true);
    assert.equal(screens(dialog)[2].hidden, true);
    assert.deepEqual(posts(calls), []);
  } finally {
    calls.restore();
  }
});

test("search filters rows by title and content; empty sections disappear", async () => {
  const { dialog, calls } = await opened([baseState()]);
  try {
    const search = dialog.find("instructionRegistry__search");
    typeInto(search, "comments");
    assert.equal(rows(dialog).length, 1);
    assert.match(dialog.find("instructionRegistry__rowOpen").textContent, /Comments in Russian/);
    const toggles = dialog.findAll("instructionRegistry__sectionToggle").map((n) => n.textContent);
    assert.equal(toggles.length, 1);
    assert.match(toggles[0], /Code/);
    typeInto(search, "zzz-no-match");
    assert.equal(rows(dialog).length, 0);
    assert.match(dialog.textContent, /Nothing matches/);
  } finally {
    calls.restore();
  }
});

test("inline add on Enter creates a rule without a title, in the section of the field", async () => {
  const after = baseState();
  after.rules.push({ id: "r4", section_id: "s1", title: "", content: "New rule text", enabled: true, origin: "user" });
  const { dialog, calls } = await opened([baseState(), after]);
  try {
    // Постоянных полей нет: ввод открывает «+» именно у группы Code.
    assert.equal(dialog.findAll("instructionRegistry__addInput").length, 0);
    const addInput = openAddFor(dialog, 1);
    assert.equal(addInput.dataset.focusKey, "add:s1");
    assert.equal(document.activeElement?.dataset?.focusKey, "add:s1");
    // Пустой Enter ничего не отправляет.
    pressEnter(addInput);
    await tick();
    assert.deepEqual(posts(calls), []);
    typeInto(addInput, "New rule text");
    pressEnter(addInput);
    await tick();
    await tick();
    assert.equal(posts(calls).length, 1);
    assert.deepEqual(posts(calls)[0].body, {
      base_revision: 3, action: "create_rule", section_id: "s1", content: "New rule text",
    });
    assert.equal("title" in posts(calls)[0].body, false);
    assert.equal(rows(dialog).length, 4);
    // Форма осталась открытой, поле очищено, фокус вернулся в него же.
    const fresh = dialog.find("instructionRegistry__addInput");
    assert.equal(fresh.value, "");
    assert.equal(document.activeElement?.dataset?.focusKey, "add:s1");
  } finally {
    calls.restore();
  }
});

test("creating a section expands it and moves focus to its add field", async () => {
  const after = baseState();
  after.sections.push({ id: "s2", title: "Docs" });
  const { dialog, calls } = await opened([baseState(), after]);
  try {
    // «+ Группа» открывает inline-ввод; постоянной формы раздела нет.
    assert.equal(dialog.find("instructionRegistry__groupForm").hidden, true);
    dialog.find("instructionRegistry__addGroupBtn").click();
    assert.equal(dialog.find("instructionRegistry__groupForm").hidden, false);
    assert.equal(document.activeElement?.dataset?.focusKey, "new-section");
    typeInto(dialog.find("instructionRegistry__newSectionTitle"), "Docs");
    dialog.find("instructionRegistry__createGroupBtn").click();
    await tick();
    await tick();
    assert.deepEqual(posts(calls)[0].body, { base_revision: 3, action: "create_section", title: "Docs" });
    const toggles = dialog.findAll("instructionRegistry__sectionToggle").map((n) => n.textContent);
    assert.ok(toggles.some((text) => /Docs/.test(text)));
    assert.equal(dialog.find("instructionRegistry__newSectionTitle").value, "");
    // Новая группа открыта, inline-ввод правила — в ней, с фокусом.
    assert.equal(dialog.find("instructionRegistry__groupForm").hidden, true);
    assert.equal(dialog.findAll("instructionRegistry__addInput").length, 1);
    assert.equal(dialog.find("instructionRegistry__addInput").dataset.focusKey, "add:s2");
    assert.equal(document.activeElement?.dataset?.focusKey, "add:s2");
  } finally {
    calls.restore();
  }
});

test("collapsing a section flips aria-expanded and hides its body", async () => {
  const { dialog, calls } = await opened([baseState()]);
  try {
    const toggles = () => dialog.findAll("instructionRegistry__sectionToggle");
    const bodies = () => dialog.findAll("instructionRegistry__sectionBody");
    assert.equal(toggles()[1].getAttribute("aria-expanded"), "true");
    toggles()[1].click();
    assert.equal(toggles()[1].getAttribute("aria-expanded"), "false");
    assert.equal(bodies()[1].getAttribute("hidden") !== null, true);
    toggles()[1].click();
    assert.equal(toggles()[1].getAttribute("aria-expanded"), "true");
    assert.equal(bodies()[1].getAttribute("hidden"), null);
  } finally {
    calls.restore();
  }
});

test("detail is a separate screen; back keeps search, scroll, focus and the draft", async () => {
  const { dialog, calls } = await opened([baseState()]);
  try {
    typeInto(dialog.find("instructionRegistry__search"), "terse");
    assert.equal(rows(dialog).length, 1);
    const scroller = dialog.find("instructionRegistry__scroll");
    scroller.scrollTop = 42;
    dialog.find("instructionRegistry__rowOpen").click();
    // Отдельный экран детали: список скрыт, видны заголовок и многострочный текст.
    assert.equal(screens(dialog)[0].hidden, true);
    assert.equal(screens(dialog)[1].hidden, false);
    assert.equal(dialog.find("instructionRegistry__heading").textContent, "Instructions");
    assert.equal(dialog.find("instructionRegistry__title").value, "Be terse");
    assert.equal(dialog.find("instructionRegistry__editor").value, "Be terse in answers.");
    // Происхождение пояснено без заявления «последний редактор» — и группа выбирается.
    const provenance = dialog.find("instructionRegistry__provenance").textContent;
    assert.match(provenance, /From you/);
    assert.match(provenance, /not who edited it last/);
    const select = dialog.find("instructionRegistry__sectionSelect");
    assert.deepEqual(
      select.childNodes.map((option) => option.getAttribute("value")),
      ["", "s1"],
    );
    assert.equal(select.value, "");
    typeInto(dialog.find("instructionRegistry__editor"), "Edited draft text");
    assert.equal(dialog.find("instructionRegistry__dirty").hidden, false);
    assert.equal(dialog.isDirty(), true);
    dialog.find("instructionRegistry__back").click();
    // Назад: список с прежним поиском, прокруткой и фокусом на строке правила.
    assert.equal(screens(dialog)[0].hidden, false);
    assert.equal(screens(dialog)[1].hidden, true);
    assert.equal(dialog.find("instructionRegistry__search").value, "terse");
    assert.equal(rows(dialog).length, 1);
    assert.equal(scroller.scrollTop, 42);
    assert.equal(document.activeElement?.dataset?.focusKey, "open:r1");
    // Черновик и предупреждение переживают возврат в деталь.
    dialog.find("instructionRegistry__rowOpen").click();
    assert.equal(dialog.find("instructionRegistry__editor").value, "Edited draft text");
    assert.equal(dialog.find("instructionRegistry__dirty").hidden, false);
  } finally {
    calls.restore();
  }
});

test("saving a rule posts update_rule with title and content and clears the draft", async () => {
  const after = baseState();
  after.revision = 4;
  after.rules[0] = { ...RULE_R1, title: "Be clear", content: "Clear text." };
  const { dialog, calls } = await opened([baseState(), after]);
  try {
    dialog.find("instructionRegistry__rowOpen").click();
    typeInto(dialog.find("instructionRegistry__title"), "Be clear");
    typeInto(dialog.find("instructionRegistry__editor"), "Clear text.");
    dialog.find("instructionRegistry__save").click();
    await tick();
    await tick();
    assert.deepEqual(posts(calls)[0].body, {
      base_revision: 3, action: "update_rule", rule_id: "r1", title: "Be clear", content: "Clear text.",
    });
    assert.match(dialog.find("instructionRegistry__status").textContent, /Saved/);
    assert.equal(dialog.isDirty(), false);
    assert.equal(dialog.find("instructionRegistry__dirty").hidden, true);
    assert.equal(dialog.find("instructionRegistry__editor").value, "Clear text.");
  } finally {
    calls.restore();
  }
});

test("choosing a group in detail marks a draft; save sends section_id only when changed", async () => {
  const after = baseState();
  after.revision = 4;
  after.rules[0] = { ...RULE_R1, section_id: "s1" };
  const { dialog, calls } = await opened([baseState(), after]);
  try {
    dialog.find("instructionRegistry__rowOpen").click();
    const select = dialog.find("instructionRegistry__sectionSelect");
    choose(select, "s1");
    assert.equal(dialog.isDirty(), true);
    assert.equal(dialog.find("instructionRegistry__dirty").hidden, false);
    // Черновик группы переживает «Назад» так же, как текст.
    dialog.find("instructionRegistry__back").click();
    dialog.find("instructionRegistry__rowOpen").click();
    assert.equal(dialog.find("instructionRegistry__sectionSelect").value, "s1");
    dialog.find("instructionRegistry__save").click();
    await tick();
    await tick();
    assert.deepEqual(posts(calls)[0].body, {
      base_revision: 3, action: "update_rule", rule_id: "r1",
      title: "Be terse", content: "Be terse in answers.", section_id: "s1",
    });
    assert.equal(dialog.isDirty(), false);
  } finally {
    calls.restore();
  }
});

test("detail transfer checkboxes: draft, dirty and save sends delivery_systems only when changed", async () => {
  const state = baseState();
  state.systems = [
    { key: "sys-main", name: "Main system" },
    { key: "sys-other", name: "Other system" },
  ];
  state.rules[0] = { ...RULE_R1, delivery_systems: ["sys-other"] };
  const after = baseState();
  after.revision = 4;
  after.systems = state.systems;
  after.rules[0] = { ...RULE_R1, delivery_systems: ["sys-main", "sys-other"] };
  const { dialog, calls } = await opened([state, after]);
  try {
    dialog.find("instructionRegistry__rowOpen").click();
    const inputs = dialog.findAll("instructionRegistry__deliveryInput");
    assert.deepEqual(inputs.map((n) => n.value), ["sys-main", "sys-other"]);
    assert.deepEqual(inputs.map((n) => n.checked), [false, true]);
    assert.match(dialog.find("instructionRegistry__deliveryField").textContent, /Main system/);
    // Подсказка детали: внутренние исполнители получают все опубликованные
    // активные правила, выбор систем ограничивает только передачу в другие системы.
    const deliveryText = dialog.find("instructionRegistry__deliveryField").textContent;
    assert.match(deliveryText, /Transfer to other systems/);
    assert.match(deliveryText, /Internal executors always receive/);
    assert.doesNotMatch(deliveryText, /main chat only/);
    assert.equal(dialog.find("instructionRegistry__save").disabled, true);
    // Отметка системы владельца — черновик: dirty, кнопка сохранения жива.
    inputs[0].checked = true;
    fire(inputs[0], "change");
    assert.equal(dialog.isDirty(), true);
    assert.equal(dialog.find("instructionRegistry__save").disabled, false);
    // Черновик выбора систем переживает «Назад», как текст и группа.
    dialog.find("instructionRegistry__back").click();
    dialog.find("instructionRegistry__rowOpen").click();
    assert.deepEqual(
      dialog.findAll("instructionRegistry__deliveryInput").map((n) => n.checked),
      [true, true],
    );
    dialog.find("instructionRegistry__save").click();
    await tick();
    await tick();
    assert.deepEqual(posts(calls)[0].body, {
      base_revision: 3, action: "update_rule", rule_id: "r1",
      title: "Be terse", content: "Be terse in answers.",
      delivery_systems: ["sys-main", "sys-other"],
    });
    assert.equal(dialog.isDirty(), false);
  } finally {
    calls.restore();
  }
});

test("delivery hint: internal executors get every active rule, ticks limit only cross-system transfer (en/ru)", () => {
  const en = projectInstructionsStrings("en");
  assert.equal(en.delivery, "Transfer to other systems");
  assert.match(en.deliveryHint, /Internal executors always receive every published active rule/);
  assert.match(en.deliveryHint, /none ticked — the rule is not transferred to any other system/);
  assert.doesNotMatch(en.deliveryHint, /main chat only/);
  assert.equal(en.fieldDelivery, "Transfer to other systems");
  const ru = projectInstructionsStrings("ru");
  assert.equal(ru.delivery, "Передача в другие системы");
  assert.match(ru.deliveryHint, /Внутренние исполнители всегда получают все опубликованные активные правила/);
  assert.match(ru.deliveryHint, /ничего не отмечено — правило не передаётся ни в одну другую систему/);
  assert.doesNotMatch(ru.deliveryHint, /только основной чат/);
  assert.equal(ru.fieldDelivery, "Передача в другие системы");
});

test("proposal diff shows a cross-system transfer change by system name", async () => {
  const state = baseState();
  state.systems = [{ key: "sys-main", name: "Main system" }];
  state.proposals = [{
    id: "prD", operation: "update", rule_id: "r1",
    before: { ...RULE_R1, delivery_systems: [] },
    after: { ...RULE_R1, delivery_systems: ["sys-main"] },
    reason: "needs the other system", author: "agent",
  }];
  const { dialog, calls } = await opened([state]);
  try {
    dialog.find("instructionRegistry__proposalsBtn").click();
    const text = dialog.find("instructionRegistry__proposalsList").textContent;
    assert.match(text, /Transfer to other systems/);
    assert.match(text, /Main system/);
  } finally {
    calls.restore();
  }
});

test("row switch toggles enabled via update_rule with only the enabled flag", async () => {
  const after = baseState();
  after.rules[1] = { ...after.rules[1], enabled: false };
  const { dialog, calls } = await opened([baseState(), after]);
  try {
    dialog.findAll("instructionRegistry__switch")[1].click();
    await tick();
    await tick();
    assert.deepEqual(posts(calls)[0].body, {
      base_revision: 3, action: "update_rule", rule_id: "r2", enabled: false,
    });
    assert.equal(dialog.findAll("instructionRegistry__switch")[1].getAttribute("aria-checked"), "false");
    // Кнопки создания снова доступны после завершения действия.
    assert.equal(dialog.find("instructionRegistry__addGroupBtn").disabled, false);
    assert.ok(dialog.findAll("instructionRegistry__addRuleBtn").every((el) => el.disabled === false));
  } finally {
    calls.restore();
  }
});

test("proposals screen compares only changed fields, point by point", async () => {
  const { dialog, calls } = await opened([baseState()]);
  try {
    dialog.find("instructionRegistry__proposalsBtn").click();
    assert.equal(screens(dialog)[0].hidden, true);
    assert.equal(screens(dialog)[2].hidden, false);
    assert.equal(dialog.find("instructionRegistry__proposalsHeading").textContent, "Proposals");
    const cards = dialog.findAll("instructionRegistry__card");
    assert.equal(cards.length, 2);
    // pr1: изменились заголовок, активность и раздел; текст тот же и не показан.
    assert.deepEqual(
      cards[0].findAll("instructionRegistry__diffLabel").map((n) => n.textContent),
      ["Title", "Enabled", "Group"],
    );
    assert.deepEqual(
      cards[0].findAll("instructionRegistry__pre").map((n) => n.textContent),
      ["Be terse", "Be terse and clear", "On", "Off", "General", "Code"],
    );
    assert.match(cards[0].textContent, /Missing clarity/);
    // Автор предложения — отдельной строкой и без сырого кода agent:name;
    // происхождение текущего правила показано отдельно от автора предложения.
    assert.equal(cards[0].findAll("instructionRegistry__proposalAuthor").length, 1);
    assert.equal(
      cards[0].find("instructionRegistry__proposalAuthor").textContent,
      "Proposal author: agent · codex",
    );
    assert.equal(
      cards[0].find("instructionRegistry__currentOrigin").textContent,
      "Current rule: from you",
    );
    assert.doesNotMatch(cards[0].textContent, /agent:codex/);
    assert.match(cards[0].textContent, /Update/);
    // pr2: создание с нуля — «до» пусто.
    assert.match(cards[1].findAll("instructionRegistry__pre")[0].textContent, /\(none\)/);
    assert.match(cards[1].textContent, /Create/);
    assert.equal(
      cards[1].find("instructionRegistry__proposalAuthor").textContent,
      "Proposal author: agent",
    );
    // Назад из предложений возвращается к списку.
    dialog.find("instructionRegistry__back").click();
    assert.equal(screens(dialog)[0].hidden, false);
    assert.equal(screens(dialog)[2].hidden, true);
  } finally {
    calls.restore();
  }
});

test("accept and reject post proposal_id and repaint the proposals screen", async () => {
  const afterAccept = baseState();
  afterAccept.proposals = [afterAccept.proposals[1]];
  const accepted = await opened([baseState(), afterAccept]);
  try {
    accepted.dialog.find("instructionRegistry__proposalsBtn").click();
    accepted.dialog.find("instructionRegistry__accept").click();
    await tick();
    await tick();
    assert.deepEqual(posts(accepted.calls)[0].body, {
      base_revision: 3, action: "accept", proposal_id: "pr1",
    });
    assert.match(accepted.dialog.find("instructionRegistry__status").textContent, /accepted/);
    assert.equal(screens(accepted.dialog)[2].hidden, false);
    assert.equal(accepted.dialog.findAll("instructionRegistry__card").length, 1);
  } finally {
    accepted.calls.restore();
  }
  const afterReject = baseState();
  afterReject.proposals = [afterReject.proposals[0]];
  const rejected = await opened([baseState(), afterReject]);
  try {
    rejected.dialog.find("instructionRegistry__proposalsBtn").click();
    rejected.dialog.findAll("instructionRegistry__reject")[1].click();
    await tick();
    await tick();
    assert.deepEqual(posts(rejected.calls)[0].body, {
      base_revision: 3, action: "reject", proposal_id: "pr2",
    });
    assert.match(rejected.dialog.find("instructionRegistry__status").textContent, /rejected/);
    assert.equal(rejected.dialog.findAll("instructionRegistry__card").length, 1);
  } finally {
    rejected.calls.restore();
  }
});

test("detail history is filtered to the rule; rollback asks first and posts history_id", async () => {
  const declined = await opened([baseState()], { confirmAction: () => false });
  try {
    declined.dialog.find("instructionRegistry__rowOpen").click();
    const restores = declined.dialog.findAll("instructionRegistry__restore");
    assert.equal(restores.length, 1); // только история r1, не r2
    restores[0].click();
    await tick();
    assert.deepEqual(posts(declined.calls), []);
    assert.match(declined.dialog.find("instructionRegistry__historyList").textContent, /Updated/);
    // Строка истории документа: действие, отдельный автор и превью версии.
    assert.equal(declined.dialog.find("instructionRegistry__historyWhat").textContent, "Updated");
    assert.equal(declined.dialog.find("instructionRegistry__historyAuthor").textContent, "by agent");
    assert.match(declined.dialog.find("instructionRegistry__historyPreview").textContent, /Be terse in answers/);
  } finally {
    declined.calls.restore();
  }
  const accepted = await opened([baseState(), baseState()]);
  try {
    accepted.dialog.find("instructionRegistry__rowOpen").click();
    accepted.dialog.find("instructionRegistry__restore").click();
    await tick();
    await tick();
    assert.deepEqual(posts(accepted.calls)[0].body, {
      base_revision: 3, action: "restore_rule", rule_id: "r1", history_id: "h1",
    });
    assert.match(accepted.dialog.find("instructionRegistry__status").textContent, /Rolled back/);
  } finally {
    accepted.calls.restore();
  }
});

test("409 on save keeps the draft; Reload then shows the server version", async () => {
  const fresh = baseState();
  fresh.revision = 4;
  fresh.rules[0] = { ...RULE_R1, content: "Server text." };
  const { dialog, calls } = await opened([
    baseState(),
    { __status: 409, __body: { detail: "revision changed" } },
    fresh,
  ]);
  try {
    dialog.find("instructionRegistry__rowOpen").click();
    typeInto(dialog.find("instructionRegistry__editor"), "My draft");
    dialog.find("instructionRegistry__save").click();
    await tick();
    await tick();
    const status = dialog.find("instructionRegistry__status");
    assert.equal(status.dataset.tone, "error");
    assert.match(status.textContent, /409/);
    assert.match(status.textContent, /drafts are kept/);
    assert.equal(dialog.find("instructionRegistry__editor").value, "My draft");
    assert.equal(dialog.isDirty(), true);
    dialog.find("instructionRegistry__reload").click();
    await tick();
    await tick();
    assert.equal(calls.filter((call) => call.method === "GET").length, 2);
    assert.equal(dialog.find("instructionRegistry__editor").value, "Server text.");
    assert.equal(dialog.isDirty(), false);
  } finally {
    calls.restore();
  }
});

test("cancel on detail goes back instead of closing; closing dirty needs confirmation", async () => {
  const declined = await opened([baseState()], { confirmAction: () => false });
  try {
    declined.dialog.find("instructionRegistry__rowOpen").click();
    typeInto(declined.dialog.find("instructionRegistry__editor"), "Unsaved edit");
    let prevented = false;
    declined.dialog.listeners.cancel[0]({ preventDefault: () => { prevented = true; } });
    assert.equal(prevented, true);
    assert.ok(declined.dialog.parentNode);
    // После Esc мы на списке, черновик сохранён.
    assert.equal(screens(declined.dialog)[0].hidden, false);
    assert.equal(declined.dialog.requestClose(), false);
    assert.ok(declined.dialog.parentNode);
  } finally {
    declined.calls.restore();
  }
  const allowed = await opened([baseState()]);
  try {
    allowed.dialog.find("instructionRegistry__rowOpen").click();
    typeInto(allowed.dialog.find("instructionRegistry__editor"), "Unsaved edit");
    allowed.dialog.find("instructionRegistry__back").click();
    assert.equal(allowed.dialog.requestClose(), true);
    assert.equal(allowed.dialog.parentNode, null);
  } finally {
    allowed.calls.restore();
  }
});

test("beforeunload guards a dirty draft only", async () => {
  const captured = [];
  const originalAdd = globalThis.addEventListener;
  globalThis.addEventListener = (typeName, fn) => captured.push({ typeName, fn });
  const { dialog, calls } = await opened([baseState()]);
  try {
    dialog.find("instructionRegistry__rowOpen").click();
    const guard = captured.find((entry) => entry.typeName === "beforeunload")?.fn;
    assert.equal(typeof guard, "function");
    let prevented = 0;
    const event = { preventDefault: () => { prevented += 1; }, returnValue: undefined };
    guard(event);
    assert.equal(prevented, 0);
    typeInto(dialog.find("instructionRegistry__editor"), "Unsaved edit");
    guard(event);
    assert.equal(prevented, 1);
    assert.equal(event.returnValue, "");
    dialog.find("instructionRegistry__revert").click();
    guard(event);
    assert.equal(prevented, 1);
    assert.equal(dialog.find("instructionRegistry__editor").value, "Be terse in answers.");
  } finally {
    globalThis.addEventListener = originalAdd;
    calls.restore();
  }
});

test("archived registry shows a badge and disables editing controls", async () => {
  const state = baseState();
  state.archived = true;
  const { dialog, calls } = await opened([state]);
  try {
    assert.equal(dialog.find("instructionRegistry__badge").hidden, false);
    assert.equal(dialog.find("instructionRegistry__addGroupBtn").disabled, true);
    assert.ok(dialog.findAll("instructionRegistry__addRuleBtn").every((el) => el.disabled === true));
    assert.ok(dialog.findAll("instructionRegistry__switch").every((el) => el.disabled === true));
    dialog.find("instructionRegistry__rowOpen").click();
    assert.equal(dialog.find("instructionRegistry__title").disabled, true);
    assert.equal(dialog.find("instructionRegistry__editor").disabled, true);
    assert.equal(dialog.find("instructionRegistry__sectionSelect").disabled, true);
    assert.equal(dialog.find("instructionRegistry__save").disabled, true);
  } finally {
    calls.restore();
  }
});

test("a failed load is a visible error and editing stays unavailable", async () => {
  const { dialog, calls } = await opened([{ __status: 500, __body: { detail: "boom" } }]);
  try {
    const status = dialog.find("instructionRegistry__status");
    assert.equal(status.dataset.tone, "error");
    assert.match(status.textContent, /boom/);
    assert.equal(dialog.find("instructionRegistry__addGroupBtn").disabled, true);
    assert.ok(dialog.findAll("instructionRegistry__addRuleBtn").every((el) => el.disabled === true));
  } finally {
    calls.restore();
  }
});

test("russian locale paints heading, sections and proposals in russian", async () => {
  assert.equal(pickInstructionsLocale("ru"), "ru");
  assert.equal(projectInstructionsStrings("ru").heading, "Инструкции");
  const { dialog, calls } = await opened([baseState()], { locale: "ru" });
  try {
    assert.equal(dialog.find("instructionRegistry__heading").textContent, "Инструкции");
    const toggles = dialog.findAll("instructionRegistry__sectionToggle").map((n) => n.textContent);
    assert.match(toggles[0], /Общие/);
    assert.equal(dialog.find("instructionRegistry__count").textContent, "2");
    assert.match(dialog.find("instructionRegistry__proposalsBtn").textContent, /Предложения/);
    assert.match(dialog.find("instructionRegistry__addGroupBtn").textContent, /Группа/);
    assert.deepEqual(
      dialog.findAll("instructionRegistry__origin").map((n) => n.textContent),
      ["От вас", "От агента · codex", "От вас"],
    );
    assert.match(dialog.find("instructionRegistry__search").getAttribute("placeholder"), /Поиск/);
    assert.match(dialog.find("instructionRegistry__status").textContent, /загружены/);
    // Детали по-русски: пояснение происхождения без «последний редактор».
    dialog.find("instructionRegistry__rowOpen").click();
    assert.match(dialog.find("instructionRegistry__provenance").textContent, /не кто менял его последним/);
    assert.equal(dialog.find("instructionRegistry__sectionSelect").childNodes[0].textContent, "Общие");
  } finally {
    calls.restore();
  }
});

test("a rule text over the server limit is an explicit error, not a request", async () => {
  const { dialog, calls } = await opened([baseState()]);
  try {
    assert.equal(MAX_RULE_CHARS, 4000);
    dialog.find("instructionRegistry__rowOpen").click();
    typeInto(dialog.find("instructionRegistry__editor"), "x".repeat(MAX_RULE_CHARS + 1));
    dialog.find("instructionRegistry__save").click();
    await tick();
    assert.deepEqual(posts(calls), []);
    const status = dialog.find("instructionRegistry__status");
    assert.equal(status.dataset.tone, "error");
    assert.match(status.textContent, /4000/);
    assert.equal(dialog.isDirty(), true);
  } finally {
    calls.restore();
  }
});

test("empty registry: '+ Group' stays visible and its inline input creates the first group", async () => {
  const empty = { revision: 1, archived: false, sections: [], rules: [], proposals: [], history: [] };
  const after = { ...empty, revision: 2, sections: [{ id: "s5", title: "Docs" }] };
  const { dialog, calls } = await opened([empty, after]);
  try {
    assert.equal(rows(dialog).length, 0);
    const addGroup = dialog.find("instructionRegistry__addGroupBtn");
    assert.ok(addGroup);
    assert.equal(addGroup.hidden, false);
    dialog.find("instructionRegistry__addGroupBtn").click();
    assert.equal(dialog.find("instructionRegistry__groupForm").hidden, false);
    typeInto(dialog.find("instructionRegistry__newSectionTitle"), "Docs");
    pressEnter(dialog.find("instructionRegistry__newSectionTitle"));
    await tick();
    await tick();
    assert.deepEqual(posts(calls)[0].body, { base_revision: 1, action: "create_section", title: "Docs" });
    // Группа открыта, фокус — на inline-вводе правила в ней.
    assert.equal(dialog.find("instructionRegistry__addInput").dataset.focusKey, "add:s5");
    assert.equal(document.activeElement?.dataset?.focusKey, "add:s5");
    assert.equal(dialog.findAll("instructionRegistry__addRuleBtn").length, 2);
  } finally {
    calls.restore();
  }
});

test("Escape closes the inline add form and returns focus to the group's '+'", async () => {
  const { dialog, calls } = await opened([baseState()]);
  try {
    const input = openAddFor(dialog, 1);
    assert.ok(input);
    pressEscape(input);
    assert.equal(dialog.findAll("instructionRegistry__addInput").length, 0);
    assert.equal(document.activeElement?.dataset?.focusKey, "add-open:s1");
    assert.deepEqual(posts(calls), []);
  } finally {
    calls.restore();
  }
});

test("origin labels never invent: opaque agent ids and unknown origins stay out of the UI", async () => {
  const state = baseState();
  state.rules = [
    {
      id: "ra", section_id: null, title: "Agent rule", content: "Opaque creator.",
      enabled: true, origin: "agent", created_by: "agent:31c104fa8d8a41569017f082935d1ac1",
    },
    {
      id: "ru", section_id: null, title: "Mystery rule", content: "No origin field.",
      enabled: true,
    },
  ];
  state.proposals = [];
  const { dialog, calls } = await opened([state]);
  try {
    assert.deepEqual(
      dialog.findAll("instructionRegistry__origin").map((n) => n.textContent),
      ["From an agent"],
    );
    assert.doesNotMatch(dialog.textContent, /31c104fa/);
    // Деталь агентского правила: имя-код не показан, происхождение пояснено честно.
    dialog.findAll("instructionRegistry__rowOpen")[0].click();
    const agentProvenance = dialog.find("instructionRegistry__provenance").textContent;
    assert.match(agentProvenance, /^From an agent\. This shows where/);
    assert.doesNotMatch(agentProvenance, /31c104fa/);
    dialog.find("instructionRegistry__back").click();
    // Неизвестное происхождение: ни подписи в списке, ни выдуманного пояснения.
    dialog.findAll("instructionRegistry__rowOpen")[1].click();
    assert.match(
      dialog.find("instructionRegistry__provenance").textContent,
      /not specified; it does not say who edited it last/,
    );
  } finally {
    calls.restore();
  }
});

test("proposal author with an opaque id is shown generically, never as a technical code", async () => {
  const state = baseState();
  state.proposals[0] = { ...state.proposals[0], author: "agent:31c104fa8d8a41569017f082935d1ac1" };
  const { dialog, calls } = await opened([state]);
  try {
    dialog.find("instructionRegistry__proposalsBtn").click();
    const card = dialog.findAll("instructionRegistry__card")[0];
    assert.equal(
      card.find("instructionRegistry__proposalAuthor").textContent,
      "Proposal author: agent",
    );
    assert.doesNotMatch(card.textContent, /31c104fa/);
  } finally {
    calls.restore();
  }
});

test("wiring: menu opens the workspace; full-screen adaptive CSS; registry URL in api", () => {
  const sidebar = readFileSync(new URL("../../apps/web_chat/js/ui/sidebar.js", import.meta.url), "utf8");
  assert.match(sidebar, /openProjectInstructionsDialog/);
  assert.match(sidebar, /Project instructions/);
  const apiJs = readFileSync(new URL("../../apps/web_chat/js/net/api.js", import.meta.url), "utf8");
  assert.match(apiJs, /instruction-registry/);
  assert.match(apiJs, /instructionRegistry/);
  assert.doesNotMatch(apiJs, /\/instructions`/);
  // Стили — штатный styles/projects.css: диалог на весь экран, адаптив на 640px.
  const css = readFileSync(new URL("../../apps/web_chat/styles/projects.css", import.meta.url), "utf8");
  assert.match(css, /\.instructionRegistry \{[^}]*100dvh/s);
  assert.match(css, /instructionRegistry__compare/);
  assert.match(css, /instructionRegistry__row \{/);
  assert.match(css, /max-width: 640px/);
  assert.doesNotMatch(css, /projectInstructions__/);
  // Одна ось документа и компактный switch прототипа (30×17).
  assert.match(css, /\.instructionRegistry__content \{[^}]*min\(940px/s);
  assert.match(css, /\.instructionRegistry__switch \{[^}]*width: 30px[^}]*height: 17px/s);
  assert.match(css, /\.instructionRegistry__title \{[^}]*field-sizing: content/s);
  assert.doesNotMatch(css, /instructionRegistry__rowPreview/);
  assert.match(css, /instructionRegistry__provenance/);
  assert.match(css, /instructionRegistry__sectionSelect/);
  // На мобильной ширине прячутся подпись происхождения и превью истории,
  // но кнопка «+ Группа» и поиск в тулбаре остаются видимыми.
  const mobile = css.slice(css.indexOf("@media (max-width: 640px)"));
  assert.match(mobile, /instructionRegistry__origin/);
  assert.doesNotMatch(mobile, /addGroupBtn/);
  assert.doesNotMatch(mobile, /display: none[^}]*addGroupBtn/s);
  const js = readFileSync(new URL("../../apps/web_chat/js/ui/project-instructions.js", import.meta.url), "utf8");
  assert.doesNotMatch(js, /instructionRegistry__rowPreview/);
  assert.match(js, /created_by/);
  const index = readFileSync(new URL("../../apps/web_chat/index.html", import.meta.url), "utf8");
  assert.match(index, /styles\/projects\.css/);
  assert.doesNotMatch(index, /instructionRegistry/);
});
