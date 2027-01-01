import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import test from "node:test";
import { installFakeDom } from "./fake_dom.mjs";

installFakeDom();
const dom = { document: globalThis.document };

const { createModelMenu } = await import("../apps/web_chat/js/ui/model-menu.js");
const {
  normalizePreferences,
  entryFor,
  orchestrateEntry,
  withTarget,
  withOrchestrate,
  normalizeToolSettings,
  withToolSetting,
  toolsForAgent,
  toolSettingValues,
  scopeFor,
  effortsFor,
  sanitizeEntry,
  actualModel,
  finalModelText,
} = await import("../apps/web_chat/js/ui/model-choice.js");
const { createMessage } = await import("../apps/web_chat/js/ui/message.js");
const { createStore } = await import("../apps/web_chat/js/lib/store.js");

const SYSTEMS = [
  {
    key: "base",
    name: "Base",
    default_agent: "coder",
    agents: [
      { key: "coder", name: "Coder" },
      { key: "reviewer", name: "Reviewer" },
    ],
  },
  { key: "other", name: "Other", default_agent: "x", agents: [{ key: "x", name: "X" }] },
];
const CATALOGS = {
  coder: {
    "m-fast": { name: "Fast", provider: "p1" },
    "m-deep": { name: "Deep", provider: "p2" },
  },
  reviewer: {
    "m-reviewer": { name: "ReviewerModel", provider: "p1" },
    "m-shared": { name: "Shared", provider: "p2" },
  },
};
const CHAINS = { coder: ["m-fast", "m-deep"], reviewer: ["m-reviewer", "m-shared"] };
const EFFORTS = {
  coder: { "m-fast": ["low", "high"], "m-deep": ["medium"] },
  reviewer: { "m-reviewer": ["low"], "m-shared": [] },
};
// Собственные модели инструмента исполнителей: не пересекаются с цепочками агентов.
const SUB_MODELS = {
  "sub-first": { name: "SubFirst", provider: "p9" },
  "sub-deep": { name: "SubDeep", provider: "p9" },
};
const SUB_EFFORTS = { "sub-first": ["low", "high"], "sub-deep": ["medium"] };

const clone = (value) => JSON.parse(JSON.stringify(value));

/**
 * Фейковый сервер по фактическому контракту model-preferences:
 * GET (system_key, agent_key) → preferences+tool_settings+revision+catalog
 * цепочки агента+capabilities всех агентов системы; PUT с CAS-revision,
 * tool_settings прислан — полная замена generic-карты, запись легаси-
 * инструмента в ней побеждает orchestrate той же системы.
 */
function fakeApi({ initial = {}, onSave = null, tiers = null, tierScope = false, chain = null, exactCatalog = null } = {}) {
  const calls = { gets: [], saves: [], events: [] };
  let revisionNo = 1;
  let revision = "rev-1";
  let targets = clone(initial.targets ?? { other: { x: { mode: "manual", model_key: "m-other", effort: "low" } } });
  let orchSystems = clone(initial.orchestrateSystems ?? {});
  let generic = clone(initial.generic ?? {});
  const holds = new Map();

  const derivedToolSettings = () => {
    const derived = clone(generic);
    for (const [systemKey, entry] of Object.entries(orchSystems)) {
      if (entry?.mode === "manual" && entry.model_key) {
        const existingTiers = derived[systemKey]?.orchestrate?.tiers;
        (derived[systemKey] ??= {}).orchestrate = {
          ...(existingTiers ? { tiers: clone(existingTiers) } : {}),
          model_key: entry.model_key,
          ...(entry.effort ? { effort: entry.effort } : {}),
        };
      }
    }
    return derived;
  };

  const capabilities = (systemKey) => {
    if (systemKey !== "base") return { system_key: systemKey, agents: { x: { tools: [] } } };
    const orch = orchSystems.base;
    const orchManual = orch?.mode === "manual" && orch.model_key ? orch : null;
    const planner = generic.base?.planner ?? {};
    const chosenSub = orchManual?.model_key && SUB_MODELS[orchManual.model_key] ? orchManual.model_key : "sub-first";
    return {
      system_key: "base",
      agents: {
        coder: {
          tools: [
            {
              tool_key: "orchestrate",
              label: "Dynamic subagents",
              settings: [
                {
                  name: "model_key",
                  kind: "model",
                  ...(tierScope ? { scope: "tier" } : {}),
                  label: "Model",
                  options: Object.entries(SUB_MODELS).map(([value, m]) => ({ value, label: m.name })),
                  value: orchManual?.model_key ?? null,
                },
                {
                  name: "effort",
                  kind: "effort",
                  ...(tierScope ? { scope: "tier" } : {}),
                  label: "Reasoning",
                  options: (SUB_EFFORTS[chosenSub] ?? []).map((value) => ({ value, label: value })),
                  value: orchManual?.effort ?? null,
                },
              ],
              values: orchManual
                ? { model_key: orchManual.model_key, ...(orchManual.effort ? { effort: orchManual.effort } : {}) }
                : {},
              model_chain: ["sub-first", "sub-deep"],
              ...(tiers ? { tiers: clone(tiers), chain: clone(chain ?? ["sub-first", "sub-deep"]) } : {}),
            },
            {
              tool_key: "planner",
              label: "Planner",
              settings: [
                {
                  name: "mode",
                  kind: "enum",
                  label: "Mode",
                  options: [
                    { value: "fast", label: "Fast" },
                    { value: "careful", label: "Careful" },
                  ],
                  value: planner.mode ?? "fast",
                },
                { name: "deep", kind: "bool", label: "Deep", value: planner.deep ?? true },
                { name: "level", kind: "int", label: "Level", minimum: 1, maximum: 5, value: planner.level ?? 2 },
                { name: "note", kind: "string", label: "Note", value: planner.note ?? null },
              ],
              values: {
                mode: planner.mode ?? "fast",
                deep: planner.deep ?? true,
                level: planner.level ?? 2,
                ...(planner.note ? { note: planner.note } : {}),
              },
            },
          ],
        },
        reviewer: { tools: [] },
      },
    };
  };

  const payload = (id, systemKey, agentKey) => {
    const scope = systemKey ?? "base";
    const catalog = agentKey ? (CATALOGS[agentKey] ?? {}) : { ...CATALOGS.coder, ...CATALOGS.reviewer };
    return {
      context_id: id,
      preferences: {
        targets: clone(targets),
        orchestrate: {
          systems: clone(orchSystems),
          fallback: { mode: "auto", model_key: null, effort: null },
        },
        tool_settings: derivedToolSettings(),
      },
      tool_settings: derivedToolSettings(),
      revision,
      catalog: clone(catalog),
      // exact_catalog появляется только когда задан: без него фейк — старый API.
      ...(exactCatalog ? { exact_catalog: clone(exactCatalog) } : {}),
      chain: agentKey ? [...(CHAINS[agentKey] ?? [])] : Object.keys(catalog),
      model_efforts: clone(EFFORTS[agentKey] ?? {}),
      orchestrate_chain: agentKey ? [] : Object.keys(catalog),
      capabilities: capabilities(scope),
    };
  };

  return {
    calls,
    hold(agentKey) {
      let release;
      holds.set(agentKey, new Promise((resolve) => (release = resolve)));
      return () => release();
    },
    external({ targets: nextTargets, orchestrateSystems: nextOrch, generic: nextGeneric } = {}) {
      if (nextTargets) targets = clone(nextTargets);
      if (nextOrch) orchSystems = clone(nextOrch);
      if (nextGeneric) generic = clone(nextGeneric);
      revision = `rev-${++revisionNo}`;
    },
    async modelPreferences(id, systemKey, agentKey) {
      calls.gets.push([id, systemKey, agentKey]);
      calls.events.push(["get", agentKey ?? null]);
      const held = holds.get(agentKey);
      if (held) {
        holds.delete(agentKey);
        await held;
      }
      return payload(id, systemKey, agentKey);
    },
    async saveModelPreferences(id, body, scope) {
      calls.saves.push([id, clone(body), scope]);
      calls.events.push(["save", scope?.agentKey ?? null]);
      if (onSave) return onSave(body, scope);
      if (body.revision !== revision) {
        const error = new Error("revision changed");
        error.status = 409;
        throw error;
      }
      targets = clone(body.targets ?? {});
      const systems = clone(body.orchestrate?.systems ?? {});
      if (body.tool_settings) {
        const nextGeneric = clone(body.tool_settings);
        for (const [systemKey, tools] of Object.entries(nextGeneric)) {
          if (tools && "orchestrate" in tools) {
            const legacy = tools.orchestrate;
            const legacyTiers = legacy?.tiers && typeof legacy.tiers === "object" ? clone(legacy.tiers) : null;
            delete tools.orchestrate;
            if (legacy?.model_key) {
              systems[systemKey] = { mode: "manual", model_key: legacy.model_key, effort: legacy.effort ?? null };
            } else {
              delete systems[systemKey];
            }
            if (legacyTiers) {
              tools.orchestrate = {
                ...(legacy?.model_key ? { model_key: legacy.model_key } : {}),
                ...(legacy?.effort ? { effort: legacy.effort } : {}),
                tiers: legacyTiers,
              };
            }
          }
        }
        generic = nextGeneric;
      }
      orchSystems = systems;
      revision = `rev-${++revisionNo}`;
      return payload(id, scope?.systemKey, scope?.agentKey);
    },
  };
}

