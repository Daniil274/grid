/**
 * Отрисовка панели профилей моделей.
 *
 * Представление не знает про сеть: все действия идут через методы контроллера
 * (js/profiles/index.js), а данные читаются из state.snapshot / state.draft.
 * Навигация: More — выбор активного профиля (отдельно от личных профилей и
 * ключей); Configuration — админские вкладки типов, профилей (по вкладке на
 * профиль) и Orchestrate с общим сохранением/отменой. Никаких жёстких рангов.
 */

import { h, replace } from "../lib/dom.js";
import { renderCredentialFields } from "../accounts/plan.js";
import {
  chainOf,
  modelLabel,
  modelsForProfile,
  profileName,
} from "./model.js";

/** Настоящее значение select и в браузере, и в тестовом минимальном DOM. */
function select(options, value, props = {}) {
  const node = h("select.control", props, ...options.map((option) => h(
    "option",
    { value: option.value, text: option.label, disabled: Boolean(option.disabled), selected: option.value === value },
  )));
  node.value = value ?? "";
  return node;
}

function textInput(value, props = {}) {
  const node = h("input.control", props);
  node.value = value ?? "";
  return node;
}

function checkbox(checked, props = {}) {
  const node = h("input", { type: "checkbox", ...props });
  node.checked = Boolean(checked);
  return node;
}

const actionButton = (text, onClick, props = {}) =>
  h("button.btn.btn--ghost.btn--xs", { type: "button", text, on: { click: onClick }, ...props });

const ADMIN_SECTIONS = new Set(["profiles", "types", "orchestrate"]);

const typeOptions = (draft, selected = "") => {
  const options = Object.entries(draft.types ?? {}).map(([id, label]) => ({ value: id, label: label || id }));
  if (!options.length) options.push({ value: "", label: "No types yet" });
  return { options, selected: draft.types?.[selected] !== undefined ? selected : options[0].value };
};

function activeProfile(snapshot, draft) {
  const id = draft.active || "";
  if (id && draft.personal?.[id]) return { id, profile: draft.personal[id], scope: "personal" };
  if (id && draft.profiles?.[id]) return { id, profile: draft.profiles[id], scope: "profiles" };
  return { id, profile: null, scope: null };
}

/** Выбор активного профиля. Применяется сразу и не смешан с личными правками. */
function activeSection(snapshot, draft, controller) {
  const current = activeProfile(snapshot, draft);
  const options = [
    {
      label: "Built-in profiles",
      options: Object.keys(draft.profiles ?? {}).map((id) => ({ value: id, label: profileName(id, draft.profiles[id]) })),
    },
    {
      label: "My profiles",
      options: Object.keys(draft.personal ?? {}).map((id) => ({ value: id, label: profileName(id, draft.personal[id]) })),
    },
  ].filter((group) => group.options.length);
  const flat = options.flatMap((group) => group.options);
  const chooser = h(
    "select.control.profiles__activeSelect",
    { "aria-label": "Active profile", on: { change: (event) => controller.setActive(event.target.value) } },
    ...options.map((group) => h(
      "optgroup",
      { label: group.label },
      ...group.options.map((option) => h("option", { value: option.value, text: option.label })),
    )),
  );
  if (!flat.some((option) => option.value === current.id)) {
    chooser.append(h("option", { value: current.id, text: current.id || "Not selected" }));
  }
  chooser.value = current.id;
  return h(
    "section.card.profiles__section.profiles__section--active",
    {},
    h("h3", { text: "Active profile" }),
    h(
      "p.field__hint",
      { text: "What new chats use. Choosing a profile saves this choice right away, separately from editing profiles and keys." },
    ),
    h(
      "div.profilesActive",
      {},
      h(
        "div.profilesActive__current",
        {},
        h("span.profilesActive__label", { text: "Current:" }),
        h("strong.profilesActive__name", { text: current.profile ? profileName(current.id, current.profile) : "None selected" }),
        current.scope
          ? h("span.profilesBadge", { text: current.scope === "personal" ? "My profile" : "Built-in" })
          : null,
      ),
      chooser,
    ),
  );
}

const CUSTOM_PROFILE_ID = /^custom(?:-\d+)?$/;

const credentialKinds = (plan) => new Set((plan?.credentials ?? []).map((entry) => entry.kind));

