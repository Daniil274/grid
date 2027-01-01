/**
 * Панель профилей моделей (web_chat/js/profiles): готовые и личные профили,
 * административные типы/цепочки/Orchestrate, контракт PUT и событие
 * grid:profile-ready. Минимальный DOM из fake_dom.mjs, сети нет — API
 * подменяется на месте.
 */

import { test } from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";

import { installFakeDom } from "./fake_dom.mjs";

installFakeDom();
const documentListeners = new Map();
document.addEventListener = (type, fn) => {
  if (!documentListeners.has(type)) documentListeners.set(type, []);
  documentListeners.get(type).push(fn);
};
document.removeEventListener = (type, fn) => {
  const list = documentListeners.get(type) ?? [];
  const index = list.indexOf(fn);
  if (index >= 0) list.splice(index, 1);
};
document.dispatchEvent = (event) => {
  for (const fn of [...(documentListeners.get(event.type) ?? [])]) fn(event);
  return true;
};
globalThis.location = { hash: "", pathname: "/", search: "", assign() {} };
globalThis.history = { replaceState() {} };

const { initProfiles } = await import("../apps/web_chat/js/profiles/index.js");
const { PlanDrawer } = await import("../apps/web_chat/js/accounts/plan.js");
const { api } = await import("../apps/web_chat/js/net/api.js");

const clone = (value) => JSON.parse(JSON.stringify(value));
const div = () => document.createElement("div");
const settle = () => new Promise((resolve) => setTimeout(resolve, 0));
const keysOf = (object) => Object.keys(object).sort();
const cardOf = (root, id) => root.findAll("profilesCard").find((card) => card.dataset.profileId === id);

function change(node, value) {
  if (value !== undefined) node.value = value;
  for (const fn of node.listeners.change ?? []) fn({ target: node });
}

function input(node, value) {
  node.value = value;
  for (const fn of node.listeners.input ?? []) fn({ target: node });
}

function fakeWindow() {
  const events = [];
  const listeners = new Map();
  return {
    events,
    listeners,
    confirmResult: true,
    CustomEvent: globalThis.CustomEvent,
    dispatchEvent(event) {
      events.push(event);
      for (const fn of listeners.get(event.type) ?? []) fn(event);
      return true;
    },
    addEventListener(type, fn) {
      if (!listeners.has(type)) listeners.set(type, []);
      listeners.get(type).push(fn);
    },
    confirm() {
      return this.confirmResult;
    },
  };
}

const MODELS = {
  "oc/fast": { name: "Go Fast", provider: "opencode" },
  "oc/deep": { name: "Go Deep", provider: "opencode" },
  "gpt/plus": { name: "GPT Plus", provider: "chatgpt" },
  "or/claude": { name: "Claude", provider: "openrouter" },
  "or/gemini": { name: "Gemini", provider: "openrouter" },
};

const PROVIDERS = {
  opencode: { name: "OpenCode Go", connected: true, kind: "opencode-go" },
  chatgpt: { name: "ChatGPT", connected: false, kind: "chatgpt" },
  openrouter: { name: "OpenRouter", connected: true, kind: "openrouter" },
};

const TYPES = { fast: "Fast", strong: "Strong", review: "Review" };

const PROFILES = {
  "opencode-go": { name: "OpenCode Go", providers: ["opencode"], types: { fast: ["oc/fast"], strong: ["oc/deep"] } },
  chatgpt: { name: "ChatGPT", providers: ["chatgpt"], types: { fast: ["gpt/plus"], strong: ["gpt/plus"] } },
  openrouter: {
    name: "OpenRouter",
    providers: ["openrouter"],
    types: { fast: ["or/claude"], strong: ["or/gemini"], review: ["or/claude", "or/gemini"] },
  },
};

const PERSONAL = {
  custom: { name: "Custom", providers: ["opencode", "openrouter"], types: { fast: ["oc/fast", "or/claude"], strong: ["or/claude"] } },
};

const ORCHESTRATE = { default: "fast", tiers: { fast: "fast", strong: "strong", review: "review" } };

const PLAN = {
  label: "Bring your own key",
  limits: { usd_per_day: 3, usd_per_month: null },
  spent: { day_usd: 0.1, month_usd: 1.0 },
  vault_enabled: true,
  credentials: [
    { kind: "openrouter", label: "OpenRouter", connected: true, hint: "…mnop", status: "ok" },
    { kind: "openai", label: "OpenAI API", connected: false },
    { kind: "chatgpt", label: "ChatGPT subscription", connected: false },
  ],
};