const tick = async (rounds = 14) => {
  for (let i = 0; i < rounds; i += 1) await new Promise((resolve) => setTimeout(resolve, 0));
};

function setupMenu(api, { chainEdits = null } = {}) {
  const { document } = dom;
  document.body.replaceChildren();
  const edits = chainEdits ?? [];
  document.addEventListener = (type, listener) => {
    (document._listeners ??= {})[type] ??= [];
    document._listeners[type].push(listener);
  };

  const button = document.createElement("button");
  button.setAttribute("aria-haspopup", "dialog");
  button.setAttribute("aria-controls", "model-menu");
  const currentNode = document.createElement("span");
  button.append(currentNode);
  const container = document.createElement("div");
  container.hidden = true;
  document.body.append(button, container);
  const store = createStore({
    contextId: "c1",
    systemKey: "base",
    agentKey: "coder",
    defaultSystem: null,
    systems: SYSTEMS,
  });
  let openCount = 0;
  const menu = createModelMenu({
    button,
    currentNode,
    container,
    store,
    api,
    debounceMs: 0,
    onEditChain: (target) => edits.push(target),
    onOpen: () => {
      openCount += 1;
    },
  });
  const control = (name) =>
    container.querySelectorAll(".modelMenu__control").find((node) => node.dataset.control === name);
  const radio = (name, value) =>
    container
      .querySelectorAll(".modelMenu__control")
      .find((node) => node.dataset.control === name && node.getAttribute("value") === value);
  const fire = (el, type) => {
    const listener = el.listeners[type][0];
    assert.ok(listener, `есть слушатель ${type}`);
    listener({ currentTarget: el, target: el, preventDefault() {}, stopPropagation() {} });
  };
  const fireKey = (el, key) => {
    const event = {
      key,
      currentTarget: el,
      target: el,
      defaultPrevented: false,
      stopped: false,
      preventDefault() {
        this.defaultPrevented = true;
      },
      stopPropagation() {
        this.stopped = true;
      },
    };
    const listener = el.listeners.keydown?.[0];
    assert.ok(listener, `есть слушатель keydown у ${el.dataset?.control ?? el.tagName}`);
    listener(event);
    return event;
  };
  const chooseRadio = (name, value) => {
    const el = radio(name, value);
    assert.ok(el, `радио ${name}=${value}`);
    el.checked = true;
    el.value = value;
    fire(el, "change");
  };
  // Dropdown-триггер: настоящая кнопка с listbox, а не select.
  const isDropdown = (el) => el?.tagName === "BUTTON" && el.getAttribute("aria-haspopup") === "listbox";
  const listboxFor = (name) =>
    dom.document.body.querySelectorAll(".modelMenu__listbox").find((node) => node.dataset.dropdownFor === name);
  const dropdownOptionNodes = (name) => {
    const listbox = listboxFor(name);
    assert.ok(listbox, `listbox ${name} открыт и в body`);
    return listbox.findAll("modelMenu__option");
  };
  const openDropdown = (name) => {
    const el = control(name);
    assert.ok(el, `контрол ${name}`);
    // Тест гонки смены агента шлёт выбор по disabled-контроле, как прежний
    // helper с прямым change у select; в продукте disabled остаётся.
    if (el.disabled || el.getAttribute?.("disabled") != null) {
      el.disabled = false;
      delete el.attributes.disabled;
    }
    if (el.getAttribute("aria-expanded") !== "true") el.click();
    assert.ok(listboxFor(name), `listbox ${name} открылся`);
  };
  const closeDropdown = (name) => {
    const el = control(name);
    if (el?.getAttribute("aria-expanded") === "true") el.click();
  };
  const choose = (name, value) => {
    const el = control(name);
    assert.ok(el, `контрол ${name}`);
    if (!isDropdown(el)) {
      el.value = value;
      fire(el, "change");
      return;
    }
    openDropdown(name);
    const option = dropdownOptionNodes(name).find((node) => String(node.dataset.value) === String(value));
    assert.ok(option, `пункт ${name}=${value}`);
    option.click();
  };
  const optionValues = (name) => {
    const el = control(name);
    assert.ok(el, `контрол ${name}`);
    if (!isDropdown(el)) return [...el.childNodes].map((node) => node.getAttribute("value"));
    const wasOpen = el.getAttribute("aria-expanded") === "true";
    if (!wasOpen) openDropdown(name);
    const values = dropdownOptionNodes(name).map((node) => node.dataset.value);
    if (!wasOpen) closeDropdown(name);
    return values;
  };
  const controlValue = (name) => {
    const el = control(name);
    if (!el) return undefined;
    return el.dataset.value ?? el.getAttribute("value") ?? el.value ?? "";
  };
  const fireDocument = (type, event) => {
    const listeners = dom.document._listeners?.[type] ?? [];
    const listener = listeners.at(-1);
    assert.ok(listener, `document-слушатель ${type}`);
    listener(event);
  };
  return {
    menu,
    button,
    container,
    currentNode,
    store,
    control,
    radio,
    fire,
    fireKey,
    fireDocument,
    chooseRadio,
    choose,
    optionValues,
    controlValue,
    isDropdown,
    listboxFor,
    dropdownOptionNodes,
    openDropdown,
    closeDropdown,
    chainEdits: edits,
    get openCount() {
      return openCount;
    },
  };
}

async function openMenu(ui) {
  await tick();
  ui.button.click();
  await tick();
  assert.equal(ui.container.hidden, false);
}

// === чистые помощники выбора модели (без DOM) ===

