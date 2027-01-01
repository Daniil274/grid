import assert from "node:assert/strict";
import test from "node:test";
import { installFakeDom } from "./fake_dom.mjs";

installFakeDom();
const dom = { document: globalThis.document };

// Перехватываем window/global события: модель-меню слушает grid:profile-ready.
const globalListeners = new Map();
globalThis.addEventListener = (type, listener) => {
  if (!globalListeners.has(type)) globalListeners.set(type, []);
  globalListeners.get(type).push(listener);
};
const fireProfileReady = (detail = {}) => {
  for (const listener of globalListeners.get("grid:profile-ready") ?? []) {
    listener(new CustomEvent("grid:profile-ready", { detail }));
  }
};

const { createModelMenu } = await import("../apps/web_chat/js/ui/model-menu.js");
const { createStore } = await import("../apps/web_chat/js/lib/store.js");

const clone = (value) => JSON.parse(JSON.stringify(value));
const tick = async (rounds = 18) => {
  for (let i = 0; i < rounds; i += 1) await new Promise((resolve) => setTimeout(resolve, 0));
};

const MODELS = {
  "m-fast": { name: "Fast", provider: "p1" },
  "m-deep": { name: "Deep", provider: "p1" },
  "m-alt": { name: "Alt", provider: "p2" },
  "m-orch": { name: "Orch", provider: "p1" },
  "m-orch-fast": { name: "OrchFast", provider: "p1" },
  "m-exact": { name: "ExactOnly", provider: "p2" },
};
const EFFORTS = Object.fromEntries(
  Object.keys(MODELS).map((key) => [key, ["low", "high"]]),
);

// Активные модельные профили: API отдаёт уже resolved цепочки/tiers инструмента.
const PROFILES = {
  p1: {
    agents: { coder: ["m-fast", "m-deep"], reviewer: ["m-fast"] },
    orchestrate: { models: ["m-orch"], tiers: { fast: ["m-orch-fast"] } },
  },
  p2: {
    agents: { coder: ["m-alt", "m-fast"], reviewer: ["m-alt"] },
    orchestrate: { models: ["m-alt"], tiers: { fast: ["m-orch"] } },
  },
};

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
];

/**
 * Фейковый сервер по контракту model-preferences: предпочтения per-chat,
 * active profile меняет resolved catalog/chain/tiers и capabilities инструмента.
 */