function makeServer({
  admin = false,
  personal = PERSONAL,
  profiles = PROFILES,
  providers = PROVIDERS,
  models = MODELS,
  personalActiveSupported = true,
} = {}) {
  const state = {
    admin,
    personal_active_supported: personalActiveSupported,
    types: clone(TYPES),
    profiles: clone(profiles),
    personal: clone(personal),
    active: Object.keys(personal)[0] ?? Object.keys(profiles)[0] ?? "",
    models: clone(models),
    providers: clone(providers),
    orchestrate: clone(ORCHESTRATE),
  };
  const calls = { gets: 0, puts: [] };
  return {
    state,
    calls,
    api: {
      get: async () => {
        calls.gets += 1;
        return clone(state);
      },
      put: async (payload) => {
        calls.puts.push(clone(payload));
        const keys = keysOf(payload);
        const isActiveOnly = keys.length === 1 && keys[0] === "active";
        const isAdminPut = keys.includes("types") || keys.includes("profiles") || keys.includes("orchestrate");
        const withConnections = !isAdminPut && (keys.includes("providers") || keys.includes("models"));
        const allowed = isActiveOnly
          ? ["active"]
          : isAdminPut
            ? ["orchestrate", "profiles", "types"]
            : withConnections
              ? ["models", "personal", "providers"]
              : ["personal"];
        assert.deepEqual(keys, allowed, "PUT carries only the contract fields for this role");
        if (isActiveOnly) {
          state.active = payload.active;
        } else if (isAdminPut) {
          assert.equal(admin, true, "admin sections require an administrator");
          state.types = clone(payload.types);
          state.profiles = clone(payload.profiles);
          state.orchestrate = clone(payload.orchestrate);
        } else {
          state.personal = clone(payload.personal);
          if (withConnections) {
            for (const [pid, spec] of Object.entries(payload.providers ?? {})) {
              state.providers[pid] = {
                name: spec.name || pid,
                base_url: spec.base_url,
                kind: spec.kind || "custom",
                connected: false,
                personal: true,
                personal_key_allowed: true,
                credential_kind: "gateway",
                personal_models: Object.fromEntries(
                  Object.entries(payload.models ?? {}).filter(([, model]) => model.provider === pid),
                ),
              };
            }
            state.models = { ...state.models, ...clone(payload.models ?? {}) };
          }
        }
        return clone(state);
      },
    },
  };
}

function makePlanApi() {
  const planCalls = { plan: 0, stored: [] };
  let plan = clone(PLAN);
  return {
    planCalls,
    setPlan: (next) => {
      plan = clone(next);
    },
    api: {
      plan: async () => {
        planCalls.plan += 1;
        return clone(plan);
      },
      storeKey: async (kind, secret) => {
        planCalls.stored.push([kind, secret]);
        const entry = plan.credentials.find((item) => item.kind === kind);
        if (entry) {
          entry.connected = true;
          entry.hint = "…secret";
          entry.status = "ok";
        }
        return { kind, connected: true, hint: "…secret" };
      },
      removeCredential: async (kind) => ({ kind, connected: false }),
      connectChatGPT: async () => ({ url: "https://auth.openai.com/oauth" }),
    },
  };
}

test("a user sees ready profiles, personal Custom and live connection state; no admin editors", async () => {
  documentListeners.clear();
  const server = makeServer({ admin: false });
  const plan = makePlanApi();
  const root = div();
  const win = fakeWindow();
  const controller = initProfiles({ root, api: server.api, planApi: plan.api, hostWindow: win });
  await controller.ready;

  const text = root.textContent;
  assert.match(text, /OpenCode Go/);
  assert.match(text, /ChatGPT/);
  assert.match(text, /OpenRouter/);
  assert.match(text, /Custom/);
  assert.match(text, /Active profile/);
  assert.match(text, /connected/);
  assert.match(text, /not connected/);
  assert.equal(root.findAll("profiles__section--types").length, 0, "no admin type editor for a user");
  assert.equal(root.findAll("profiles__section--orchestrate").length, 0, "no admin Orchestrate editor for a user");
  assert.equal(root.find("profilesSaveAdmin"), null);
  assert.ok(root.find("profilesSaveUser"));
  assert.equal(root.find("profiles__activeSelect").value, "custom");

  assert.equal(win.events.length, 1);
  assert.equal(win.events[0].type, "grid:profile-ready");
  assert.equal(win.events[0].detail.active, "custom");
  assert.ok(win.events[0].detail.profiles["opencode-go"]);

  const css = readFileSync(new URL("../apps/web_chat/profiles.css", import.meta.url), "utf8");
  assert.match(css, /\.profilesCard/);
  assert.match(css, /@media \(max-width: 720px\)/);
});

test("choosing a ready profile saves only {active} and announces readiness", async () => {
  documentListeners.clear();
  const server = makeServer({ admin: false });
  const root = div();
  const win = fakeWindow();
  const controller = initProfiles({ root, api: server.api, planApi: makePlanApi().api, hostWindow: win });
  await controller.ready;
  win.events.length = 0;

  change(root.find("profiles__activeSelect"), "openrouter");
  await settle();
  await settle();

  assert.equal(server.calls.puts.length, 1);
  assert.deepEqual(keysOf(server.calls.puts[0]), ["active"]);
  assert.equal(server.calls.puts[0].active, "openrouter");
  assert.equal("personal" in server.calls.puts[0], false, "Use never saves personal drafts");
  assert.equal(win.events.at(-1).type, "grid:profile-ready");
  assert.equal(win.events.at(-1).detail.active, "openrouter");
  assert.equal(root.find("profiles__activeSelect").value, "openrouter");
  assert.equal(controller.isDirty("user"), false);
});