test("карта: запись одной пары не трогает другие пары и orchestrate", () => {
  const prefs = normalizePreferences({
    targets: {
      base: { coder: { mode: "manual", model_key: "m-fast", effort: "high" } },
      other: { x: { mode: "manual", model_key: "m-other", effort: "low" } },
    },
    orchestrate: { mode: "manual", model_key: "m-other", effort: null },
  });
  const next = withTarget(prefs, "base", "coder", { mode: "auto", model_key: null, effort: null });
  assert.deepEqual(entryFor(next, "base", "coder"), { mode: "auto", model_key: null, effort: null });
  assert.equal(entryFor(next, "other", "x").model_key, "m-other");
  // Легаси-синглтон читается как fallback всех систем без своей записи.
  assert.equal(next.orchestrate.fallback.model_key, "m-other");
  assert.equal(orchestrateEntry(next, "other").model_key, "m-other");
  assert.equal("base" in next.targets, false);
  const orch = withOrchestrate(next, { mode: "auto", model_key: null, effort: null });
  assert.equal(orch.orchestrate.fallback.mode, "auto");
  // Запись одной системы не трогает fallback и прочие системы.
  const perSystem = withOrchestrate(next, { mode: "manual", model_key: "m-fast", effort: "low" }, "base");
  assert.equal(orchestrateEntry(perSystem, "base").model_key, "m-fast");
  assert.equal(orchestrateEntry(perSystem, "other").model_key, "m-other");
  assert.equal(entryFor(orch, "other", "x").model_key, "m-other");
});

test("область: закреплённая пара, иначе manual-агент своей системы, иначе default агент", () => {
  const prefs = {
    targets: { base: { reviewer: { mode: "manual", model_key: "m-fast", effort: null } } },
    orchestrate: { mode: "auto", model_key: null, effort: null },
  };
  const pinned = scopeFor({ systemKey: "base", agentKey: "coder", systems: SYSTEMS }, prefs);
  assert.equal(pinned.agentKey, "coder");
  const unpinned = scopeFor({ systemKey: "base", agentKey: null, systems: SYSTEMS }, prefs);
  assert.equal(unpinned.agentKey, "reviewer");
  const fallback = scopeFor({ systemKey: "base", agentKey: null, systems: SYSTEMS }, { targets: {} });
  assert.equal(fallback.agentKey, "coder");
  const autoRoute = scopeFor(
    { systemKey: null, agentKey: null, systems: SYSTEMS, defaultSystem: "other" },
    { targets: {} },
  );
  assert.equal(autoRoute.systemKey, "other");
});

test("effort и санитизация: чужой ключ и чужое усилие не едут в PUT", () => {
  assert.deepEqual(effortsFor({ "m-fast": ["low", "high"] }, "m-fast"), ["low", "high"]);
  assert.deepEqual(effortsFor({ "m-deep": [] }, "m-deep"), []);
  assert.deepEqual(
    sanitizeEntry({ mode: "manual", model_key: "m-other", effort: "low" }, CATALOGS.coder, EFFORTS.coder),
    { mode: "auto", model_key: null, effort: null },
  );
  assert.deepEqual(
    sanitizeEntry({ mode: "manual", model_key: "m-deep", effort: "high" }, CATALOGS.coder, EFFORTS.coder),
    { mode: "manual", model_key: "m-deep", effort: null },
  );
});

test("tool_settings: карта нормализуется целиком, null снимает поле, чужие системы целы", () => {
  const normalized = normalizeToolSettings({
    base: { planner: { mode: "careful", note: null, deep: false }, orchestrate: { model_key: "sub-first" } },
    other: { planner: { mode: "fast" } },
  });
  assert.deepEqual(normalized, {
    base: { planner: { mode: "careful", deep: false }, orchestrate: { model_key: "sub-first" } },
    other: { planner: { mode: "fast" } },
  });
  const cleared = withToolSetting(normalized, "base", "planner", "mode", null);
  // Пустая запись инструмента сохраняется: сервер трактует её отдельно от отсутствия.
  assert.deepEqual(cleared.base.planner, { deep: false });
  assert.deepEqual(cleared.other, { planner: { mode: "fast" } });
  const set = withToolSetting(cleared, "base", "planner", "level", 4);
  assert.equal(set.base.planner.level, 4);
  assert.equal(set.base.orchestrate.model_key, "sub-first");
});

test("capabilities: инструменты агента и приоритет сохранённой записи над снимком", () => {
  const planner = {
    tool_key: "planner",
    label: "Planner",
    settings: [{ name: "mode", kind: "enum", label: "Mode" }],
    values: { mode: "fast" },
  };
  const caps = { agents: { coder: { tools: [planner] }, reviewer: { tools: [] } } };
  assert.deepEqual(toolsForAgent(caps, "coder"), [planner]);
  assert.deepEqual(toolsForAgent(caps, "reviewer"), []);
  assert.deepEqual(toolsForAgent(null, "coder"), []);
  // Снимок capabilities даёт дефолт до первой записи...
  assert.deepEqual(toolSettingValues({}, "base", planner), { mode: "fast" });
  // ...а сохранённая (в т.ч. пустая после снятия) запись побеждает снимок.
  assert.deepEqual(toolSettingValues({ base: { planner: {} } }, "base", planner), {});
  assert.deepEqual(toolSettingValues({ base: { planner: { mode: "careful" } } }, "base", planner), { mode: "careful" });
});

test("фактическая модель: manual, цепочка с пропуском и усилие", () => {
  const manual = actualModel(
    { key: "m-fast", from: null },
    { mode: "manual", requested_key: "m-deep", resolved_key: "m-fast", chosen: "m-fast", effort: "low", provider: "p1" },
  );
  assert.equal(manual.key, "m-fast");
  assert.equal(finalModelText(manual), "m-fast · low");
  const auto = actualModel(
    { key: "m-fast", from: "m-old" },
    { mode: "auto", chain: ["m-old", "m-fast"], skipped: [{ key: "m-old", reason: "no route" }], chosen: "m-fast" },
  );
  assert.equal(auto.from, "m-old");
  assert.equal(finalModelText(auto), "m-fast");
  assert.equal(actualModel(null, null), null);
});

// === меню: один экран, автосохранение, capabilities ===

test("меню: один экран — агент сверху, английские подписи, без Save и переходов", async () => {
  const api = fakeApi();
  const ui = setupMenu(api);
  await openMenu(ui);
  // Агент активной системы — первый контрол экрана.
  assert.deepEqual(ui.optionValues("agent"), ["coder", "reviewer"]);
  assert.equal(ui.controlValue("agent"), "coder");
  assert.equal(ui.radio("target-mode", "auto").checked, true);
  assert.equal(ui.radio("target-mode", "manual").checked, false);
  // Кнопки сохранения нет ни в каком виде; экранов агентов больше нет.
  assert.equal(ui.container.textContent.includes("Save"), false);
  assert.equal(ui.container.textContent.includes("Сохранить"), false);
  // Собственный UI попапа — английский, нативных select в DOM нет.
  assert.equal(ui.container.querySelectorAll("select").length, 0);
  assert.match(ui.container.textContent, /Agent/);
  assert.match(ui.container.textContent, /Model/);
  assert.match(ui.container.textContent, /Reasoning/);
  assert.match(ui.container.textContent, /Auto/);
  assert.match(ui.container.textContent, /Exact model/);
  assert.equal(/[\u0400-\u04FF]/.test(ui.container.textContent), false);
  assert.equal(ui.container.find("modelMenu__save"), null);
  assert.equal(ui.container.find("modelMenu__agents"), null);
  assert.equal(ui.container.find("modelMenu__back"), null);
  // Запрос шёл в активную систему с её закреплённым агентом.
  assert.ok(api.calls.gets.every(([, systemKey]) => systemKey === "base"));
  assert.ok(api.calls.gets.some(([, , agentKey]) => agentKey === "coder"));
});