/** Точная граница личного подключения: пресеты из /api/plan или конфиг сервера. */
function providerConnectionHint(provider, plan) {
  if (provider?.connected) return "connected";
  if (!plan) return "connection state is not loaded";
  const kind = provider?.kind || "";
  if (kind === "custom") {
    if (provider?.personal_key_allowed) {
      return "not connected — connect your own key under Personal connections";
    }
    return "own endpoint configured by the server: personal keys are not supported for it";
  }
  if (kind === "claude") return "Claude Code login on the host: not a personal key";
  if (credentialKinds(plan).has(kind)) {
    return plan.vault_enabled === false
      ? "not connected: this server cannot store keys"
      : "not connected — connect it under Personal connections";
  }
  return "not connected: not offered as a personal key on this plan";
}

/** Поля ввода личных ключей/ChatGPT прямо в личном профиле Custom. */
function customConnections(scope, id, controller) {
  if (scope !== "personal" || !CUSTOM_PROFILE_ID.test(id)) return null;
  const plan = controller.state.plan;
  const snapshot = controller.state.snapshot;
  const labels = (plan?.credentials ?? []).map((entry) => entry.label || entry.kind);
  const hint = plan
    ? labels.length
      ? `Paste your own key or sign in with ChatGPT here. Personal keys are supported only for: ${labels.join(", ")}. A server endpoint of kind custom becomes usable with your own key when the administrator lists it in the config.`
      : "Your plan does not include personal keys; the server's providers are configured by the administrator."
    : controller.state.planError
      ? `Personal connections are unavailable: ${controller.state.planError}`
      : "Loading personal connections…";
  const endpoints = Object.entries(snapshot?.providers ?? {})
    .filter(([, provider]) => provider?.personal_key_allowed && !provider?.personal && provider?.credential_kind)
    .map(([providerId, provider]) => ({
      value: providerId,
      label: `${provider.name || providerId}${provider.base_url ? ` · ${provider.base_url}` : ""}`,
    }));
  const endpointSelect = select(
    endpoints.length ? endpoints : [{ value: "", label: "No endpoints allowed by the administrator" }],
    endpoints[0]?.value ?? "",
    { class: "control profilesCustom__endpoint", "aria-label": "Allowed endpoint" },
  );
  const connectionName = textInput("", {
    class: "control profilesCustom__name",
    placeholder: "Connection name",
    "aria-label": "Connection name",
  });
  const modelName = textInput("", {
    class: "control profilesCustom__model",
    placeholder: "Model id (e.g. meta/llama-3)",
    "aria-label": "Model id",
  });
  const existing = Object.entries(snapshot?.providers ?? {})
    .filter(([, provider]) => provider?.personal)
    .map(([providerId, provider]) => h(
      "div.profilesCustomConnection",
      { dataset: { provider: providerId }, "data-provider": providerId },
      h("strong", { text: provider.name || providerId }),
      h("code", { text: provider.base_url || providerId }),
      h(
        "span.field__hint",
        {
          text: Object.entries(provider.personal_models ?? {})
            .map(([key, model]) => `${key} → ${model?.name || key}`)
            .join(", ") || "no model yet",
        },
      ),
    ));
  return h(
    "div.profilesCard__block.profilesCustomConnections",
    {},
    h("span.profilesCard__blockLabel", { text: "Personal connections" }),
    h("p.field__hint", { text: hint }),
    plan && plan.vault_enabled === false
      ? h("p.field__hint", { text: "This server cannot store keys: the operator has not set GRID_SECRETS_KEY." })
      : null,
    plan
      ? h(
          "div.profilesKeys__flow",
          {},
          ...renderCredentialFields(plan, {
            act: controller.credentialAct(),
            onError: (text) => controller.setStatus(text, "error"),
          }),
        )
      : null,
    h(
      "div.profilesCustomConnections__add",
      {},
      h("span.profilesCard__blockLabel", { text: "New personal provider" }),
      h(
        "p.field__hint",
        { text: "Create your own named connection to an OpenAI-compatible endpoint allowed by the administrator, enter a model id, then save your profiles and connect your key below." },
      ),
      h("div.profilesCustomRow", {}, endpointSelect, connectionName, modelName),
      actionButton("Add connection", () => {
        controller.addPersonalConnection(id, endpointSelect.value, connectionName.value, modelName.value);
      }, { class: "btn btn--ghost btn--sm profilesCustom__add" }),
      existing.length ? h("div.profilesCustomConnections__list", {}, ...existing) : null,
    ),
  );
}