test("a personal mixed profile spans several providers and uses one model in fast and strong in order", async () => {
  documentListeners.clear();
  const server = makeServer({ admin: false, personal: {} });
  const root = div();
  const win = fakeWindow();
  const controller = initProfiles({ root, api: server.api, planApi: makePlanApi().api, hostWindow: win });
  await controller.ready;

  root.find("profilesCreateCustom").click();
  await settle();
  assert.ok(cardOf(root, "custom"), "Create Custom makes the personal Custom profile");

  const nameInput = root.find("profilesNewProfile__name");
  nameInput.value = "Studio Mix";
  root.find("profilesCreateNamed").click();
  await settle();
  assert.ok(cardOf(root, "studio-mix"), "a named mixed profile is created");

  for (const providerId of ["opencode", "openrouter"]) {
    const card = cardOf(root, "studio-mix");
    const check = card.findAll("profilesProviderCheck__input").find((node) => node.dataset.provider === providerId);
    check.checked = true;
    change(check);
    await settle();
  }

  const addToType = async (typeId, modelKey) => {
    const block = cardOf(root, "studio-mix").findAll("profilesChainBlock").find((node) => node.dataset.typeId === typeId);
    const select = block.find("profilesChain__addSelect");
    assert.equal(block.find("profilesChain__addButton"), null, "no separate Add button for a model");
    change(select, modelKey);
    await settle();
  };

  // Одна и та же модель входит и в fast, и в strong: жёсткой эксклюзивности нет.
  await addToType("fast", "or/claude");
  await addToType("strong", "or/claude");
  await addToType("fast", "oc/fast");

  let fastBlock = cardOf(root, "studio-mix").findAll("profilesChainBlock").find((node) => node.dataset.typeId === "fast");
  let items = fastBlock.findAll("profilesChain__item");
  assert.deepEqual(items.map((item) => item.dataset.modelKey), ["or/claude", "oc/fast"]);

  // Порядок цепочки меняется кнопкой вверх.
  items[1].findAll("profilesChain__move")[0].click();
  await settle();
  fastBlock = cardOf(root, "studio-mix").findAll("profilesChainBlock").find((node) => node.dataset.typeId === "fast");
  assert.deepEqual(fastBlock.findAll("profilesChain__item").map((item) => item.dataset.modelKey), ["oc/fast", "or/claude"]);

  cardOf(root, "studio-mix").find("profilesCard__name");
  root.find("profilesSaveUser").click();
  await settle();
  await settle();

  const payload = server.calls.puts.at(-1);
  assert.deepEqual(keysOf(payload), ["personal"]);
  assert.equal("active" in payload, false, "saving personal profiles never changes the active choice");
  assert.deepEqual(payload.personal.custom.providers, []);
  assert.deepEqual(payload.personal["studio-mix"].providers.sort(), ["opencode", "openrouter"]);
  assert.deepEqual(payload.personal["studio-mix"].types.fast, ["oc/fast", "or/claude"]);
  assert.deepEqual(payload.personal["studio-mix"].types.strong, ["or/claude"]);
  assert.equal(win.events.at(-1).type, "grid:profile-ready");
});