test("меню: точная модель и усилие автосохраняются, подпись кнопки — после сохранения", async () => {
  const api = fakeApi();
  const ui = setupMenu(api);
  await openMenu(ui);
  assert.equal(ui.currentNode.textContent, "Auto");

  ui.chooseRadio("target-mode", "manual");
  await tick();
  assert.equal(api.calls.saves.length, 1);
  const first = api.calls.saves[0][1];
  assert.equal(first.revision, "rev-1");
  // Exact из Auto: первая модель собственной цепочки агента.
  assert.deepEqual(first.targets.base.coder, { mode: "manual", model_key: "m-fast", effort: null });
  assert.deepEqual(first.targets.other.x, { mode: "manual", model_key: "m-other", effort: "low" });
  assert.equal(ui.currentNode.textContent, "Fast");
  assert.equal(ui.controlValue("target-model"), "m-fast");

  ui.choose("target-effort", "high");
  await tick();
  assert.equal(api.calls.saves.length, 2);
  const second = api.calls.saves[1][1];
  assert.equal(second.revision, "rev-2");
  assert.deepEqual(second.targets.base.coder, { mode: "manual", model_key: "m-fast", effort: "high" });
  assert.equal(ui.currentNode.textContent, "Fast · high");
  assert.match(ui.button.getAttribute("aria-label"), /Model for this chat: Fast · high/);
});

test("меню: смена агента подгружает его каталог; без схемы инструментов секции нет", async () => {
  const api = fakeApi();
  const ui = setupMenu(api);
  await openMenu(ui);
  // У coder есть инструменты из capabilities — секции рендерятся.
  assert.equal(ui.container.findAll("modelMenu__tool").length, 2);
  assert.deepEqual(ui.optionValues("target-model"), ["", "m-fast", "m-deep"]);

  ui.choose("agent", "reviewer");
  await tick();
  assert.ok(api.calls.gets.some(([, systemKey, agentKey]) => systemKey === "base" && agentKey === "reviewer"));
  // Каталог теперь цепочки reviewer, секций инструментов нет совсем.
  assert.deepEqual(ui.optionValues("target-model"), ["", "m-reviewer", "m-shared"]);
  assert.equal(ui.controlValue("agent"), "reviewer");
  assert.equal(ui.container.findAll("modelMenu__tool").length, 0);
  assert.equal(ui.control("orchestrate-model"), undefined);
  assert.equal(ui.control("planner-mode"), undefined);
});

test("меню: модель инструмента из capabilities берёт первую модель СВОЕЙ цепочки", async () => {
  const api = fakeApi();
  const ui = setupMenu(api);
  await openMenu(ui);
  // Главная цепочка coder начинается с m-fast — проверяет, что не она подставилась.
  ui.chooseRadio("orchestrate-model-mode", "manual");
  await tick();
  assert.equal(api.calls.saves.length, 1);
  const body = api.calls.saves[0][1];
  assert.equal(body.tool_settings.base.orchestrate.model_key, "sub-first");
  assert.notEqual(body.tool_settings.base.orchestrate.model_key, "m-fast");
  // Главная запись агента при этом не тронута.
  assert.equal(body.targets.base?.coder, undefined);
  assert.equal(ui.controlValue("orchestrate-model"), "sub-first");
  assert.equal(ui.radio("orchestrate-model-mode", "manual").checked, true);
});

test("меню: generic enum/bool/int/string едут в tool_settings полной картой", async () => {
  const api = fakeApi();
  const ui = setupMenu(api);
  await openMenu(ui);

  ui.choose("planner-mode", "careful");
  await tick();
  assert.equal(api.calls.saves.at(-1)[1].tool_settings.base.planner.mode, "careful");

  const deep = ui.control("planner-deep");
  deep.checked = false;
  ui.fire(deep, "change");
  await tick();
  const afterBool = api.calls.saves.at(-1)[1].tool_settings.base.planner;
  assert.equal(afterBool.deep, false);
  // Полная карта: ранее выбранный enum не потерян.
  assert.equal(afterBool.mode, "careful");

  ui.choose("planner-level", "4");
  await tick();
  assert.equal(api.calls.saves.at(-1)[1].tool_settings.base.planner.level, 4);

  ui.choose("planner-note", "hello");
  await tick();
  assert.equal(api.calls.saves.at(-1)[1].tool_settings.base.planner.note, "hello");

  ui.choose("planner-note", "");
  await tick();
  assert.equal(api.calls.saves.at(-1)[1].tool_settings.base.planner.note, undefined);
});

test("меню: сегменты Auto/Exact model — настоящие radio внутри, подпись Reasoning", async () => {
  const api = fakeApi();
  const ui = setupMenu(api);
  await openMenu(ui);
  const segments = ui.container.findAll("modelMenu__segment");
  // Главная пара + пара инструмента из capabilities.
  assert.equal(segments.length, 4);
  for (const segment of segments) {
    const input = segment.querySelector("input");
    assert.ok(input, "в сегменте настоящий input");
    assert.ok(input.listeners.change?.length, "change на radio сохранён");
    assert.equal(input.listeners.input, undefined);
  }
  assert.equal(segments[0].classList.contains("is-active"), true);
  assert.equal(segments[1].classList.contains("is-active"), false);
  assert.match(segments[0].textContent, /Auto/);
  assert.match(segments[1].textContent, /Exact model/);
  // Короткие подписи полей: декларации фейка — Model/Reasoning, обрезанных нет.
  assert.equal(ui.container.textContent.includes("Reasoning"), true);
  assert.equal(ui.container.textContent.includes("Model"), true);
  assert.equal(ui.container.textContent.includes("…"), false);
});

test("меню: шестерёнка открывает постоянную цепочку выбранного агента", async () => {
  const api = fakeApi();
  const ui = setupMenu(api);
  await openMenu(ui);
  const gear = ui.container.querySelectorAll(".modelMenu__gear")[0];
  assert.ok(gear, "кнопка-шестерёнка у поля модели");
  assert.ok(gear.querySelector("svg"), "иконка из icons.js");
  gear.click();
  await tick();
  assert.deepEqual(ui.chainEdits, [{ systemKey: "base", agentKey: "coder" }]);
  assert.equal(ui.container.hidden, true);
});

test("меню: dropdown-триггеры — click/keydown без input/change, один выбор = один PUT", async () => {
  const api = fakeApi({
    initial: { targets: { base: { coder: { mode: "manual", model_key: "m-fast", effort: null } } } },
  });
  const ui = setupMenu(api);
  await openMenu(ui);
  const controls = ui.container.querySelectorAll(".modelMenu__control");
  assert.ok(controls.length > 3);
  for (const node of controls) {
    assert.equal(node.listeners.input, undefined, `нет input у ${node.dataset.control}`);
    if (ui.isDropdown(node)) {
      assert.ok(node.listeners.click?.length, `есть click у dropdown ${node.dataset.control}`);
      assert.ok(node.listeners.keydown?.length, `есть keydown у dropdown ${node.dataset.control}`);
      assert.equal(node.listeners.change, undefined, `нет change у dropdown ${node.dataset.control}`);
      assert.equal(node.tagName, "BUTTON");
    } else {
      assert.ok(node.listeners.change?.length, `есть change у ${node.dataset.control}`);
    }
  }
  assert.equal(ui.container.querySelectorAll("select").length, 0);
  ui.choose("target-model", "m-deep");
  await tick();
  assert.equal(api.calls.saves.length, 1);
  assert.equal(api.calls.saves[0][1].targets.base.coder.model_key, "m-deep");
});

test("меню: 409 перечитывает сервер и откатывает оптимистичную правку", async () => {
  const api = fakeApi();
  const ui = setupMenu(api);
  await openMenu(ui);
  // Кто-то другой сохранил manual m-deep/low — ревизия уехала.
  api.external({
    targets: {
      base: { coder: { mode: "manual", model_key: "m-deep", effort: "medium" } },
      other: { x: { mode: "manual", model_key: "m-other", effort: "low" } },
    },
  });
  ui.chooseRadio("target-mode", "manual");
  await tick();
  assert.equal(api.calls.saves.length, 1);
  assert.match(ui.container.find("modelMenu__error")?.textContent ?? "", /Changed elsewhere/);
  // Показано серверное, а не наша несостоявшаяся правка m-fast.
  assert.equal(ui.controlValue("target-model"), "m-deep");
  assert.equal(ui.controlValue("target-effort"), "medium");
  assert.equal(ui.radio("target-mode", "manual").checked, true);
});