function providerChip(snapshot, providerId) {
  const provider = snapshot.providers?.[providerId];
  const connected = Boolean(provider?.connected);
  return h(
    "span.profilesProviderChip",
    { dataset: { provider: providerId }, "data-provider": providerId },
    h("span.profilesProviderDot", { "data-connected": connected ? "true" : "false", "aria-label": connected ? "connected" : "not connected" }),
    h("span", { text: provider?.name || providerId }),
  );
}

function providerEditor(scope, id, profile, snapshot, controller, draft = null) {
  const ids = new Set([
    ...Object.keys(snapshot.providers ?? {}),
    ...Object.keys(draft?.providers ?? {}),
    ...(profile.providers ?? []),
  ]);
  if (!ids.size) return h("p.field__hint", { text: "No providers are configured on this server." });
  return h(
    "div.profilesProviders",
    {},
    ...[...ids].sort().map((providerId) => {
      const input = checkbox(
        (profile.providers ?? []).includes(providerId),
        {
          class: "profilesProviderCheck__input",
          dataset: { provider: providerId },
          "data-provider": providerId,
          "aria-label": `${snapshot.providers?.[providerId]?.name || providerId} for profile ${id}`,
          on: { change: (event) => controller.toggleProvider(scope, id, providerId, event.target.checked) },
        },
      );
      const provider = snapshot.providers?.[providerId] ?? draft?.providers?.[providerId];
      const connected = Boolean(provider?.connected);
      return h(
        "label.profilesProviderCheck",
        { dataset: { provider: providerId }, "data-provider": providerId },
        input,
        h("span.profilesProviderDot", { "data-connected": connected ? "true" : "false" }),
        h("span", { text: `${provider?.name || providerId}${provider?.kind ? ` · ${provider.kind}` : ""}` }),
        h("span.field__hint", { text: providerConnectionHint(provider, controller.state.plan) }),
      );
    }),
  );
}

function readonlyProviders(scope, id, profile, snapshot) {
  if (!(profile.providers ?? []).length) return h("p.field__hint", { text: "No providers selected." });
  return h("div.profilesProviders.profilesProviders--readonly", {}, ...profile.providers.map((providerId) => providerChip(snapshot, providerId)));
}

function chainEditor(scope, id, profile, snapshot, draft, controller) {
  const availableTypes = Object.entries(draft.types ?? {});
  if (!availableTypes.length) {
    return h("p.field__hint", { text: "No model types are defined yet." });
  }
  const models = { ...(snapshot.models ?? {}), ...(draft.models ?? {}) };
  const providers = { ...(snapshot.providers ?? {}), ...(draft.providers ?? {}) };
  return h(
    "div.profilesChains",
    {},
    ...availableTypes.map(([typeId, label]) => {
      const chain = chainOf(profile, typeId);
      const catalog = modelsForProfile(models, providers, profile)
        .filter((modelKey) => !chain.includes(modelKey));
      const addSelect = select(
        [
          { value: "", label: catalog.length ? "Add model…" : "No models available" },
          ...catalog.map((modelKey) => ({
            value: modelKey,
            label: `${modelLabel(models, providers, modelKey)}${chain.includes(modelKey) ? " (already added)" : ""}`,
          })),
        ],
        "",
        {
          class: "control profilesChain__addSelect",
          "data-type": typeId,
          disabled: !catalog.length,
          "aria-label": `Model to add to ${label || typeId} of ${id}`,
          // Выбор модели сразу добавляет её в черновик; отдельной кнопки Add нет.
          // _render() перерисовывает панель из state.draft, поэтому остальные
          // цепочки, поля и секции сохраняются, а сохранение остаётся явным.
          on: {
            change: (event) => {
              const value = event.target.value;
              if (value) controller.addChain(scope, id, typeId, value);
            },
          },
        },
      );
      return h(
        "div.profilesChainBlock",
        { dataset: { typeId }, "data-type-id": typeId },
        h(
          "div.profilesChainBlock__head",
          {},
          h("strong", { text: label || typeId }),
          h("code", { text: typeId }),
          h("span.field__hint", { text: "first available, then in order" }),
        ),
        chain.length
          ? h(
              "ol.profilesChain",
              {},
              ...chain.map((modelKey, index) => h(
                "li.profilesChain__item",
                { "data-model-key": modelKey, dataset: { modelKey } },
                h("span.profilesChain__order", { text: String(index + 1) }),
                h("span.profilesChain__model", { text: modelLabel(models, providers, modelKey) }),
                actionButton("↑", () => controller.moveChain(scope, id, typeId, index, -1), {
                  class: "btn btn--ghost btn--xs profilesChain__move",
                  "aria-label": `Move ${modelKey} up`,
                  disabled: index === 0,
                  title: "Move up",
                }),
                actionButton("↓", () => controller.moveChain(scope, id, typeId, index, 1), {
                  class: "btn btn--ghost btn--xs profilesChain__move",
                  "aria-label": `Move ${modelKey} down`,
                  disabled: index === chain.length - 1,
                  title: "Move down",
                }),
                actionButton("×", () => controller.removeChain(scope, id, typeId, index), {
                  class: "btn btn--ghost btn--xs profilesChain__remove",
                  "aria-label": `Remove ${modelKey}`,
                  title: "Remove model",
                }),
              )),
            )
          : h("p.profilesChain__empty", { text: "No models in this type yet." }),
        h(
          "div.profilesChain__add",
          {},
          addSelect,
        ),
      );
    }),
  );
}