test("an admin edits arbitrary types, chains in built-in profiles and Orchestrate tiers", async () => {
  documentListeners.clear();
  const server = makeServer({ admin: true });
  const root = div();
  const win = fakeWindow();
  const controller = initProfiles({ root, api: server.api, planApi: makePlanApi().api, hostWindow: win });
  await controller.ready;

  assert.equal(controller.state.section, "active", "More is the default section");
  controller.showSection("types");
  await settle();
  assert.ok(root.find("profiles__section--types"));

  // Произвольный новый тип.
  root.find("profilesNewType__id").value = "creative";
  root.find("profilesNewType__label").value = "Creative Work";
  root.find("profilesNewType__add").click();
  await settle();
  const typeRow = root.findAll("profilesTypeRow").find((row) => row.dataset.typeId === "creative");
  assert.ok(typeRow, "arbitrary type added");
  input(typeRow.find("profilesTypeRow__label"), "Creative");

  controller.showSection("profiles");
  controller.selectProfileTab("chatgpt");
  await settle();
  assert.ok(cardOf(root, "chatgpt").find("profilesCard__name"), "built-in profile is editable for admin");

  // Цепочка этого типа в встроенном профиле ChatGPT.
  const chatgptCard = cardOf(root, "chatgpt");
  const creativeBlock = chatgptCard.findAll("profilesChainBlock").find((node) => node.dataset.typeId === "creative");
  assert.ok(creativeBlock, "built-in profile gets a chain for the new type");
  change(creativeBlock.find("profilesChain__addSelect"), "gpt/plus");
  await settle();

  controller.showSection("orchestrate");
  await settle();
  assert.ok(root.find("profiles__section--orchestrate"));

  // Динамические tiers Orchestrate → тип, включая тип с той же моделью.
  const defaultSelect = root.find("profilesOrchestrate__default");
  change(defaultSelect, "creative");
  await settle();

  const addTier = async (tierId, typeId) => {
    root.find("profilesNewTier__id").value = tierId;
    change(root.find("profilesNewTier__type"), typeId);
    root.find("profilesNewTier__add").click();
    await settle();
  };
  await addTier("fast-tier", "fast");
  await addTier("creative-tier", "creative");
  assert.ok(root.findAll("profilesTierRow").some((row) => row.dataset.tierId === "creative-tier"));
  assert.ok(root.findAll("profilesTierRow").some((row) => row.dataset.tierId === "fast-tier"));

  // Второй tier на тот же тип допустим — никаких жёстких рангов.
  await addTier("premium", "creative");
  assert.equal(root.findAll("profilesTierRow").length, 6);

  // Удаление tier.
  const premiumRow = root.findAll("profilesTierRow").find((row) => row.dataset.tierId === "premium");
  premiumRow.find("profilesTierRow__remove").click();
  await settle();
  assert.equal(root.findAll("profilesTierRow").some((row) => row.dataset.tierId === "premium"), false);

  root.find("profilesSaveAdmin").click();
  await settle();
  await settle();

  const payload = server.calls.puts.at(-1);
  assert.deepEqual(keysOf(payload), ["orchestrate", "profiles", "types"]);
  assert.equal(payload.types.creative, "Creative");
  assert.deepEqual(payload.profiles.chatgpt.types.creative, ["gpt/plus"]);
  assert.deepEqual(payload.profiles.chatgpt.types.fast, ["gpt/plus"]);
  assert.deepEqual(payload.profiles.chatgpt.types.strong, ["gpt/plus"]);
  assert.equal(payload.orchestrate.default, "creative");
  assert.equal(payload.orchestrate.tiers["fast-tier"], "fast");
  assert.equal(payload.orchestrate.tiers["creative-tier"], "creative");
  assert.equal("personal" in payload, false);
  assert.equal("active" in payload, false);
  assert.equal(win.events.at(-1).type, "grid:profile-ready");
  assert.equal(win.events.at(-1).detail.admin, true);
});

test("choosing models immediately appends them in order without losing other chains or sections", async () => {
  documentListeners.clear();
  const server = makeServer({ admin: true });
  const root = div();
  const win = fakeWindow();
  const controller = initProfiles({ root, api: server.api, planApi: makePlanApi().api, hostWindow: win });
  await controller.ready;
  const putsBefore = server.calls.puts.length;

  controller.showSection("profiles");
  controller.selectProfileTab("openrouter");
  await settle();
  assert.ok(root.find("profiles__section--builtin"));

  // Подключаем второй провайдер, чтобы в каталоге профиля было несколько моделей.
  const opencodeCheck = cardOf(root, "openrouter")
    .findAll("profilesProviderCheck__input")
    .find((node) => node.dataset.provider === "opencode");
  assert.ok(opencodeCheck, "provider checkbox is present");
  opencodeCheck.checked = true;
  change(opencodeCheck);
  await settle();

  const blockOf = (typeId) => cardOf(root, "openrouter")
    .findAll("profilesChainBlock")
    .find((node) => node.dataset.typeId === typeId);
  const chainOf = (typeId) => blockOf(typeId)
    .findAll("profilesChain__item")
    .map((item) => item.dataset.modelKey);

  assert.deepEqual(chainOf("fast"), ["or/claude"]);
  assert.deepEqual(chainOf("strong"), ["or/gemini"]);
  assert.deepEqual(chainOf("review"), ["or/claude", "or/gemini"]);
  assert.equal(blockOf("fast").find("profilesChain__addButton"), null, "no Add button for models");

  // Несколько последовательных выборов: каждый сразу попадает в черновик в конец цепочки.
  for (const modelKey of ["or/gemini", "oc/fast", "oc/deep"]) {
    change(blockOf("fast").find("profilesChain__addSelect"), modelKey);
    await settle();
  }

  assert.deepEqual(chainOf("fast"), ["or/claude", "or/gemini", "oc/fast", "oc/deep"]);
  assert.deepEqual(chainOf("strong"), ["or/gemini"], "other chain is untouched");
  assert.deepEqual(chainOf("review"), ["or/claude", "or/gemini"], "other chains are untouched");
  assert.equal(server.calls.puts.length, putsBefore, "selection only edits the draft, Save stays explicit");
  assert.equal(controller.isDirty("admin"), true);

  // Переключение секций не теряет накопленный черновик.
  controller.showSection("orchestrate");
  await settle();
  assert.equal(root.find("profilesOrchestrate__default").value, "fast");
  controller.showSection("profiles");
  controller.selectProfileTab("openrouter");
  await settle();
  assert.deepEqual(chainOf("fast"), ["or/claude", "or/gemini", "oc/fast", "oc/deep"]);
  assert.equal(
    cardOf(root, "openrouter").findAll("profilesProviderCheck__input")
      .find((node) => node.dataset.provider === "opencode").checked,
    true,
    "provider selection survives chain additions",
  );
  controller.selectProfileTab("opencode-go");
  await settle();
  assert.deepEqual(
    cardOf(root, "opencode-go").findAll("profilesChainBlock")
      .find((node) => node.dataset.typeId === "fast")
      .findAll("profilesChain__item")
      .map((item) => item.dataset.modelKey),
    ["oc/fast"],
    "other profile draft is untouched",
  );

  // Явное сохранение отправляет все разделы вместе.
  root.find("profilesSaveAdmin").click();
  await settle();
  await settle();
  const payload = server.calls.puts.at(-1);
  assert.deepEqual(keysOf(payload), ["orchestrate", "profiles", "types"]);
  assert.deepEqual(payload.profiles.openrouter.types.fast, ["or/claude", "or/gemini", "oc/fast", "oc/deep"]);
  assert.deepEqual(payload.profiles.openrouter.types.strong, ["or/gemini"]);
  assert.deepEqual(payload.profiles.openrouter.types.review, ["or/claude", "or/gemini"]);
  assert.deepEqual(payload.profiles.openrouter.providers.sort(), ["opencode", "openrouter"]);
  assert.deepEqual(payload.profiles["opencode-go"].types.fast, ["oc/fast"]);
  assert.deepEqual(payload.types, TYPES);
  assert.deepEqual(payload.orchestrate, ORCHESTRATE);
});