function fakeApi({ conversations = {}, profile = "p1" } = {}) {
  const calls = { gets: [], saves: [] };
  let activeProfile = profile;
  let revisionNo = 1;
  const chats = {};
  for (const [id, conv] of Object.entries(conversations)) {
    chats[id] = {
      targets: clone(conv.targets ?? {}),
      orchestrate: clone(
        conv.orchestrate ?? { systems: {}, fallback: { mode: "auto", model_key: null, effort: null } },
      ),
      tool_settings: clone(conv.tool_settings ?? {}),
      revision: conv.revision ?? `rev-${revisionNo++}`,
    };
  }
  const chatOf = (id) => (chats[id] ??= {
    targets: {},
    orchestrate: { systems: {}, fallback: { mode: "auto", model_key: null, effort: null } },
    tool_settings: {},
    revision: `rev-${revisionNo++}`,
  });

  const effectiveTierValue = (flat, field, fallback = null) => {
    const tiers = flat?.tiers;
    if (!tiers || typeof tiers !== "object" || Array.isArray(tiers)) return flat?.[field] ?? fallback;
    if (Object.prototype.hasOwnProperty.call(tiers, "")) {
      const entry = tiers[""] && typeof tiers[""] === "object" ? tiers[""] : {};
      return entry[field] ?? fallback;
    }
    if (Object.keys(tiers).length === 0) return fallback;
    return flat?.[field] ?? fallback;
  };

  const capabilities = (id) => {
    const resolved = PROFILES[activeProfile];
    const flat = chatOf(id).tool_settings?.base?.orchestrate ?? {};
    const ownChain = [...resolved.orchestrate.models];
    const tiers = clone(resolved.orchestrate.tiers);
    const ownKeys = [...ownChain, ...Object.values(tiers).flat()];
    const ownCatalog = Object.fromEntries(
      ownKeys.filter((key) => MODELS[key]).map((key) => [key, MODELS[key]]),
    );
    const chosen = effectiveTierValue(flat, "model_key") ?? ownChain[0] ?? null;
    const values = { ...clone(flat) };
    if (values.model_key == null) delete values.model_key;
    if (values.effort == null) delete values.effort;
    if (!Object.prototype.hasOwnProperty.call(values, "tiers") && flat.tiers !== undefined) {
      values.tiers = clone(flat.tiers);
    }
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
                  scope: "tier",
                  label: "Model",
                  options: Object.entries(ownCatalog).map(([value, spec]) => ({
                    value,
                    label: spec.name,
                  })),
                  value: effectiveTierValue(flat, "model_key"),
                },
                {
                  name: "effort",
                  kind: "effort",
                  scope: "tier",
                  label: "Reasoning",
                  options: (EFFORTS[chosen] ?? []).map((value) => ({ value, label: value })),
                  value: effectiveTierValue(flat, "effort"),
                },
              ],
              values,
              model_chain: ownChain,
              chain: ownChain,
              tiers,
            },
          ],
        },
        reviewer: { tools: [] },
      },
    };
  };

  const payload = (id, agentKey) => {
    const conv = chatOf(id);
    const resolved = PROFILES[activeProfile];
    const chain = agentKey ? [...(resolved.agents[agentKey] ?? [])] : Object.keys(MODELS);
    const catalog = Object.fromEntries(
      chain.filter((key) => MODELS[key]).map((key) => [key, MODELS[key]]),
    );
    return {
      context_id: id,
      preferences: {
        targets: clone(conv.targets),
        orchestrate: clone(conv.orchestrate),
        tool_settings: clone(conv.tool_settings),
      },
      tool_settings: clone(conv.tool_settings),
      revision: conv.revision,
      system_key: "base",
      agent_key: agentKey ?? null,
      catalog: clone(catalog),
      exact_catalog: clone(MODELS),
      chain,
      model_efforts: clone(EFFORTS),
      capabilities: capabilities(id),
    };
  };

  return {
    calls,
    setProfile(name) {
      activeProfile = name;
    },
    async modelPreferences(id, systemKey, agentKey) {
      calls.gets.push([id, systemKey ?? null, agentKey ?? null]);
      return payload(id, agentKey);
    },
    async saveModelPreferences(id, body, scope) {
      calls.saves.push([id, clone(body), clone(scope ?? {})]);
      const conv = chatOf(id);
      conv.targets = clone(body.targets ?? {});
      conv.orchestrate = clone(body.orchestrate ?? conv.orchestrate);
      if (body.tool_settings) conv.tool_settings = clone(body.tool_settings);
      conv.revision = `rev-${++revisionNo}`;
      return payload(id, scope?.agentKey);
    },
  };
}