test("меню: ошибка сохранения откатывает к сохранённому, подпись не меняется", async () => {
  const api = fakeApi({
    onSave: async () => {
      const error = new Error("boom");
      error.status = 500;
      throw error;
    },
  });
  const ui = setupMenu(api);
  await openMenu(ui);
  assert.equal(ui.currentNode.textContent, "Auto");
  ui.chooseRadio("target-mode", "manual");
  await tick();
  assert.equal(api.calls.saves.length, 1);
  assert.match(ui.container.find("modelMenu__error")?.textContent ?? "", /Failed to save/);
  assert.equal(ui.radio("target-mode", "auto").checked, true);
  assert.equal(ui.currentNode.textContent, "Auto");
});

test("меню: смена агента сначала досылает несохранённое по прежнему агенту", async () => {
  const api = fakeApi({
    initial: { targets: { base: { coder: { mode: "manual", model_key: "m-fast", effort: null } } } },
  });
  const ui = setupMenu(api);
  await openMenu(ui);
  ui.choose("target-effort", "high");
  // До debounce-таймера переключаем агента: PUT по coder должен уйти раньше GET reviewer.
  ui.choose("agent", "reviewer");
  await tick();
  assert.equal(api.calls.saves.length, 1);
  assert.equal(api.calls.saves[0][1].targets.base.coder.effort, "high");
  const saveAt = api.calls.events.findIndex(([kind]) => kind === "save");
  const getReviewerAt = api.calls.events.findIndex(([kind, agent]) => kind === "get" && agent === "reviewer");
  assert.ok(saveAt !== -1 && getReviewerAt > saveAt, "PUT раньше GET нового агента");
  assert.equal(ui.controlValue("agent"), "reviewer");
});

test("меню: пока первый load летит, повторные не дублируют запрос", async () => {
  const api = fakeApi();
  const release = api.hold("coder");
  const ui = setupMenu(api);
  ui.button.click();
  await tick(3);
  assert.equal(api.calls.gets.filter(([, , agentKey]) => agentKey === "coder").length, 1);
  release();
  await tick();
  assert.ok(ui.control("target-model"));
});

test("меню: медленный ответ смены агента не перебивает свежий выбор", async () => {
  const api = fakeApi();
  const ui = setupMenu(api);
  await openMenu(ui);
  const release = api.hold("reviewer");
  ui.choose("agent", "reviewer");
  await tick(3);
  ui.choose("agent", "coder");
  await tick();
  assert.deepEqual(ui.optionValues("target-model"), ["", "m-fast", "m-deep"]);
  release();
  await tick();
  // Поздний reviewer-ответ проигнорирован токеном загрузки.
  assert.deepEqual(ui.optionValues("target-model"), ["", "m-fast", "m-deep"]);
  assert.equal(ui.controlValue("agent"), "coder");
});

test("подпись финала: автор не тронут, фактическая модель рядом и только над текстом", () => {
  const message = createMessage({
    role: "assistant",
    content: "Done.",
    author: "Coder",
    authorKey: "coder",
    answerModel: { key: "m-fast", from: "m-old", provider: "p1", label: "Fast", effort: "high" },
    modelSelection: {
      mode: "auto",
      chain: ["m-old", "m-fast"],
      skipped: [{ key: "m-old", reason: "no route" }],
      chosen: "m-fast",
      effort: "high",
      provider: "p1",
      label: "Fast",
    },
  });
  const author = message.el.find("msg__finalAuthor");
  assert.equal(author.textContent, "Coder");
  assert.equal(author.hidden, false);
  const finalModel = message.el.find("msg__finalModel");
  assert.equal(finalModel.textContent, "m-fast · high");
  assert.equal(finalModel.hidden, false);
  const chip = message.el.find("msg__model");
  assert.equal(chip.textContent, "m-fast");
  assert.equal(chip.classList.contains("is-switched"), true);
  assert.match(chip.title, /m-old/);
  assert.match(chip.title, /no route/);
  assert.match(chip.title, /high/);
});

test("подпись финала: пустой текст прячет модель, живой кадр её показывает", () => {
  const message = createMessage({ role: "assistant", content: "", answerModel: { key: "m-fast" } });
  assert.equal(message.el.find("msg__finalModel").hidden, true);
  message.setText("Answer");
  assert.equal(message.el.find("msg__finalModel").hidden, false);
  message.setModel({ key: "m-deep", effort: "low", provider: "p2" });
  assert.equal(message.el.find("msg__model").textContent, "m-deep");
  assert.equal(message.el.find("msg__finalModel").textContent, "m-deep · low");
  message.adopt({
    answerModel: { key: "m-fast", from: null },
    modelSelection: { mode: "manual", requested_key: "m-deep", resolved_key: "m-fast", chosen: "m-fast", effort: null },
  });
  assert.equal(message.el.find("msg__model").textContent, "m-fast");
  assert.match(message.el.find("msg__model").title, /Manual choice/);
});

test("listbox: структура и aria, клик-открытие, повторный клик закрывает, выбор того же пункта не сохраняет", async () => {
  const api = fakeApi();
  const ui = setupMenu(api);
  await openMenu(ui);
  const trigger = ui.control("agent");
  assert.equal(trigger.tagName, "BUTTON");
  assert.equal(trigger.getAttribute("aria-haspopup"), "listbox");
  assert.equal(trigger.getAttribute("aria-expanded"), "false");
  assert.equal(ui.container.querySelectorAll("select").length, 0);

  ui.openDropdown("agent");
  const listbox = ui.listboxFor("agent");
  assert.equal(listbox.getAttribute("role"), "listbox");
  assert.equal(trigger.getAttribute("aria-expanded"), "true");
  assert.equal(trigger.getAttribute("aria-controls"), listbox.getAttribute("id"));
  // Меню позиционируется fixed-стилями от триггера (в фейке — фолбэк-прямоугольник).
  assert.match(listbox.style.top, /px$/);
  assert.match(listbox.style.left, /px$/);
  assert.match(listbox.style.width, /px$/);
  assert.match(listbox.style.maxHeight, /px$/);
  const options = ui.dropdownOptionNodes("agent");
  assert.deepEqual(options.map((node) => node.dataset.value), ["coder", "reviewer"]);
  assert.ok(options.every((node) => node.getAttribute("role") === "option"));
  assert.deepEqual(options.map((node) => node.getAttribute("aria-selected")), ["true", "false"]);
  // Активный пункт — выбранный агент, триггер его адресует.
  assert.equal(trigger.getAttribute("aria-activedescendant"), options[0].getAttribute("id"));
  assert.equal(options[0].classList.contains("is-active"), true);

  // Клик по уже выбранному пункту: меню закрылось, PUT нет (как change у select).
  options[0].click();
  await tick();
  assert.equal(trigger.getAttribute("aria-expanded"), "false");
  assert.equal(listbox.hidden, true);
  assert.equal(api.calls.saves.length, 0);
  assert.equal(ui.container.hidden, false);

  // Повторный клик по триггеру открывает и закрывает без выбора.
  ui.openDropdown("agent");
  ui.control("agent").click();
  assert.equal(ui.control("agent").getAttribute("aria-expanded"), "false");
  assert.equal(ui.container.hidden, false);
});