test("existing key management is integrated without test generation or demo gifts", async () => {
  documentListeners.clear();
  const server = makeServer({ admin: false });
  const plan = makePlanApi();
  const assigned = [];
  globalThis.location.assign = (url) => assigned.push(url);
  api.storeKey = async (kind, secret) => plan.api.storeKey(kind, secret);
  api.removeCredential = plan.api.removeCredential;
  api.connectChatGPT = plan.api.connectChatGPT;

  const root = div();
  const win = fakeWindow();
  const controller = initProfiles({ root, api: server.api, planApi: plan.api, hostWindow: win });
  await controller.ready;

  assert.match(root.textContent, /OpenAI API/);
  assert.match(root.textContent, /ChatGPT subscription/);
  assert.ok(root.textContent.includes("no test generation"));
  assert.doesNotMatch(root.textContent, /\bgifts?\b|\bdemo\b/i);

  const buttons = root.querySelectorAll("button");
  assert.equal(buttons.some((button) => /generate|test generation|try it/i.test(button.textContent)), false);

  const getsBefore = server.calls.gets;
  const openaiField = root.findAll("field").find((field) => field.textContent.includes("OpenAI API"));
  const secretInput = openaiField.querySelector("input");
  secretInput.value = "  sk-test-key-123 ";
  openaiField.querySelectorAll("button").find((button) => button.textContent === "Check and save").click();
  await settle();
  await settle();

  assert.deepEqual(plan.planCalls.stored, [["openai", "sk-test-key-123"]]);
  assert.ok(server.calls.gets > getsBefore, "profiles refresh connection state after a key is saved");
  assert.doesNotMatch(root.textContent, /sk-test-key-123/, "the secret is never shown again");
  assert.match(root.textContent, /OpenAI API key saved/);

  const signIn = root.querySelectorAll("button").find((button) => button.textContent === "Sign in with ChatGPT");
  assert.ok(signIn, "the existing ChatGPT authorization is reused");
  signIn.click();
  await settle();
  assert.deepEqual(assigned, ["https://auth.openai.com/oauth"]);
});

test("the Keys & billing drawer links to the profiles panel and its projection shows keys", async () => {
  documentListeners.clear();
  const drawer = div();
  const backdrop = div();
  const closeButton = div();
  const body = div();
  const status = div();
  const openButton = Object.assign(div(), { hidden: true });
  api.plan = async () => PLAN;

  const planDrawer = new PlanDrawer({ drawer, backdrop, closeButton, body, status, openButton });
  await planDrawer.open();
  const link = body.querySelectorAll("button").find((button) => button.textContent === "Models & profiles");
  assert.ok(link, "the plan drawer exposes profiles");
  assert.ok(body.textContent.includes("OpenAI API"), "keys stay managed by the existing drawer code");

  const root = div();
  const planApi = makePlanApi();
  const controller = initProfiles({
    root,
    drawer,
    backdrop,
    closeButton,
    status,
    api: makeServer().api,
    planApi: planApi.api,
    autoLoad: false,
  });
  document.dispatchEvent(new CustomEvent("grid:open-profiles"));
  await settle();
  assert.ok(drawer.classList.contains("is-open"), "the plan drawer link opens the profiles drawer");
  assert.ok(root.textContent.includes("Keys & account authorization"));
  controller.close();
  assert.equal(drawer.classList.contains("is-open"), false);
});