function readonlyChains(profile, snapshot, draft) {
  const blocks = Object.entries(draft.types ?? {})
    .map(([typeId, label]) => ({ typeId, label: label || typeId, chain: chainOf(profile, typeId) }))
    .filter(({ chain }) => chain.length);
  if (!blocks.length) return h("p.field__hint", { text: "No model chains configured." });
  return h(
    "div.profilesChains.profilesChains--readonly",
    {},
    ...blocks.map(({ typeId, label, chain }) => h(
      "div.profilesChainBlock",
      { dataset: { typeId }, "data-type-id": typeId },
      h(
        "div.profilesChainBlock__head",
        {},
        h("strong", { text: label }),
        h("code", { text: typeId }),
      ),
      h(
        "ol.profilesChain",
        {},
        ...chain.map((modelKey, index) => h(
          "li.profilesChain__item",
          { "data-model-key": modelKey, dataset: { modelKey } },
          h("span.profilesChain__order", { text: String(index + 1) }),
          h("span.profilesChain__model", { text: modelLabel(snapshot.models, snapshot.providers, modelKey) }),
        )),
      ),
    )),
  );
}

function profileCard(scope, id, profile, { snapshot, draft, controller, editable }) {
  const isActive = draft.active === id && (scope === "personal" ? true : !draft.personal?.[id]);
  const nameControl = editable
    ? textInput(profile.name ?? "", {
        class: "control profilesCard__name",
        "aria-label": `Profile name ${id}`,
        placeholder: "Profile name",
        on: { input: (event) => controller.renameProfile(scope, id, event.target.value) },
      })
    : h("h4.profilesCard__title", { text: profileName(id, profile) });
  return h(
    "article.profilesCard",
    {
      dataset: { profileId: id, scope },
      "data-profile-id": id,
      "data-scope": scope,
      "data-active": isActive ? "true" : "false",
    },
    h(
      "header.profilesCard__head",
      {},
      h("div.profilesCard__identity", {}, nameControl, h("code.profilesCard__id", { text: id })),
      h(
        "div.profilesCard__headActions",
        {},
        h("span.profilesBadge", { text: scope === "personal" ? "My profile" : "Built-in" }),
        isActive ? h("span.profilesCard__activeBadge", { text: "Active" }) : null,
        scope === "personal"
          ? actionButton("Delete", () => controller.removePersonal(id), {
              class: "btn btn--ghost btn--xs profilesCard__delete",
              "aria-label": `Delete profile ${profileName(id, profile)}`,
            })
          : null,
      ),
    ),
    h(
      "div.profilesCard__block",
      {},
      h("span.profilesCard__blockLabel", { text: "Providers" }),
      editable ? providerEditor(scope, id, profile, snapshot, controller, draft) : readonlyProviders(scope, id, profile, snapshot),
    ),
    h(
      "div.profilesCard__block",
      {},
      h("span.profilesCard__blockLabel", { text: "Model chains by type" }),
      editable ? chainEditor(scope, id, profile, snapshot, draft, controller) : readonlyChains(profile, snapshot, draft),
    ),
    customConnections(scope, id, controller),
  );
}