function setupMenu(api, { contextId = "c1", agentKey = "coder" } = {}) {
  const { document } = dom;
  document.body.replaceChildren();
  document.addEventListener = (type, listener) => {
    (document._listeners ??= {})[type] ??= [];
    document._listeners[type].push(listener);
  };
  document._listeners = {};
  const button = document.createElement("button");
  const currentNode = document.createElement("span");
  button.append(currentNode);
  const container = document.createElement("div");
  container.hidden = true;
  document.body.append(button, container);
  const store = createStore({
    contextId,
    systemKey: "base",
    agentKey,
    defaultSystem: null,
    systems: SYSTEMS,
  });
  const menu = createModelMenu({
    button,
    currentNode,
    container,
    store,
    api,
    debounceMs: 0,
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
  const chooseRadio = (name, value) => {
    const el = radio(name, value);
    assert.ok(el, `радио ${name}=${value}`);
    el.checked = true;
    el.value = value;
    fire(el, "change");
  };
  const isDropdown = (el) => el?.tagName === "BUTTON" && el.getAttribute("aria-haspopup") === "listbox";
  const listboxFor = (name) =>
    document.body.querySelectorAll(".modelMenu__listbox").find((node) => node.dataset.dropdownFor === name);
  const openDropdown = (name) => {
    const el = control(name);
    assert.ok(el, `контрол ${name}`);
    if (el.getAttribute("aria-expanded") !== "true") el.click();
    assert.ok(listboxFor(name), `listbox ${name} открылся`);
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
    const option = listboxFor(name)
      .findAll("modelMenu__option")
      .find((node) => String(node.dataset.value) === String(value));
    assert.ok(option, `пункт ${name}=${value}`);
    option.click();
  };
  const controlValue = (name) => {
    const el = control(name);
    if (!el) return undefined;
    return el.dataset.value ?? el.getAttribute("value") ?? el.value ?? "";
  };
  const open = async () => {
    await tick();
    button.click();
    await tick();
    assert.equal(container.hidden, false);
  };
  return { menu, button, currentNode, container, store, control, radio, chooseRadio, choose, controlValue, open };
}

test("новый чат: не тащит prefs прошлого чата в выбор агента и показывает Auto", async () => {
  const api = fakeApi({
    conversations: {
      // В старом чате ручной выбор у reviewer — его нельзя подставлять новому чату.
      c1: { targets: { base: { reviewer: { mode: "manual", model_key: "m-fast", effort: null } } } },
      c2: {},
    },
  });
  const ui = setupMenu(api, { contextId: "c1", agentKey: null });
  await ui.open();
  assert.equal(api.calls.gets.at(-1)[2], "coder", "первый чат грузит дефолтного агента");

  ui.store.set({ contextId: "c2" });
  await tick();
  const last = api.calls.gets.at(-1);
  assert.equal(last[0], "c2");
  assert.equal(last[2], "coder", "новый чат не берёт ручного агента из старых prefs");
  assert.equal(ui.currentNode.textContent, "Auto");
  assert.equal(ui.radio("target-mode", "auto").checked, true);
});

test("явный tiers={} при легаси flat — Auto, Exact пишет resolved tier, возврат Auto", async () => {
  const api = fakeApi({
    conversations: {
      c1: {
        tool_settings: {
          base: { orchestrate: { model_key: "m-orch", effort: "low", tiers: {} } },
        },
      },
    },
  });
  const ui = setupMenu(api);
  await ui.open();
  // Явная пустая карта tiers сильнее flat: попап показывает Auto, не Exact.
  assert.equal(ui.radio("orchestrate-model-mode", "auto").checked, true);
  assert.equal(ui.controlValue("orchestrate-model"), "");

  ui.choose("orchestrate-tier", "fast");
  await tick();
  assert.equal(ui.radio("orchestrate-model-mode", "auto").checked, true);
  assert.equal(ui.controlValue("orchestrate-model"), "");

  // Exact в области fast берёт первую модель resolved-цепочки профиля.
  ui.chooseRadio("orchestrate-model-mode", "manual");
  await tick();
  const saved = api.calls.saves.at(-1)[1].tool_settings.base.orchestrate;
  assert.equal(saved.tiers.fast.model_key, "m-orch-fast");
  assert.equal(saved.tiers.fast.effort, null);
  assert.equal(ui.controlValue("orchestrate-model"), "m-orch-fast");

  // Возврат в Auto области пишет явный {} и снова показывает Auto.
  ui.chooseRadio("orchestrate-model-mode", "auto");
  await tick();
  assert.deepEqual(api.calls.saves.at(-1)[1].tool_settings.base.orchestrate.tiers.fast, {});
  assert.equal(ui.radio("orchestrate-model-mode", "auto").checked, true);
  assert.equal(ui.controlValue("orchestrate-model"), "");
});

test("смена профиля: подпись и попап обновляются, Exact не теряется, возврат Auto", async () => {
  const api = fakeApi({
    conversations: {
      c1: { targets: { base: { coder: { mode: "manual", model_key: "m-fast", effort: "low" } } } },
    },
    profile: "p1",
  });
  const ui = setupMenu(api);
  await ui.open();
  assert.equal(ui.currentNode.textContent, "Fast · low");
  assert.equal(ui.radio("target-mode", "manual").checked, true);

  // Профиль сменил цепочку агента, но Exact-каталог по-прежнему содержит m-fast.
  api.setProfile("p2");
  fireProfileReady();
  await tick();
  const afterSwitch = api.calls.gets.at(-1);
  assert.equal(afterSwitch[0], "c1");
  assert.equal(ui.currentNode.textContent, "Fast · low", "сохранённый Exact не потерян");
  assert.equal(ui.radio("target-mode", "manual").checked, true);
  assert.equal(ui.controlValue("target-model"), "m-fast");

  // Auto→Exact инструмента берёт уже resolved-цепочку нового профиля.
  ui.chooseRadio("orchestrate-model-mode", "manual");
  await tick();
  const orch = api.calls.saves.at(-1)[1].tool_settings.base.orchestrate;
  assert.equal(orch.tiers[""].model_key, "m-alt");

  // Возврат пары в Auto снимает запись и показывает Auto.
  ui.chooseRadio("target-mode", "auto");
  await tick();
  const savedTargets = api.calls.saves.at(-1)[1].targets;
  assert.equal(savedTargets?.base?.coder, undefined);
  assert.equal(ui.currentNode.textContent, "Auto");
  assert.equal(ui.radio("target-mode", "auto").checked, true);
});