test("real contract with built-in custom: personal Custom avoids the id clash and takes personal connections", async () => {
  documentListeners.clear();
  const profiles = {
    ...PROFILES,
    custom: { name: "Custom (current config)", providers: [], types: {} },
  };
  const providers = {
    opencode: { ...PROVIDERS.opencode, connected: false },
    chatgpt: { ...PROVIDERS.chatgpt, connected: false },
    openrouter: { ...PROVIDERS.openrouter, connected: false },
    mine: { name: "My endpoint", connected: false, kind: "custom" },
  };
  const server = makeServer({ admin: false, personal: {}, profiles, providers });
  const plan = makePlanApi();
  globalThis.location.assign = () => {};
  api.storeKey = async (kind, secret) => plan.api.storeKey(kind, secret);
  api.removeCredential = plan.api.removeCredential;
  api.connectChatGPT = plan.api.connectChatGPT;

  const root = div();
  const win = fakeWindow();
  const controller = initProfiles({ root, api: server.api, planApi: plan.api, hostWindow: win });
  await controller.ready;

  const activeSelect = root.find("profiles__activeSelect");
  assert.ok(
    activeSelect.textContent.includes("Custom (current config)"),
    "the server's default built-in custom stays available in the active choice",
  );
  assert.ok(controller.state.draft.profiles.custom, "built-in custom remains in the snapshot draft");

  root.find("profilesCreateCustom").click();
  await settle();
  const personalCustom = root.findAll("profilesCard").find(
    (card) => card.dataset.profileId === "custom-2" && card.dataset.scope === "personal",
  );
  assert.ok(personalCustom, "personal Custom gets an id beside the built-in custom");
  assert.ok(controller.state.draft.profiles.custom, "the built-in custom stays separate");
  assert.deepEqual(cardOf(root, "custom-2").dataset.scope, "personal");

  const text = personalCustom.textContent;
  assert.match(text, /Personal connections/);
  assert.match(text, /open endpoint|own endpoint|personal keys are supported only/i);
  assert.match(root.textContent, /own endpoint configured by the server: personal keys are not supported for it/);
  assert.equal(
    root.findAll("button").some((button) => /generate|try it/i.test(button.textContent)),
    false,
    "connecting a key never generates a test answer",
  );

  const getsBefore = server.calls.gets;
  const openaiField = personalCustom.findAll("field").find((field) => field.textContent.includes("OpenAI API"));
  assert.ok(openaiField, "a personal key can be entered in Custom");
  const secretInput = openaiField.querySelector("input");
  secretInput.value = "sk-custom-key-123";
  openaiField.querySelectorAll("button").find((button) => button.textContent === "Check and save").click();
  await settle();
  await settle();

  assert.deepEqual(plan.planCalls.stored, [["openai", "sk-custom-key-123"]]);
  assert.ok(server.calls.gets > getsBefore, "connection state refreshes after the key is saved");
  assert.match(root.textContent, /OpenAI API key saved/);
  assert.equal(win.events.length, 0, "an empty Custom still is not a working choice");
});

test("a snapshot without a working choice does not announce profile-ready before a choice and connection", async () => {
  documentListeners.clear();
  const profiles = {
    ...PROFILES,
    custom: { name: "Custom (current config)", providers: [], types: {} },
  };
  const providers = {
    opencode: { ...PROVIDERS.opencode, connected: false },
    chatgpt: { ...PROVIDERS.chatgpt, connected: false },
    openrouter: { ...PROVIDERS.openrouter, connected: false },
  };
  const server = makeServer({ admin: false, personal: {}, profiles, providers });
  const root = div();
  const win = fakeWindow();
  const controller = initProfiles({ root, api: server.api, planApi: makePlanApi().api, hostWindow: win });
  await controller.ready;

  assert.equal(controller.isReady(), false);
  assert.equal(win.events.length, 0, "no premature tour before a working choice");

  // Подключение появилось, теперь выбор готового профиля даёт рабочий выбор.
  server.state.providers.openrouter.connected = true;
  change(root.find("profiles__activeSelect"), "openrouter");
  await settle();
  await settle();

  assert.equal(controller.isReady(), true);
  assert.equal(win.events.at(-1).type, "grid:profile-ready");
  assert.equal(win.events.at(-1).detail.active, "openrouter");
});

test("a user adds a named personal provider to an admin-allowed endpoint and a model", async () => {
  documentListeners.clear();
  const providers = {
    ...PROVIDERS,
    gateway: {
      name: "Gateway",
      connected: false,
      kind: "custom",
      base_url: "https://gateway.example/v1",
      personal: false,
      personal_key_allowed: true,
      credential_kind: "gateway",
    },
  };
  const personal = {
    custom: { name: "Custom", providers: [], types: { fast: [] } },
  };
  const server = makeServer({ admin: false, personal, providers });
  const plan = makePlanApi();
  plan.setPlan({
    ...PLAN,
    credentials: [
      ...PLAN.credentials,
      { kind: "gateway", label: "Gateway", connected: false },
    ],
  });
  const root = div();
  const controller = initProfiles({ root, api: server.api, planApi: plan.api });
  await controller.ready;

  const endpoint = root.find("profilesCustom__endpoint");
  assert.ok(endpoint, "allowed endpoint selector is shown in a personal Custom profile");
  endpoint.value = "gateway";
  root.find("profilesCustom__name").value = "My Gateway";
  root.find("profilesCustom__model").value = "meta/llama-3";
  root.find("profilesCustom__add").click();
  await settle();

  // New model is offered in the chain editor right away.
  const addSelect = root.findAll("profilesChain__addSelect")[0];
  assert.ok(addSelect, "chain editor is present");
  assert.ok(
    root.textContent.includes("My Gateway"),
    "the new personal provider appears in the profile providers",
  );
  root.find("profilesSaveUser").click();
  await settle();
  await settle();

  const payload = server.calls.puts.at(-1);
  const provider = payload.providers["my-gateway"];
  assert.equal(provider.base_url, "https://gateway.example/v1");
  assert.equal(provider.endpoint, undefined, "no client endpoint reference leaks into storage");
  assert.equal("api_key" in provider, false, "no secret in the profile payload");
  assert.deepEqual(Object.keys(payload.models), ["my-gateway-meta-llama-3"]);
  assert.equal(payload.models["my-gateway-meta-llama-3"].provider, "my-gateway");
  assert.deepEqual(payload.personal.custom.providers, ["my-gateway"]);
  assert.ok(plan.api);
});