/** Вкладка верхнего уровня: More (активный выбор) или Configuration (админка). */
function navTab(label, active, onClick, dataset = {}) {
  return h(
    "button.profilesNav__tab",
    {
      type: "button",
      role: "tab",
      text: label,
      "aria-selected": active ? "true" : "false",
      "data-active": active ? "true" : "false",
      dataset,
      on: { click: onClick },
    },
  );
}

function topNav(snapshot, section, controller) {
  const configured = ADMIN_SECTIONS.has(section);
  const tabs = [
    navTab("More", !configured, () => controller.showSection("active"), { section: "active" }),
  ];
  if (snapshot.admin) {
    tabs.push(navTab(
      "Configuration",
      configured,
      () => controller.showSection(configured ? section : "profiles"),
      { section: "configuration" },
    ));
  }
  return h("nav.profilesNav", { role: "tablist", "aria-label": "Model profiles sections" }, ...tabs);
}

function adminNav(section, controller) {
  const tabs = [
    ["profiles", "Profiles"],
    ["types", "Types"],
    ["orchestrate", "Orchestrate"],
  ].map(([id, label]) => navTab(
    label,
    section === id,
    () => controller.showSection(id),
    { section: id },
  ));
  return h("nav.profilesNav.profilesNav--admin", { role: "tablist", "aria-label": "Configuration sections" }, ...tabs);
}

function profileTabs(scope, ids, selectedId, draft, controller) {
  const map = scope === "personal" ? draft.personal : draft.profiles;
  return h(
    "div.profilesProfileTabs",
    { role: "tablist", "aria-label": scope === "personal" ? "My profiles" : "Built-in profiles" },
    ...ids.map((id) => h(
      "button.profilesProfileTab",
      {
        type: "button",
        role: "tab",
        text: profileName(id, map?.[id] ?? {}),
        "aria-selected": id === selectedId ? "true" : "false",
        "data-active": id === selectedId ? "true" : "false",
        dataset: { profileId: id },
        "data-profile-id": id,
        on: { click: () => controller.selectProfileTab(id) },
      },
    )),
  );
}

function builtinSection(snapshot, draft, controller) {
  const ids = Object.keys(draft.profiles ?? {});
  const preferred = controller.state.profileTab;
  const selectedId = ids.includes(preferred) ? preferred : ids[0] ?? null;
  return h(
    "section.card.profiles__section.profiles__section--builtin",
    {},
    h("h3", { text: "Built-in profiles" }),
    h(
      "p.field__hint",
      {
        text: snapshot.admin
          ? "Default presets every user can choose. Pick a profile tab, edit its name, providers and ordered chains per type. All admin sections are saved together below."
          : "Ready-made presets offered by this server.",
      },
    ),
    ids.length
      ? h(
          "div.profilesCards",
          {},
          profileTabs("profiles", ids, selectedId, draft, controller),
          selectedId
            ? profileCard("profiles", selectedId, draft.profiles[selectedId], {
                snapshot,
                draft,
                controller,
                editable: Boolean(snapshot.admin),
              })
            : null,
        )
      : h("p.profiles__empty", { text: "No built-in profiles are configured." }),
    snapshot.admin ? newBuiltinForm(controller) : null,
  );
}

function newBuiltinForm(controller) {
  const idInput = textInput("", { class: "control profilesNewBuiltin__id", placeholder: "preset id", "aria-label": "New built-in profile id" });
  const nameInput = textInput("", { class: "control profilesNewBuiltin__name", placeholder: "Name", "aria-label": "New built-in profile name" });
  return h(
    "div.profilesAddRow",
    {},
    idInput,
    nameInput,
    actionButton("Add built-in profile", () => {
      controller.addBuiltinProfile(idInput.value, nameInput.value);
    }, { class: "btn btn--ghost btn--sm profilesNewBuiltin__add" }),
  );
}