test("listbox: клавиатура — стрелки/Home/End/Enter, Escape и Tab закрывают без сохранения", async () => {
  const api = fakeApi();
  const ui = setupMenu(api);
  await openMenu(ui);
  const trigger = ui.control("target-model");
  // ArrowDown на закрытом триггере открывает меню.
  const openEvent = ui.fireKey(trigger, "ArrowDown");
  assert.equal(openEvent.defaultPrevented, true);
  assert.equal(trigger.getAttribute("aria-expanded"), "true");
  const options = ui.dropdownOptionNodes("target-model");
  assert.equal(trigger.getAttribute("aria-activedescendant"), options[0].getAttribute("id"));

  ui.fireKey(trigger, "ArrowDown");
  assert.equal(trigger.getAttribute("aria-activedescendant"), options[1].getAttribute("id"));
  ui.fireKey(trigger, "End");
  assert.equal(trigger.getAttribute("aria-activedescendant"), options[2].getAttribute("id"));
  assert.equal(options[2].classList.contains("is-active"), true);
  ui.fireKey(trigger, "ArrowDown");
  assert.equal(trigger.getAttribute("aria-activedescendant"), options[0].getAttribute("id"), "стрелка вниз с конца заворачивает");
  ui.fireKey(trigger, "ArrowUp");
  assert.equal(trigger.getAttribute("aria-activedescendant"), options[2].getAttribute("id"), "стрелка вверх с начала заворачивает");
  ui.fireKey(trigger, "Home");
  assert.equal(trigger.getAttribute("aria-activedescendant"), options[0].getAttribute("id"));

  ui.fireKey(trigger, "ArrowDown");
  ui.fireKey(trigger, "ArrowDown");
  ui.fireKey(trigger, "Enter");
  await tick();
  assert.equal(api.calls.saves.length, 1);
  assert.equal(api.calls.saves[0][1].targets.base.coder.model_key, "m-deep");
  // Фокус вернулся на (пересозданный) триггер той же контролы.
  assert.equal(dom.document.activeElement, ui.control("target-model"));
  assert.equal(ui.control("target-model").getAttribute("aria-expanded"), "false");

  // Escape закрывает только меню: попап жив, фокус на триггере, сохранений нет.
  const effortTrigger = ui.control("target-effort");
  ui.openDropdown("target-effort");
  ui.fireKey(effortTrigger, "ArrowDown");
  ui.fireKey(effortTrigger, "Escape");
  assert.equal(effortTrigger.getAttribute("aria-expanded"), "false");
  assert.equal(dom.document.activeElement, effortTrigger);
  assert.equal(ui.container.hidden, false);
  await tick();
  assert.equal(api.calls.saves.length, 1);

  // Tab закрывает меню без выбора и без preventDefault (фокус идёт дальше нативно).
  ui.openDropdown("target-effort");
  const tabEvent = ui.fireKey(effortTrigger, "Tab");
  assert.equal(tabEvent.defaultPrevented, false);
  assert.equal(effortTrigger.getAttribute("aria-expanded"), "false");
  assert.equal(ui.container.hidden, false);
  await tick();
  assert.equal(api.calls.saves.length, 1);
});

test("listbox: фокус после Enter — NodeList без .find и возврат после disabled flush-рендера", async () => {
  const api = fakeApi();
  const ui = setupMenu(api);
  await openMenu(ui);
  const trigger = ui.control("target-model");
  ui.openDropdown("target-model");
  ui.fireKey(trigger, "ArrowDown");
  // Настоящий querySelectorAll возвращает NodeList: итерируемый, но без .find —
  // фейковый DOM отдавал массив и прятал падение фокуса в реальном браузере.
  const original = ui.container.querySelectorAll.bind(ui.container);
  ui.container.querySelectorAll = (selector) => {
    const result = original(selector);
    return {
      length: result.length,
      item: (index) => result[index],
      [Symbol.iterator]() {
        return result[Symbol.iterator]();
      },
    };
  };
  // Реальный браузер не фокусирует disabled-кнопку (flush-рендер на Saving…):
  // фейковый focus() это игнорировал и прятал потерю фокуса.
  const proto = Object.getPrototypeOf(trigger);
  const originalFocus = proto.focus;
  proto.focus = function () {
    if (this.disabled || this.getAttribute?.("disabled") != null) return;
    return originalFocus.call(this);
  };
  try {
    ui.fireKey(trigger, "Enter");
  } finally {
    ui.container.querySelectorAll = original;
  }
  await tick();
  proto.focus = originalFocus;
  assert.equal(api.calls.saves.length, 1);
  assert.equal(api.calls.saves[0][1].targets.base.coder.model_key, "m-fast");
  assert.equal(dom.document.activeElement, ui.control("target-model"));
  assert.equal(ui.control("target-model").getAttribute("aria-expanded"), "false");
});

test("listbox: outside-click внутри попапа закрывает только меню, снаружи — и попап; клик по меню попап не закрывает", async () => {
  const api = fakeApi();
  const ui = setupMenu(api);
  await openMenu(ui);
  ui.openDropdown("agent");
  const listbox = ui.listboxFor("agent");
  // Pointerdown по пункту меню (оно в body, вне контейнера попапа) — не outside.
  ui.fireDocument("pointerdown", { target: listbox, preventDefault() {}, stopPropagation() {} });
  assert.equal(ui.control("agent").getAttribute("aria-expanded"), "true");
  assert.equal(ui.container.hidden, false);
  // Внутри попапа, но вне меню — закрыто только меню.
  ui.fireDocument("pointerdown", { target: ui.container, preventDefault() {}, stopPropagation() {} });
  assert.equal(ui.control("agent").getAttribute("aria-expanded"), "false");
  assert.equal(ui.container.hidden, false);
  // Снаружи — закрывается и попап.
  ui.openDropdown("agent");
  ui.fireDocument("pointerdown", { target: dom.document.body, preventDefault() {}, stopPropagation() {} });
  assert.equal(ui.container.hidden, true);
  assert.equal(api.calls.saves.length, 0);
});

test("listbox: смена агента/рендер закрывают открытое меню; Escape документа сначала закрывает меню, потом попап", async () => {
  const api = fakeApi();
  const ui = setupMenu(api);
  await openMenu(ui);
  ui.openDropdown("agent");
  ui.choose("agent", "reviewer");
  await tick();
  // После смены агента меню закрыто, список опций нового триггера не висит в body.
  assert.equal(ui.control("agent").getAttribute("aria-expanded"), "false");
  assert.equal(ui.listboxFor("agent"), undefined);
  assert.equal(ui.controlValue("agent"), "reviewer");

  ui.openDropdown("target-model");
  ui.fireDocument("keydown", { key: "Escape", preventDefault() {}, stopPropagation() {} });
  assert.equal(ui.control("target-model").getAttribute("aria-expanded"), "false");
  assert.equal(ui.container.hidden, false, "первый Escape попап не закрывает");
  assert.equal(dom.document.activeElement, ui.control("target-model"));
  ui.fireDocument("keydown", { key: "Escape", preventDefault() {}, stopPropagation() {} });
  assert.equal(ui.container.hidden, true, "второй Escape закрывает попап");
});