test("an old server without personal_active_supported blocks an admin from changing the global active profile", async () => {
  documentListeners.clear();
  const oldServer = makeServer({ admin: true, personalActiveSupported: false });
  const root = div();
  const controller = initProfiles({
    root,
    api: oldServer.api,
    planApi: makePlanApi().api,
    hostWindow: fakeWindow(),
  });
  await controller.ready;

  const result = await controller.setActive("opencode-go");
  await settle();
  assert.equal(result, null);
  assert.equal(oldServer.calls.puts.length, 0, "no request that could change the global choice is sent");
  assert.match(controller.state.status, /Restart the server/i);
  assert.equal(controller.state.draft.active, "custom");

  const newServer = makeServer({ admin: true });
  const root2 = div();
  const controller2 = initProfiles({
    root: root2,
    api: newServer.api,
    planApi: makePlanApi().api,
    hostWindow: fakeWindow(),
  });
  await controller2.ready;
  await controller2.setActive("opencode-go");
  assert.deepEqual(keysOf(newServer.calls.puts.at(-1)), ["active"]);
  assert.equal(newServer.state.active, "opencode-go");
});

test("a 400 on the active choice keeps personal drafts and restores the last active profile", async () => {
  documentListeners.clear();
  const server = makeServer({ admin: false });
  const originalPut = server.api.put;
  server.api.put = async (payload) => {
    if ("active" in payload) {
      const error = new Error("Unknown profile");
      error.status = 400;
      throw error;
    }
    return originalPut(payload);
  };
  const root = div();
  const controller = initProfiles({
    root,
    api: server.api,
    planApi: makePlanApi().api,
    hostWindow: fakeWindow(),
  });
  await controller.ready;
  controller.createPersonal("named", "Keep Me");
  await settle();

  const result = await controller.setActive("openrouter");
  await settle();
  assert.equal(result, null);
  assert.match(controller.state.status, /Unknown profile/);
  assert.doesNotMatch(controller.state.status, /Saved/);
  assert.equal(controller.state.draft.active, "custom", "failed active choice rolls back");
  assert.ok(controller.state.draft.personal["keep-me"], "personal draft survives the failed active save");
  assert.equal(controller.isDirty("user"), true);
  assert.equal("keep-me" in server.state.personal, false);
});

test("a delayed active PUT is serialized with the next choice and does not overwrite newer drafts", async () => {
  documentListeners.clear();
  const server = makeServer({ admin: false });
  const originalPut = server.api.put;
  let release;
  const gate = new Promise((resolve) => { release = resolve; });
  let delayed = false;
  server.api.put = async (payload) => {
    if (payload.active === "openrouter" && !delayed) {
      delayed = true;
      await gate;
    }
    return originalPut(payload);
  };
  const root = div();
  const controller = initProfiles({
    root,
    api: server.api,
    planApi: makePlanApi().api,
    hostWindow: fakeWindow(),
  });
  await controller.ready;

  const first = controller.setActive("openrouter");
  controller.createPersonal("named", "During Save");
  const second = controller.setActive("chatgpt");
  release();
  await Promise.all([first, second]);
  await settle();

  assert.deepEqual(
    server.calls.puts.map((payload) => payload.active),
    ["openrouter", "chatgpt"],
    "active saves reach the server in click order with the latest choice last",
  );
  assert.equal(server.state.active, "chatgpt");
  assert.equal(controller.state.draft.active, "chatgpt");
  assert.equal(controller.state.snapshot.active, "chatgpt");
  assert.ok(controller.state.draft.personal["during-save"], "personal edits during active save are kept");
  assert.equal(controller.isDirty("user"), true);
  assert.equal("during-save" in server.state.personal, false);
});