/** Черновик личных профилей: всё управление личными профилями в одном месте. */
function personalSection(snapshot, draft, controller) {
  const ids = Object.keys(draft.personal ?? {});
  const nameInput = textInput("", {
    class: "control profilesNewProfile__name",
    placeholder: "New mixed profile name",
    "aria-label": "New profile name",
  });
  return h(
    "section.card.profiles__section.profiles__section--personal",
    {},
    h("h3", { text: "My profiles" }),
    h(
      "p.field__hint",
      { text: "A personal Custom profile or named mixed profiles across several connected providers. Use any models in any order; one model may serve any number of types." },
    ),
    h(
      "div.profilesAddRow",
      {},
      actionButton("Create Custom", () => controller.createPersonal("custom"), {
        class: "btn btn--ghost btn--sm profilesCreateCustom",
      }),
      nameInput,
      actionButton("New mixed profile", () => controller.createPersonal("named", nameInput.value), {
        class: "btn btn--ghost btn--sm profilesCreateNamed",
      }),
    ),
    ids.length
      ? h(
          "div.profilesCards",
          {},
          ...ids.map((id) => profileCard("personal", id, draft.personal[id], {
            snapshot,
            draft,
            controller,
            editable: true,
          })),
        )
      : h("p.profiles__empty", { text: "No personal profiles yet. Start with Custom or create a named mixed profile." }),
    saveBar("user", controller, {
      saveClass: "profilesSaveUser",
      discardClass: "profilesDiscardUser",
      saveText: "Save my profiles",
      hint: "Your personal profiles are saved for your account only; the active choice is separate.",
    }),
  );
}

/** Насколько тип используется в профилях и Orchestrate — для предупреждения. */
function typeUsage(draft, typeId) {
  const profiles = [];
  for (const map of [draft.profiles, draft.personal]) {
    for (const [id, profile] of Object.entries(map ?? {})) {
      if (chainOf(profile, typeId).length) profiles.push(profileName(id, profile));
    }
  }
  const tiers = Object.entries(draft.orchestrate?.tiers ?? {})
    .filter(([, mapped]) => mapped === typeId)
    .map(([tierId]) => tierId);
  const isDefault = draft.orchestrate?.default === typeId;
  return { profiles, tiers, isDefault, used: profiles.length > 0 || tiers.length > 0 || isDefault };
}

function usageSummary(usage) {
  const parts = [];
  if (usage.profiles.length) parts.push(`profiles: ${usage.profiles.join(", ")}`);
  if (usage.tiers.length) parts.push(`tiers: ${usage.tiers.join(", ")}`);
  if (usage.isDefault) parts.push("Orchestrate default type");
  return parts.join("; ");
}

function adminTypesSection(snapshot, draft, controller) {
  const idInput = textInput("", {
    class: "control profilesNewType__id",
    placeholder: "type id (e.g. fast)",
    "aria-label": "New type id",
  });
  const labelInput = textInput("", {
    class: "control profilesNewType__label",
    placeholder: "Label",
    "aria-label": "New type label",
  });
  const ids = Object.keys(draft.types ?? {});
  return h(
    "section.card.profiles__section.profiles__section--types",
    {},
    h("h3", { text: "Model types (admin)" }),
    h(
      "p.field__hint",
      { text: "Arbitrary default types with no fixed ranking. Add any type of your own; every profile gets its own ordered chain for each type." },
    ),
    ids.length
      ? h(
          "div.profilesTypeList",
          {},
          ...ids.map((typeId) => {
            const usage = typeUsage(draft, typeId);
            const warning = usage.used
              ? h("p.profilesWarn", { text: `In use — ${usageSummary(usage)}. Removing the type also removes its chains and tier mappings.` })
              : null;
            const remove = () => {
              if (usage.used) {
                const question = `Type "${draft.types?.[typeId] || typeId}" is in use (${usageSummary(usage)}). Remove it and clear its chains?`;
                if (typeof globalThis.confirm === "function" && !globalThis.confirm(question)) return;
              }
              controller.removeType(typeId);
            };
            return h(
              "div.profilesTypeRow",
              { dataset: { typeId }, "data-type-id": typeId },
              h("code.profilesTypeRow__id", { text: typeId }),
              textInput(draft.types[typeId] ?? "", {
                class: "control profilesTypeRow__label",
                "aria-label": `Label of type ${typeId}`,
                on: { input: (event) => controller.renameType(typeId, event.target.value) },
              }),
              actionButton("Remove", remove, {
                class: "btn btn--ghost btn--xs profilesTypeRow__remove",
                "aria-label": `Remove type ${typeId}`,
              }),
              warning,
            );
          }),
        )
      : h("p.profiles__empty", { text: "No types defined yet." }),
    h(
      "div.profilesAddRow",
      {},
      idInput,
      labelInput,
      actionButton("Add type", () => controller.addType(idInput.value, labelInput.value), {
        class: "btn btn--ghost btn--sm profilesNewType__add",
      }),
    ),
  );
}