test("источник: без нативных select и без русских UI-строк; YAML — английские имена", () => {
  const source = readFileSync(new URL("../apps/web_chat/js/ui/model-menu.js", import.meta.url), "utf8");
  // Комментарии кода могут быть русскими — проверяем только код без комментариев.
  const codeOnly = source.replace(/\/\*[\s\S]*?\*\//g, "").replace(/\/\/.*$/gm, "");
  assert.equal(/[\u0400-\u04FF]/.test(codeOnly), false);
  assert.equal(codeOnly.includes('"select.'), false);
  assert.equal(codeOnly.includes('h("option"'), false);
  assert.equal(codeOnly.includes('createElement("select")'), false);
  assert.match(codeOnly, /aria-haspopup": "listbox"/);
  assert.match(codeOnly, /role: "listbox"/);
  assert.match(codeOnly, /"listbox"/);

  const html = readFileSync(new URL("../apps/web_chat/index.html", import.meta.url), "utf8");
  const buttonLine = html.slice(html.indexOf('id="model-menu-button"'));
  const buttonChunk = buttonLine.slice(0, buttonLine.indexOf("\n"));
  assert.match(buttonChunk, /title="Model and reasoning for this chat"/);
  assert.match(buttonChunk, /aria-label="Model and reasoning for this chat"/);
  assert.match(buttonChunk, />Model</);
  assert.equal(/[\u0400-\u04FF]/.test(buttonChunk), false);

  for (const rel of ["../examples/coordinator-pipeline/config.yaml", "../examples/video-editor/config.yaml"]) {
    const yaml = readFileSync(new URL(rel, import.meta.url), "utf8");
    assert.match(yaml, /name: "Dynamic subagents"/);
    assert.match(yaml, /label: "Model"/);
    assert.match(yaml, /label: "Reasoning"/);
    assert.equal(yaml.includes("Динамические субагенты"), false);
  }
  const coordinator = readFileSync(new URL("../examples/coordinator-pipeline/config.yaml", import.meta.url), "utf8");
  assert.match(coordinator, / {4}name: Coordinator\n/);
  assert.equal(coordinator.includes("name: Координатор"), false);
});


test("tier: строка Tier только при tiers+scope, смена области без PUT и переживает ререндер", async () => {
  const api = fakeApi({
    tiers: { fast: ["sub-deep"], strong: ["sub-first"] },
    tierScope: true,
    chain: ["sub-first", "sub-deep"],
    initial: { generic: { base: { orchestrate: { model_key: "sub-first", effort: "low" } } } },
  });
  const ui = setupMenu(api);
  await openMenu(ui);
  // Default наследует legacy flat, опции модели Default — базовая chain.
  assert.equal(ui.controlValue("orchestrate-tier"), "");
  assert.deepEqual(ui.optionValues("orchestrate-tier"), ["", "fast", "strong"]);
  assert.equal(ui.controlValue("orchestrate-model"), "sub-first");
  assert.deepEqual(ui.optionValues("orchestrate-model"), ["", "sub-first", "sub-deep"]);

  ui.choose("orchestrate-tier", "fast");
  await tick();
  assert.equal(api.calls.saves.length, 0, "смена области PUT не вызывает");
  assert.equal(ui.controlValue("orchestrate-tier"), "fast");
  // В области fast своя цепочка; унаследованная flat-модель в неё не входит — Auto.
  assert.deepEqual(ui.optionValues("orchestrate-model"), ["", "sub-deep"]);
  assert.equal(ui.controlValue("orchestrate-model"), "");

  ui.choose("orchestrate-model", "sub-deep");
  await tick();
  assert.equal(api.calls.saves.length, 1);
  // Выбранная область пережила ререндер от автосейва.
  assert.equal(ui.controlValue("orchestrate-tier"), "fast");
  assert.equal(ui.controlValue("orchestrate-model"), "sub-deep");

  ui.choose("orchestrate-tier", "");
  assert.equal(ui.controlValue("orchestrate-model"), "sub-first", "Default снова показывает flat");
});

test("tier: запись области независима, {} явный Auto отменяет flat, Exact берёт первую из своей chain", async () => {
  const api = fakeApi({
    tiers: { fast: ["sub-deep"], strong: ["sub-first"] },
    tierScope: true,
    // Базовая chain намеренно в обратном порядке против model_chain.
    chain: ["sub-deep", "sub-first"],
    initial: { generic: { base: { orchestrate: { model_key: "sub-first", effort: "low" } } } },
  });
  const ui = setupMenu(api);
  await openMenu(ui);
  const orchOf = (save) => save[1].tool_settings.base.orchestrate;

  // Default: явный Auto пишет tiers[""] = {} и не трогает legacy flat.
  ui.choose("orchestrate-model", "");
  await tick();
  assert.equal(api.calls.saves.length, 1);
  assert.deepEqual(orchOf(api.calls.saves.at(-1)).tiers, { "": {} });
  assert.equal(orchOf(api.calls.saves.at(-1)).model_key, "sub-first");

  // После переоткрытия Default всё ещё Auto, хотя flat на месте.
  ui.menu.close();
  await tick();
  await openMenu(ui);
  assert.equal(ui.controlValue("orchestrate-model"), "", "явный {} отменяет наследование flat");

  // Exact в Default берёт первую модель базовой chain (sub-deep), не model_chain.
  ui.chooseRadio("orchestrate-model-mode", "manual");
  await tick();
  assert.deepEqual(orchOf(api.calls.saves.at(-1)).tiers[""], { model_key: "sub-deep", effort: null });

  // Область fast пишет свою запись, Default и flat не тронуты.
  ui.choose("orchestrate-tier", "fast");
  ui.choose("orchestrate-model", "sub-deep");
  await tick();
  assert.deepEqual(orchOf(api.calls.saves.at(-1)).tiers.fast, { model_key: "sub-deep", effort: "low" });
  assert.deepEqual(orchOf(api.calls.saves.at(-1)).tiers[""], { model_key: "sub-deep", effort: null });
  assert.equal(orchOf(api.calls.saves.at(-1)).model_key, "sub-first");

  // Effort области пишется в ту же запись, модель не теряется.
  ui.choose("orchestrate-effort", "high");
  await tick();
  assert.deepEqual(orchOf(api.calls.saves.at(-1)).tiers.fast, { model_key: "sub-deep", effort: "high" });
});

test("tier: быстрые переключения областей — правки не теряются, один coalesced PUT", async () => {
  const api = fakeApi({
    tiers: { fast: ["sub-deep"], strong: ["sub-first"] },
    tierScope: true,
    chain: ["sub-first", "sub-deep"],
    initial: { generic: { base: { orchestrate: { model_key: "sub-first", effort: "low" } } } },
  });
  const ui = setupMenu(api);
  await openMenu(ui);
  // Без tick() между действиями: debounce coalesces всё в один PUT.
  ui.choose("orchestrate-tier", "fast");
  ui.choose("orchestrate-model", "sub-deep");
  ui.choose("orchestrate-tier", "strong");
  ui.chooseRadio("orchestrate-model-mode", "manual");
  ui.choose("orchestrate-tier", "fast");
  assert.equal(ui.controlValue("orchestrate-model"), "sub-deep", "правка fast на месте после возврата");
  await tick();
  assert.equal(api.calls.saves.length, 1);
  const tiers = api.calls.saves[0][1].tool_settings.base.orchestrate.tiers;
  assert.deepEqual(tiers.fast, { model_key: "sub-deep", effort: "low" });
  assert.deepEqual(tiers.strong, { model_key: "sub-first", effort: "low" });
  assert.equal(tiers[""], undefined);
  assert.equal(ui.controlValue("orchestrate-tier"), "fast");
});

test("tier: без tiers или без scope строки Tier нет, запись прежняя flat", async () => {
  for (const opts of [
    { tierScope: true },
    { tiers: { fast: ["sub-deep"] }, tierScope: false },
  ]) {
    const api = fakeApi({ ...opts, initial: { generic: { base: { orchestrate: { model_key: "sub-first" } } } } });
    const ui = setupMenu(api);
    await openMenu(ui);
    assert.equal(ui.control("orchestrate-tier"), undefined);
    ui.choose("orchestrate-model", "sub-deep");
    await tick();
    const orch = api.calls.saves.at(-1)[1].tool_settings.base.orchestrate;
    assert.equal(orch.model_key, "sub-deep");
    assert.equal(orch.tiers, undefined);
  }
});

test("tier: произвольное имя области работает как есть", async () => {
  const api = fakeApi({
    tiers: { "turbo zebra": ["sub-deep"] },
    tierScope: true,
    chain: ["sub-first"],
    initial: { generic: { base: { orchestrate: { model_key: "sub-first" } } } },
  });
  const ui = setupMenu(api);
  await openMenu(ui);
  assert.deepEqual(ui.optionValues("orchestrate-tier"), ["", "turbo zebra"]);
  ui.choose("orchestrate-tier", "turbo zebra");
  assert.deepEqual(ui.optionValues("orchestrate-model"), ["", "sub-deep"]);
  ui.choose("orchestrate-model", "sub-deep");
  await tick();
  assert.deepEqual(api.calls.saves.at(-1)[1].tool_settings.base.orchestrate.tiers["turbo zebra"], {
    model_key: "sub-deep",
    effort: null,
  });
});

test("exact_catalog: главный Exact — полный каталог, не-цепочная модель видна и сохраняется, пик по цепочке", async () => {
  const api = fakeApi({
    exactCatalog: {
      "m-exact-only": { label: "Exact Only" },
      "m-fast": { label: "Fast" },
      "sub-first": { label: "Sub First" },
    },
    initial: { targets: { base: { coder: { mode: "manual", model_key: "m-exact-only", effort: null } } } },
  });
  const ui = setupMenu(api);
  await openMenu(ui);
  // Список Exact — весь exact_catalog, а не цепочный catalog.
  assert.deepEqual(ui.optionValues("target-model"), ["", "m-exact-only", "m-fast", "sub-first"]);
  // Сохранённая не-цепочная модель не сбрасывается в Auto и подписана из exact.
  assert.equal(ui.controlValue("target-model"), "m-exact-only");
  assert.equal(ui.radio("target-mode", "manual").checked, true);
  assert.equal(ui.currentNode.textContent, "Exact Only");

  // Выбор другой не-цепочной модели проходит sanitize и сохраняется.
  ui.choose("target-model", "sub-first");
  await tick();
  assert.equal(api.calls.saves.at(-1)[1].targets.base.coder.model_key, "sub-first");

  // Auto → Exact: начальный пик — первая модель цепочки (m-fast), не первый ключ exact.
  ui.chooseRadio("target-mode", "auto");
  await tick();
  assert.equal(ui.radio("target-mode", "auto").checked, true);
  assert.equal(ui.currentNode.textContent, "Auto");
  ui.chooseRadio("target-mode", "manual");
  await tick();
  assert.equal(api.calls.saves.at(-1)[1].targets.base.coder.model_key, "m-fast");
});

test("exact_catalog: Exact инструмента и tier-области — полный каталог, пик по своей цепочке", async () => {
  const api = fakeApi({
    exactCatalog: {
      "m-exact-only": { label: "Exact Only" },
      "sub-deep": { label: "Sub Deep" },
      "sub-first": { label: "Sub First" },
      "m-fast": { label: "Fast" },
    },
    tiers: { fast: ["sub-deep"] },
    tierScope: true,
    chain: ["sub-first", "sub-deep"],
    initial: { generic: { base: { orchestrate: { model_key: "sub-first", effort: "low" } } } },
  });
  const ui = setupMenu(api);
  await openMenu(ui);
  const orchOf = (save) => save[1].tool_settings.base.orchestrate;
  // Default-область: список уже полный, а не только базовая цепочка.
  assert.deepEqual(ui.optionValues("orchestrate-model"), ["", "m-exact-only", "sub-deep", "sub-first", "m-fast"]);
  assert.equal(ui.controlValue("orchestrate-model"), "sub-first");

  // Область tier: цепочка fast список не сужает, выбор вне её сохраняется в свою запись.
  ui.choose("orchestrate-tier", "fast");
  assert.deepEqual(ui.optionValues("orchestrate-model"), ["", "m-exact-only", "sub-deep", "sub-first", "m-fast"]);
  ui.choose("orchestrate-model", "m-exact-only");
  await tick();
  assert.deepEqual(orchOf(api.calls.saves.at(-1)).tiers.fast, { model_key: "m-exact-only", effort: "low" });

  // Auto → Exact в области fast: пик — первая модель своей цепочки (sub-deep).
  ui.choose("orchestrate-model", "");
  await tick();
  assert.deepEqual(orchOf(api.calls.saves.at(-1)).tiers.fast, {});
  ui.chooseRadio("orchestrate-model-mode", "manual");
  await tick();
  assert.deepEqual(orchOf(api.calls.saves.at(-1)).tiers.fast, { model_key: "sub-deep", effort: null });
});

test("exact_catalog отсутствует (старый API): прежние списки и пик, несохраняемое не предлагается", async () => {
  const api = fakeApi({
    initial: {
      targets: { base: { coder: { mode: "manual", model_key: "m-ghost", effort: null } } },
      generic: { base: { orchestrate: { model_key: "sub-first" } } },
    },
  });
  const ui = setupMenu(api);
  await openMenu(ui);
  // Главный Exact — только цепочный catalog, как раньше.
  assert.deepEqual(ui.optionValues("target-model"), ["", "m-fast", "m-deep"]);
  // Инструмент — прежняя фильтрация по опциям/цепочке настройки.
  assert.deepEqual(ui.optionValues("orchestrate-model"), ["", "sub-first", "sub-deep"]);
  // Auto → Exact пикает первую цепочную модель, призрачную не предлагает.
  ui.chooseRadio("target-mode", "auto");
  await tick();
  ui.chooseRadio("target-mode", "manual");
  await tick();
  assert.equal(api.calls.saves.at(-1)[1].targets.base.coder.model_key, "m-fast");
});

test("кнопка модели — не в панели «+», а рядом с ней в баре; wiring в main", () => {
  const html = readFileSync(new URL("../apps/web_chat/index.html", import.meta.url), "utf8");
  const lt = String.fromCharCode(60);
  const tools = html.indexOf('id="composer-tools"');
  const toolsClose = html.indexOf(lt + "/details" + String.fromCharCode(62), tools);
  const menuButton = html.indexOf('id="model-menu-button"');
  const menuPanel = html.indexOf('id="model-menu"');
  assert.ok(tools !== -1 && toolsClose > tools);
  // Кнопка и панель целиком после закрывающего тега details: в саму панель не попадают.
  assert.ok(menuButton > toolsClose && menuPanel > toolsClose);
  const panel = html.slice(tools, toolsClose);
  assert.equal(panel.includes("model-menu-button"), false);
  assert.equal(panel.includes('id="attach"'), true);
  assert.equal(panel.includes('id="compact-context"'), true);
  const header = html.slice(0, tools);
  assert.equal(header.includes("model-menu-button"), false);
  // Подпись текущего режима — внутри той же кнопки, отдельной кнопкой в баре.
  const buttonLine = html.slice(menuButton, html.indexOf("\n", menuButton));
  assert.equal(buttonLine.includes('id="model-menu-current"'), true);
  const css = readFileSync(new URL("../apps/web_chat/styles/chat.css", import.meta.url), "utf8");
  assert.match(css, /\.modelSelector__button \{/);
  assert.match(css, /\.modelMenu \{[^}]*position: absolute/);
  assert.match(css, /\.modelMenu__tool \{/);
  assert.match(css, /\.modelMenu__gear \{/);
  assert.match(css, /\.modelMenu__segments \{/);
  assert.match(css, /\.modelMenu__listbox \{[^}]*position: fixed/);
  assert.match(css, /\.modelMenu__option \{/);
  assert.match(css, /\.modelMenu__dropdownButton \{/);
  assert.match(css, /\.modelMenu__segment\.is-active \{[^}]*color: #fff/);
  const main = readFileSync(new URL("../apps/web_chat/js/main.js", import.meta.url), "utf8");
  assert.match(main, /createModelMenu\(/);
  assert.match(main, /openModelChains/);
  assert.match(main, /onOpen/);
  assert.match(main, /modelMenu\.close\(\)/);
});
