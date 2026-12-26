/**
 * Панель инструкций проекта (web_chat/js/ui/project-instructions.js).
 *
 * Что здесь проверяется: контракт GET/POST /api/projects/{id}/instructions
 * (save/accept/reject/restore), пара «до/после» у предложений, явный 409
 * без потери черновика, предел 4000 символов, защита черновика при
 * закрытии и русская локаль.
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
  MAX_INSTRUCTIONS_CHARS,
} = await import("../../web_chat/js/ui/project-instructions.js");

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

const baseState = () => ({
  revision: 3,
  user_text: "Be terse.",
  agent_text: "Agent rule A.",
  proposals: [
    { id: "pr1", content: "Be terse. Answer fully.", reason: "Missing detail", author: "agent", base_revision: 3 },
  ],
  history: [
    { revision: 3, user_text: "Be terse.", agent_text: "Agent rule A.", author: "user" },
    { revision: 2, user_text: "Old text.", agent_text: "Old agent.", author: "agent" },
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

const editors = (dialog) => dialog.findAll("projectInstructions__editor");
const type = (dialog, text) => {
  const area = editors(dialog)[0];
  area.value = text;
  for (const fn of area.listeners.input ?? []) fn({ target: area });
};

test("loads user and agent texts, proposals before/after and history", async () => {
  const { dialog, calls } = await opened([baseState()]);
  try {
    assert.equal(calls[0].url, "/api/projects/p1/instructions");
    assert.equal(calls[0].method, "GET");
    const [mine, agent] = editors(dialog);
    assert.equal(mine.value, "Be terse.");
    assert.equal(agent.value, "Agent rule A.");
    assert.match(dialog.find("projectInstructions__revision").textContent, /Revision 3/);
    // Агентский блок — только чтение.
    assert.equal(agent.getAttribute("readonly"), "");
    // Предложение меняет агентский блок: до — действующий agent_text,
    // после — предлагаемое содержимое. Текст пользователя тут ни при чём.
    const card = dialog.find("projectInstructions__card");
    const pres = card.findAll("projectInstructions__pre").map((node) => node.textContent);
    assert.deepEqual(pres, ["Agent rule A.", "Be terse. Answer fully."]);
    assert.match(dialog.find("projectInstructions__cardMeta").textContent, /agent/);
    assert.match(dialog.textContent, /Missing detail/);
    assert.match(dialog.textContent, /Before/);
    assert.match(dialog.textContent, /After/);
    // История: текущая ревизия помечена, восстанавливать её нельзя.
    assert.match(dialog.textContent, /Revision 2/);
    assert.ok(dialog.find("projectInstructions__badge"));
    const restores = dialog.findAll("projectInstructions__restore");
    assert.equal(restores.length, 2);
    assert.equal(restores[1].disabled, false);
    // Сохранять нечего — черновика нет.
    assert.equal(dialog.find("projectInstructions__save").disabled, true);
    assert.deepEqual(posts(calls), []);
  } finally {
    calls.restore();
  }
});

test("save posts base_revision, action and the edited user_text only", async () => {
  const after = { ...baseState(), revision: 4, user_text: "Be terse. Be kind." };
  const { dialog, calls } = await opened([baseState(), after]);
  try {
    type(dialog, "Be terse. Be kind.");
    assert.equal(dialog.find("projectInstructions__save").disabled, false);
    assert.equal(dialog.find("projectInstructions__dirty").hidden, false);
    dialog.find("projectInstructions__save").click();
    await tick();
    await tick();
    assert.deepEqual(posts(calls)[0].body, {
      base_revision: 3,
      action: "save",
      user_text: "Be terse. Be kind.",
    });
    assert.equal(posts(calls)[0].url, "/api/projects/p1/instructions");
    assert.match(dialog.find("projectInstructions__status").textContent, /saved/);
    assert.equal(dialog.isDirty(), false);
    assert.match(dialog.find("projectInstructions__revision").textContent, /Revision 4/);
  } finally {
    calls.restore();
  }
});

test("a block longer than 4000 characters is an explicit error, not a request", async () => {
  const { dialog, calls } = await opened([baseState()]);
  try {
    assert.equal(MAX_INSTRUCTIONS_CHARS, 4000);
    type(dialog, "x".repeat(4001));
    assert.equal(dialog.find("projectInstructions__save").disabled, true);
    assert.equal(dialog.find("projectInstructions__counter").classList.contains("is-over"), true);
    // Даже прямой клик (fake DOM не смотрит на disabled) не уходит на сервер.
    dialog.find("projectInstructions__save").click();
    await tick();
    assert.deepEqual(posts(calls), []);
    const status = dialog.find("projectInstructions__status");
    assert.equal(status.dataset.tone, "error");
    assert.match(status.textContent, /4000/);
  } finally {
    calls.restore();
  }
});

test("accepting a proposal posts only its id and the base revision", async () => {
  // Accept заменяет агентский блок; текст пользователя не меняется.
  const after = { ...baseState(), revision: 4, agent_text: "Be terse. Answer fully.", proposals: [] };
  const { dialog, calls } = await opened([baseState(), after]);
  try {
    dialog.find("projectInstructions__accept").click();
    await tick();
    await tick();
    assert.deepEqual(posts(calls)[0].body, { base_revision: 3, action: "accept", proposal_id: "pr1" });
    assert.match(dialog.find("projectInstructions__status").textContent, /accepted/);
    assert.match(dialog.textContent, /No proposals/);
    assert.equal(editors(dialog)[0].value, "Be terse.");
    assert.equal(editors(dialog)[1].value, "Be terse. Answer fully.");
  } finally {
    calls.restore();
  }
});

test("rejecting a proposal posts action reject and repaint keeps texts", async () => {
  const after = { ...baseState(), proposals: [] };
  const { dialog, calls } = await opened([baseState(), after]);
  try {
    dialog.find("projectInstructions__reject").click();
    await tick();
    await tick();
    assert.deepEqual(posts(calls)[0].body, { base_revision: 3, action: "reject", proposal_id: "pr1" });
    assert.match(dialog.find("projectInstructions__status").textContent, /rejected/);
    assert.equal(editors(dialog)[0].value, "Be terse.");
  } finally {
    calls.restore();
  }
});

test("restore asks first: declined confirm sends nothing, accepted posts target_revision", async () => {
  const declined = await opened([baseState()], { confirmAction: () => false });
  try {
    declined.dialog.findAll("projectInstructions__restore")[1].click();
    await tick();
    assert.deepEqual(posts(declined.calls), []);
  } finally {
    declined.calls.restore();
  }
  const after = { ...baseState(), revision: 4, user_text: "Old text." };
  const accepted = await opened([baseState(), after]);
  try {
    accepted.dialog.findAll("projectInstructions__restore")[1].click();
    await tick();
    await tick();
    assert.deepEqual(posts(accepted.calls)[0].body, {
      base_revision: 3,
      action: "restore",
      target_revision: 2,
    });
    assert.match(accepted.dialog.find("projectInstructions__status").textContent, /restored/);
  } finally {
    accepted.calls.restore();
  }
});

test("a dirty draft blocks accept and can be reverted instead", async () => {
  const { dialog, calls } = await opened([baseState()]);
  try {
    type(dialog, "Unsaved edit");
    dialog.find("projectInstructions__accept").click();
    await tick();
    assert.deepEqual(posts(calls), []);
    const status = dialog.find("projectInstructions__status");
    assert.equal(status.dataset.tone, "error");
    assert.match(status.textContent, /unsaved/);
    assert.equal(editors(dialog)[0].value, "Unsaved edit");
    dialog.find("projectInstructions__revert").click();
    assert.equal(editors(dialog)[0].value, "Be terse.");
    assert.equal(dialog.isDirty(), false);
    assert.equal(dialog.find("projectInstructions__dirty").hidden, true);
  } finally {
    calls.restore();
  }
});

test("409 keeps the draft and says so; Reload then shows the server version", async () => {
  const fresh = { ...baseState(), revision: 4, user_text: "Server text." };
  const { dialog, calls } = await opened([
    baseState(),
    { __status: 409, __body: { detail: "revision changed" } },
    fresh,
  ]);
  try {
    type(dialog, "My draft");
    dialog.find("projectInstructions__save").click();
    await tick();
    await tick();
    const status = dialog.find("projectInstructions__status");
    assert.equal(status.dataset.tone, "error");
    assert.match(status.textContent, /409/);
    assert.match(status.textContent, /draft is kept/);
    assert.equal(editors(dialog)[0].value, "My draft");
    assert.equal(dialog.isDirty(), true);

    dialog.find("projectInstructions__reload").click();
    await tick();
    await tick();
    assert.equal(calls.filter((call) => call.method === "GET").length, 2);
    assert.equal(editors(dialog)[0].value, "Server text.");
    assert.equal(dialog.isDirty(), false);
  } finally {
    calls.restore();
  }
});

test("closing with a dirty draft needs confirmation; Escape is cancelled when declined", async () => {
  const { dialog, calls } = await opened([baseState()], { confirmAction: () => false });
  try {
    type(dialog, "Unsaved edit");
    assert.equal(dialog.requestClose(), false);
    assert.ok(dialog.parentNode);
    let prevented = false;
    dialog.listeners.cancel[0]({ preventDefault: () => { prevented = true; } });
    assert.equal(prevented, true);
    assert.ok(dialog.parentNode);
  } finally {
    calls.restore();
  }
  const allowed = await opened([baseState()]);
  try {
    type(allowed.dialog, "Unsaved edit");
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
    const guard = captured.find((entry) => entry.typeName === "beforeunload")?.fn;
    assert.equal(typeof guard, "function");
    let prevented = 0;
    const event = { preventDefault: () => { prevented += 1; }, returnValue: undefined };
    guard(event);
    assert.equal(prevented, 0);
    type(dialog, "Unsaved edit");
    guard(event);
    assert.equal(prevented, 1);
    assert.equal(event.returnValue, "");
  } finally {
    globalThis.addEventListener = originalAdd;
    calls.restore();
  }
});

test("a failed load is a visible error and saving stays unavailable", async () => {
  const { dialog, calls } = await opened([{ __status: 500, __body: { detail: "boom" } }]);
  try {
    const status = dialog.find("projectInstructions__status");
    assert.equal(status.dataset.tone, "error");
    assert.match(status.textContent, /boom/);
    assert.equal(dialog.find("projectInstructions__save").disabled, true);
  } finally {
    calls.restore();
  }
});

test("russian locale paints headings and buttons in russian", async () => {
  assert.equal(pickInstructionsLocale("ru"), "ru");
  assert.equal(projectInstructionsStrings("ru").heading, "Инструкции проекта");
  const { dialog, calls } = await opened([baseState()], { locale: "ru" });
  try {
    assert.equal(dialog.find("projectInstructions__heading").textContent, "Инструкции проекта");
    assert.equal(dialog.find("projectInstructions__save").textContent, "Сохранить");
    assert.equal(dialog.find("projectInstructions__accept").textContent, "Принять");
    assert.match(dialog.find("projectInstructions__status").textContent, /загружены/);
    assert.match(dialog.textContent, /Действующие агентские/);
  } finally {
    calls.restore();
  }
});

test("wiring: the project menu opens the panel and styles carry adaptive CSS", () => {
  const sidebar = readFileSync(new URL("../../web_chat/js/ui/sidebar.js", import.meta.url), "utf8");
  assert.match(sidebar, /openProjectInstructionsDialog/);
  assert.match(sidebar, /Project instructions/);
  // Стили панели — штатный styles/projects.css, который index.html уже подключает.
  const css = readFileSync(new URL("../../web_chat/styles/projects.css", import.meta.url), "utf8");
  assert.match(css, /projectInstructions__compare/);
  assert.match(css, /max-width: 640px/);
  const index = readFileSync(new URL("../../web_chat/index.html", import.meta.url), "utf8");
  assert.match(index, /styles\/projects\.css/);
  assert.doesNotMatch(index, /projectInstructions/);
});