function orchestrateSection(snapshot, draft, controller) {
  const orchestrate = draft.orchestrate ?? { default: "", tiers: {} };
  const { options: defaultOptions, selected: defaultSelected } = typeOptions(draft, orchestrate.default);
  const defaultSelect = select(defaultOptions, defaultSelected, {
    class: "control profilesOrchestrate__default",
    "aria-label": "Default Orchestrate type",
    on: { change: (event) => controller.setOrchestrateDefault(event.target.value) },
  });
  const tiers = Object.entries(orchestrate.tiers ?? {});
  const tierIdInput = textInput("", {
    class: "control profilesNewTier__id",
    placeholder: "tier id (e.g. strong)",
    "aria-label": "New tier id",
  });
  const { options: tierTypeOptions, selected: tierTypeSelected } = typeOptions(draft, orchestrate.default);
  const tierTypeSelect = select(tierTypeOptions, tierTypeSelected, {
    class: "control profilesNewTier__type",
    "aria-label": "New tier type",
  });
  return h(
    "section.card.profiles__section.profiles__section--orchestrate",
    {},
    h("h3", { text: "Orchestrate tiers (admin)" }),
    h(
      "p.field__hint",
      { text: "Map the default and any dynamic tiers to a model type. Tiers are free-form; the same model may appear in several types (for example fast and strong) without restriction." },
    ),
    h(
      "div.profilesOrchestrateRow",
      {},
      h("span.field__label", { text: "Default type" }),
      defaultSelect,
    ),
    h(
      "div.profilesTierList",
      {},
      ...(tiers.length
        ? tiers.map(([tierId, typeId]) => {
            const { options, selected } = typeOptions(draft, typeId);
            const typeSelect = select(options, selected, {
              class: "control profilesTierRow__type",
              "aria-label": `Type of tier ${tierId}`,
              on: { change: (event) => controller.setTierType(tierId, event.target.value) },
            });
            return h(
              "div.profilesTierRow",
              { dataset: { tierId }, "data-tier-id": tierId },
              h("code.profilesTierRow__id", { text: tierId }),
              h("span.profilesTierRow__arrow", { text: "→" }),
              typeSelect,
              actionButton("Remove", () => controller.removeTier(tierId), {
                class: "btn btn--ghost btn--xs profilesTierRow__remove",
                "aria-label": `Remove tier ${tierId}`,
              }),
            );
          })
        : [h("p.profiles__empty", { text: "No Orchestrate tiers yet." })]),
    ),
    h(
      "div.profilesAddRow",
      {},
      tierIdInput,
      tierTypeSelect,
      actionButton("Add tier", () => controller.addTier(tierIdInput.value, tierTypeSelect.value), {
        class: "btn btn--ghost btn--sm profilesNewTier__add",
      }),
    ),
  );
}

/** Статус черновика + заметные сохранить/отменить для всех правок раздела. */
function saveBar(kind, controller, { saveClass, discardClass, saveText, hint }) {
  const saving = Boolean(controller.state.saving);
  const dirtyResult = typeof controller.isDirty === "function" ? controller.isDirty(kind) : null;
  const dirtyKnown = dirtyResult !== null && dirtyResult !== undefined;
  const dirty = dirtyKnown ? Boolean(dirtyResult) : true;
  const statusText = saving
    ? "Saving…"
    : dirtyKnown
      ? dirty ? "Unsaved changes" : "All changes saved"
      : "Changes are not saved yet";
  return h(
    "div.profilesSaveRow.profilesSaveBar",
    { dataset: { kind, dirty: dirty ? "true" : "false" } },
    h(
      "div.profilesSaveBar__status",
      {},
      h("span.profilesDraftStatus", {
        text: statusText,
        "data-dirty": dirty ? "true" : "false",
        "data-tone": dirtyKnown && !dirty ? "ok" : "warn",
      }),
      h("span.field__hint", { text: hint }),
    ),
    h(
      "div.profilesSaveBar__actions",
      {},
      h("button.btn.btn--ghost.btn--sm." + discardClass, {
        type: "button",
        text: "Discard changes",
        disabled: saving || !dirty,
        on: { click: () => controller.discard?.(kind) },
      }),
      h("button.btn.btn--primary.btn--sm." + saveClass, {
        type: "button",
        text: saveText,
        disabled: saving || !dirty,
        on: { click: () => (kind === "admin" ? controller.saveAdmin() : controller.saveUser()) },
      }),
    ),
  );
}