test("a save that the server does not confirm by GET is never reported as Saved", async () => {
  documentListeners.clear();
  const server = makeServer({ admin: false });
  const originalPut = server.api.put;
  server.api.put = async (payload) => {
    const response = await originalPut(payload);
    server.state.personal = clone(PERSONAL);
    return response;
  };
  const root = div();
  const controller = initProfiles({
    root,
    api: server.api,
    planApi: makePlanApi().api,
    hostWindow: fakeWindow(),
  });
  await controller.ready;
  controller.createPersonal("named", "Lost Draft");
  await settle();

  const saved = await controller.saveUser();
  assert.equal(saved, null);
  assert.match(controller.state.status, /did not confirm/i);
  assert.doesNotMatch(controller.state.status, /^Saved/);
  assert.equal(controller.state.tone, "error");
  assert.ok(controller.state.draft.personal["lost-draft"], "the draft stays in the editor");
  assert.equal(controller.isDirty("user"), true);
});

test("admin and personal drafts survive saving the other section", async () => {
  documentListeners.clear();
  const server = makeServer({ admin: true });
  const root = div();
  const controller = initProfiles({
    root,
    api: server.api,
    planApi: makePlanApi().api,
    hostWindow: fakeWindow(),
  });
  await controller.ready;
  controller.createPersonal("named", "Draft Only");
  controller.addType("newtype", "New");
  assert.equal(controller.isDirty("user"), true);
  assert.equal(controller.isDirty("admin"), true);

  await controller.saveAdmin();
  assert.deepEqual(keysOf(server.calls.puts.at(-1)), ["orchestrate", "profiles", "types"]);
  assert.equal(controller.isDirty("admin"), false);
  assert.equal(controller.isDirty("user"), true);
  assert.ok(controller.state.draft.personal["draft-only"]);
  assert.equal("draft-only" in server.state.personal, false);

  controller.renameType("newtype", "Renamed");
  assert.equal(controller.isDirty("admin"), true);
  await controller.saveUser();
  assert.deepEqual(keysOf(server.calls.puts.at(-1)), ["personal"]);
  assert.equal(controller.isDirty("user"), false);
  assert.equal(controller.isDirty("admin"), true);
  assert.equal(controller.state.draft.types.newtype, "Renamed");
  assert.ok(server.state.personal["draft-only"]);
});

test("section, profileTab and discard work per independent draft", async () => {
  documentListeners.clear();
  const server = makeServer({ admin: true });
  const root = div();
  const controller = initProfiles({
    root,
    api: server.api,
    planApi: makePlanApi().api,
    hostWindow: fakeWindow(),
  });
  await controller.ready;

  assert.equal(controller.state.section, "active");
  assert.equal(controller.state.profileTab, "");
  assert.equal(controller.showSection("profiles"), true);
  assert.equal(controller.state.section, "profiles");
  assert.equal(controller.selectProfileTab("chatgpt"), "chatgpt");
  assert.equal(controller.state.profileTab, "chatgpt");
  assert.equal(
    root.findAll("profilesCard").filter((card) => card.dataset.scope === "profiles").length,
    1,
    "only the selected built-in profile tab is rendered",
  );
  assert.ok(cardOf(root, "chatgpt"));

  controller.addType("temp", "Temp");
  controller.createPersonal("named", "Temp Personal");
  assert.equal(controller.isDirty("admin"), true);
  assert.equal(controller.isDirty("user"), true);
  assert.equal(controller.discard("admin"), true);
  assert.equal(controller.isDirty("admin"), false);
  assert.equal(controller.isDirty("user"), true);
  assert.equal(controller.state.draft.types.temp, undefined);
  assert.ok(controller.state.draft.personal["temp-personal"]);
  controller.addType("temp", "Temp");
  assert.equal(controller.discard("user"), true);
  assert.equal(controller.isDirty("user"), false);
  assert.equal(controller.isDirty("admin"), true);
  assert.equal(controller.state.draft.personal["temp-personal"], undefined);
  assert.equal(controller.state.draft.types.temp, "Temp");
});

test("closing and unloading are guarded while a draft is dirty", async () => {
  documentListeners.clear();
  const server = makeServer({ admin: false });
  const drawer = div();
  drawer.classList.add("is-open");
  const win = fakeWindow();
  const root = div();
  const controller = initProfiles({
    root,
    drawer,
    api: server.api,
    planApi: makePlanApi().api,
    hostWindow: win,
  });
  await controller.ready;
  controller.createPersonal("named", "Dirty");
  assert.equal(controller.isDirty("user"), true);

  win.confirmResult = false;
  assert.equal(controller.close(), false);
  assert.equal(drawer.classList.contains("is-open"), true, "the panel stays open when closing is declined");
  win.confirmResult = true;
  assert.equal(controller.close(), true);
  assert.equal(drawer.classList.contains("is-open"), false);

  const beforeUnload = win.listeners.get("beforeunload")?.[0];
  assert.ok(beforeUnload, "beforeunload handler is registered");
  let prevented = false;
  const event = { preventDefault() { prevented = true; }, returnValue: null };
  assert.equal(beforeUnload(event), "");
  assert.equal(prevented, true);
  assert.equal(event.returnValue, "");

  controller.discard("user");
  let preventedClean = false;
  beforeUnload({ preventDefault() { preventedClean = true; } });
  assert.equal(preventedClean, false, "no unload prompt without unsaved changes");
});