function adminSaveSection(snapshot, controller) {
  return h(
    "section.card.profiles__section.profiles__section--adminSave.profilesSaveBar--admin",
    {},
    h("h3", { text: "Server defaults" }),
    h("p.field__hint", { text: "Admin changes affect every user's built-in profiles, model types and Orchestrate tiers. All three Configuration sections are saved and discarded together; personal profiles and the active choice are saved separately." }),
    saveBar("admin", controller, {
      saveClass: "profilesSaveAdmin",
      discardClass: "profilesDiscardAdmin",
      saveText: "Save all changes",
      hint: "Saves types, all built-in profiles and Orchestrate tiers in one request.",
    }),
  );
}

function keysSection(snapshot, controller) {
  const providerIds = Object.keys(snapshot.providers ?? {}).sort();
  const providerRows = providerIds.map((providerId) => {
    const provider = snapshot.providers[providerId];
    return h(
      "div.profilesProviderRow",
      { dataset: { providerId, provider: providerId }, "data-provider": providerId },
      h("span.profilesProviderDot", { "data-connected": provider.connected ? "true" : "false" }),
      h("strong", { text: provider.name || providerId }),
      h("code", { text: provider.kind || providerId }),
      h("span.field__hint", { text: providerConnectionHint(provider, controller.state.plan) }),
    );
  });
  const plan = controller.state.plan;
  const planFailure = controller.state.planError
    ? /404|not found/i.test(controller.state.planError)
      ? "This server does not expose personal key management (it is not configured by the operator)."
      : `Key management is unavailable: ${controller.state.planError}`
    : "";
  return h(
    "section.card.profiles__section.profiles__section--keys",
    {},
    h("h3", { text: "Providers & keys" }),
    h("p.field__hint", { text: "Connection state of the providers these profiles use. Keys and ChatGPT sign-in are managed by the existing authorization flow; only the provider presets listed below and ChatGPT can take a personal key, while a provider of kind custom is configured by the server, with no test generation." }),
    providerIds.length
      ? h("div.profilesProviderList", {}, ...providerRows)
      : h("p.profiles__empty", { text: "No providers reported by the server." }),
    plan
      ? h(
          "div.profilesKeys__flow",
          {},
          h("h4.profilesKeys__title", { text: "Keys & account authorization" }),
          plan.vault_enabled === false
            ? h("p.field__hint", { text: "This server cannot store keys: the operator has not set GRID_SECRETS_KEY." })
            : null,
          (plan.credentials ?? []).length
            ? renderCredentialFields(plan, {
                act: controller.credentialAct(),
                onError: (text) => controller.setStatus(text, "error"),
              })
            : h("p.field__hint", { text: "Your plan does not include personal keys." }),
        )
      : h("p.field__hint", {
          text: planFailure || "Key management is not loaded.",
        }),
  );
}

/** Полная отрисовка панели в root по текущему состоянию контроллера. */
export function renderProfiles(root, controller) {
  const state = controller.state;
  root.classList?.add("profiles");
  if (state.loading && !state.snapshot) {
    replace(root, h("p.profiles__loading", { text: "Loading model profiles…" }));
    return;
  }
  if (!state.snapshot) {
    replace(root, h("p.profiles__empty", { text: state.error || "Model profiles are unavailable." }));
    return;
  }
  const { snapshot, draft } = state;
  const rawSection = state.section || "active";
  const section = ADMIN_SECTIONS.has(rawSection) && snapshot.admin ? rawSection : "active";
  const status = controller.externalStatus
    ? null
    : h("div.profiles__status", {
        role: "status",
        "aria-live": "polite",
        "data-tone": state.tone || "",
        text: state.status || "",
      });
  const children = [status, topNav(snapshot, section, controller)];
  if (section === "active") {
    children.push(
      activeSection(snapshot, draft, controller),
      personalSection(snapshot, draft, controller),
      keysSection(snapshot, controller),
    );
  } else {
    children.push(adminNav(section, controller));
    if (section === "profiles") children.push(builtinSection(snapshot, draft, controller));
    if (section === "types") children.push(adminTypesSection(snapshot, draft, controller));
    if (section === "orchestrate") children.push(orchestrateSection(snapshot, draft, controller));
    if (snapshot.admin) children.push(adminSaveSection(snapshot, controller));
  }
  replace(root, ...children);
  controller.afterRender();
}
