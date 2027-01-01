/**
 * Configuration drawer: every config file the server runs, every setting in it.
 *
 * The server lists the files an admin may edit - the routing catalog and each
 * system's config (web_chat.deployment.config_files) - and the drawer switches
 * between them. The forms are drawn from the config schema (schema-form.js),
 * so nothing the schema knows needs the YAML tab; agents, tools, models,
 * providers and prompts get a master-detail editor on top.
 *
 * Edits go to a clone of the file's document and are written back whole; the
 * server merges them into the file, keeping its comments. The raw YAML tab is
 * the other way in: whichever tab is open on Save decides which is sent.
 */

import { h, replace } from "../lib/dom.js";
import { api } from "../net/api.js";
import { hideOverlay, showOverlay } from "../ui/overlay.js";
import { toast } from "../ui/toast.js";
import { CollectionEditor } from "./collection.js";
import { profilesApi } from "../profiles/api.js";
import { SchemaKit, blankOf, child, rootSlot } from "./schema-form.js";
import { TelegramPanel } from "./telegram.js";
import { invalidUse, modelOptionKeys, modelSources, selectedModelKeys, setModelSelected, wildcardKind } from "./model-selection.js";
import { renderVoiceSettings } from "./voice.js";

/** Settings shown on the General tab; the rest of `settings` is on Advanced. */
const GENERAL_SETTINGS = [
  "default_agent",
  "max_history",
  "max_turns",
  "agent_timeout",
  "max_tool_output_tokens",
  "max_tool_output",
  "working_directory",
  "config_directory",
  "logs_directory",
  "proxy",
  "allowed_models",
  "mcp_enabled",
  "allow_path_override",
  "debug",
  "tools_common_rules",
];

/** Settings an account may change on its own version of a system. */
const USER_SETTINGS = [
  "default_agent",
  "max_history",
  "max_turns",
  "agent_timeout",
  "max_tool_output_tokens",
  "max_tool_output",
  "mcp_enabled",
  "debug",
  "tools_common_rules",
];

/** Административные разделы Configuration, открывающие редактор профилей. */
const PROFILE_SECTION_TABS = [
  ["model-types", "Model Types", "types"],
  ["model-profiles", "Model Profiles", "profiles"],
  ["orchestrate", "Orchestrate", "orchestrate"],
];
const PROFILE_SECTIONS = new Map(
  PROFILE_SECTION_TABS.map(([id, label, section]) => [id, { label, section }]),
);

export class SettingsDrawer {
  /** @param {Record<string, HTMLElement>} nodes ids resolved by the caller */
  constructor(nodes, { onSaved } = {}) {
    this.nodes = nodes;
    this.onSaved = onSaved;
    this.payload = null;
    this.config = null;
    this.snapshot = "";
    this.target = null;
    this.activeTab = null;
    this._chainAgent = null;
    this._chainsAgent = null;
    this._chainsState = null;
    this._bindChrome();
  }

  async open(target, tab) {
    if (tab) this.activeTab = tab;
    await this.load(target ?? this.target);
    this.nodes.drawer.classList.add("is-open");
    showOverlay(this.nodes.drawer);
    document.body.classList.add("has-overlay");
  }

  close() {
    const invalidJson = Boolean(this._invalidJsonControl());
    if ((this._dirty() || this._chainDirty() || invalidJson) && !window.confirm("Discard unsaved changes?")) {
      return false;
    }
    this.nodes.drawer.classList.remove("is-open");
    hideOverlay(this.nodes.drawer);
    document.body.classList.remove("has-overlay");
    return true;
  }

  async load(target) {
    const payload = await api.getSettings(target);
    // Типы агентов приходят из профилей моделей: подсказываем их в выборе,
    // но без профилей (старый сервер, тесты) поле остаётся свободным текстом.
    this.profileTypes = await this._loadProfileTypes();
    this._accept(payload);
  }

  async _loadProfileTypes() {
    if (typeof globalThis.fetch !== "function") return {};
    try {
      const snapshot = await profilesApi.get();
      const types = snapshot?.types;
      return types && typeof types === "object" ? types : {};
    } catch {
      return {};
    }
  }

  _accept(payload) {
    this.payload = payload;
    this.target = payload.target;
    this.config = structuredClone(payload.config ?? {});
    this.snapshot = JSON.stringify(this.config);
    this.kit = payload.schema ? new SchemaKit(payload.schema, this._refs()) : null;
    this._renderFiles();
    this._renderTabs();
    // A server started before config files could be chosen sends neither the
    // files nor the schema: it can only edit its default system.
    if (!payload.files || !payload.schema) {
      this._status("The server runs older code: only the default system can be edited. Restart it to edit every system.", "error");
    } else {
      this._status("");
    }
  }

  _dirty() {
    return this.config != null && JSON.stringify(this.config) !== this.snapshot;
  }

  /** Редактируемая здесь цепочка отличается от сохранённой на сервере. */
  _chainDirty() {
    const state = this._chainsState;
    return Boolean(state && !state.loading && JSON.stringify(state.chain) !== JSON.stringify(state.saved));
  }

  /** Открыть настройки сразу на постоянных цепочках (вход из композера). */
  async openModelChains(target, agentKey) {
    this._chainAgent = agentKey ?? null;
    await this.open(target, "chains");
  }

  // -- chrome ------------------------------------------------------------
  _bindChrome() {
    const { drawer, backdrop, closeButton, saveButton, reloadButton, resetButton } = this.nodes;
    backdrop.addEventListener("click", () => this.close());
    closeButton.addEventListener("click", () => this.close());
    saveButton.addEventListener("click", () => this._save());
    reloadButton.addEventListener("click", async () => {
      if ((this._dirty() || this._chainDirty()) && !window.confirm("Discard unsaved changes?")) return;
      await this.load(this.target);
      this._status("Re-read from disk.");
    });
    resetButton?.addEventListener("click", () => this._reset());
    document.addEventListener("keydown", (event) => {
      if (event.key === "Escape" && drawer.classList.contains("is-open")) this.close();
    });
  }

  /** The files to switch between: the catalog, then one per system. */
  _renderFiles() {
    const { files = [], target } = this.payload;
    const current = files.find((file) => file.key === target);
    const global = ["catalog", "models", "providers"].includes(current?.kind);
    this.nodes.title.textContent = global ? (current?.kind === "models" ? "Global models" : current?.kind === "providers" ? "Global providers" : "Routing and shared settings") : `System · ${current?.name ?? ""}`;
    // A user's files carry no server path: only their own edited document's name.
    this.nodes.subtitle.textContent = current?.path || this.payload.meta?.config_path || "";
    if (this.nodes.resetButton) this.nodes.resetButton.hidden = !this.payload.reset;
    replace(
      this.nodes.files,
      files.map((file) =>
        h(
          "button.fileTab",
          {
            type: "button",
            class: file.key === target ? "is-active" : "",
            title: file.path,
            on: { click: () => this._switchFile(file.key) },
          },
          h("span.fileTab__kind", { text: ({ catalog: "Catalog", models: "Global models", providers: "Global providers" })[file.kind] ?? "System" }),
          h("span.fileTab__name", { text: file.name }),
        ),
      ),
    );
    this.nodes.files.hidden = files.length < 2;
  }

  async _switchFile(key) {
    if (key === this.target) return;
    if ((this._dirty() || this._chainDirty()) && !window.confirm("Discard unsaved changes to this file?")) return;
    try {
      await this.load(key);
    } catch (error) {
      toast(error.message, { tone: "error" });
    }
  }

  _tabs() {
    const admin = this.payload.is_admin !== false;
    const profileTabs = admin ? PROFILE_SECTION_TABS : [];
    if (["models", "providers"].includes(this.payload.kind)) {
      const section = this.payload.kind;
      return [
        [section, capitalize(section), () => this._collectionPane(section, section === "models" ? "ModelConfig" : "ProviderConfig", section.slice(0, -1))],
        ["yaml", "YAML", () => this._yamlPane()],
        ...profileTabs,
      ];
    }
    if (this.payload.kind === "catalog") {
      return [
        ["routing", "Systems", () => this._routingPane()],
        ["models", "Models", () => this._modelSelectionPane()],
        ["policy", "Policy", () => this._sectionsPane([["settings", "Settings", { only: ["action_policy", "proxy", "debug"] }], ["compact", "Context compaction"]])],
        ["users", "Users", () => this._sectionsPane([["user_limits", "User limits"], ["personal_agents", "Personal agents"], ["review", "Answer reviews"]])],
        ["voice", "Voice", () => this._voicePane()],
        ["telegram", "Telegram", () => this._telegramPane()],
        ["yaml", "YAML", () => this._yamlPane()],
        ...profileTabs,
      ];
    }
    // An account edits its own version of a system: the forms every system
    // has, and none of the operator's tabs (Telegram, the raw YAML, the
    // server's policy, limits and routing).
    const tabs = [
      ["general", "General", () => this._generalPane()],
      ["agents", "Agents", () => this._collectionPane("agents", "AgentConfig", "agent")],
      ["chains", "Model chains", () => this._modelChainsPane()],
      ["tools", "Tools", () => this._collectionPane("tools", "ToolConfig", "tool")],
      ["models", "Models", () => this._modelSelectionPane()],
      ["prompts", "Prompts", () => this._promptsPane()],
      [
        "advanced",
        "Advanced",
        () =>
          this._sectionsPane(
            admin
              ? [
                  ["settings", "Action policy, logging, images, project tools", { skip: GENERAL_SETTINGS }],
                  ["compact", "Context compaction"],
                  ["routing", "Routing between this system's agents"],
                  ["user_limits", "User limits"],
                  ["personal_agents", "Personal agents"],
                  ["review", "Answer reviews"],
                  ["voice", "Voice", () => this._voicePane()],
                  ["scenarios", "Scenarios"],
                ]
              : [["compact", "Context compaction"], ["scenarios", "Scenarios"]],
          ),
      ],
      ...profileTabs,
    ];
    if (admin) {
      tabs.push(["telegram", "Telegram", () => this._telegramPane()], ["yaml", "YAML", () => this._yamlPane()]);
    }
    return tabs;
  }

  _renderTabs() {
    const tabs = this._tabs();
    if (!tabs.some(([id]) => id === this.activeTab)) this.activeTab = tabs[0][0];
    replace(
      this.nodes.tabs,
      tabs.map(([id, label]) =>
        h("button.tab", { type: "button", class: id === this.activeTab ? "is-active" : "", on: { click: () => this._switchTab(id) } }, label),
      ),
    );
    const [, , render] = tabs.find(([id]) => id === this.activeTab);
    replace(this.nodes.body, h("section.pane", {}, render()));
  }

  /** A schema-form JSON area the reader could not parse (see schema-form.js). */
  _invalidJsonControl() {
    return this.nodes.body?.querySelector?.(".control.is-invalid") ?? null;
  }

  _switchTab(id) {
    const profileSection = PROFILE_SECTIONS.get(id);
    if (profileSection && this.payload.is_admin !== false) {
      this._openProfilesSection(profileSection.section);
      return;
    }
    if (id !== this.activeTab && id !== "chains" && this._chainDirty() && !window.confirm("The model chain has unsaved changes and will be discarded. Switch tab anyway?")) return;
    if (id !== this.activeTab && this._invalidJsonControl() && !window.confirm("A field contains invalid JSON and will be discarded. Switch tab anyway?")) return;
    this.activeTab = id;
    this._renderTabs();
  }

  /**
   * Открыть административный редактор профилей отдельной панелью.
   * Configuration закрывается через close(): несохранённые правки сначала
   * подтверждаются, а отмена оставляет drawer и не отправляет событие.
   */
  _openProfilesSection(section) {
    if (!section) return;
    if (!this.close()) return;
    const detail = { section };
    const win = typeof window !== "undefined" ? window : globalThis;
    const Ctor = win?.CustomEvent ?? globalThis.CustomEvent;
    const makeEvent = (bubbles) =>
      Ctor
        ? new Ctor("grid:open-profiles", { detail, bubbles })
        : { type: "grid:open-profiles", detail, bubbles };
    // window — публичный контракт навигации; document — слушатель панели
    // профилей. Второе событие без всплытия, чтобы window не получил дубль.
    if (typeof win?.dispatchEvent === "function") {
      try {
        win.dispatchEvent(makeEvent(true));
      } catch {
        /* окружение без событий */
      }
    }
    if (typeof document !== "undefined" && typeof document.dispatchEvent === "function") {
      try {
        document.dispatchEvent(makeEvent(false));
      } catch {
        /* окружение без событий */
      }
    }
  }

  _status(text, tone = "info") {
    this.nodes.status.textContent = text;
    this.nodes.status.dataset.tone = tone;
  }

  async _reset() {
    if (!this.payload.reset) return;
    if (!window.confirm(`Throw your version of ${this.target} away? The system as the server ships it applies again.`)) return;
    try {
      this._status("Resetting…");
      this._accept(await api.resetSettings(this.target));
      this._status("Back to the server's version.", "ok");
      toast("Reset to the default system", { tone: "success" });
      await this.onSaved?.();
    } catch (error) {
      this._status(error.message, "error");
      toast(error.message, { tone: "error" });
    }
  }

  async _save() {
    if (this.activeTab === "chains" && this._chainDirty()) {
      this._status("Save the model chain with its own Save button.", "error");
      toast("Save the model chain with its own Save button", { tone: "error" });
      return;
    }
    // A JSON area holding broken JSON keeps the old value in the document;
    // saving anyway would report success while silently dropping the edit.
    if (this.activeTab !== "yaml" && this._invalidJsonControl()) {
      this._status("Cannot save: a field contains invalid JSON. Fix the marked field and save again.", "error");
      toast("Fix invalid JSON first", { tone: "error" });
      return;
    }
    try {
      this._status("Saving…");
      const payload =
        this.activeTab === "yaml"
          ? await api.saveYaml(this.yamlArea.value, this.target, this.payload.revision)
          : await api.saveSettings(this.config, this.target, this.payload.revision);
      this._accept(payload);
      this._status("Saved and validated.", "ok");
      toast("Configuration saved", { tone: "success" });
      await this.onSaved?.();
    } catch (error) {
      this._status(error.message, "error");
      toast(error.message, { tone: "error" });
    }
  }

  // -- references between keys of the file ----------------------------------
  _refs() {
    const keys = (section) => () => Object.keys(this.config?.[section] ?? {});
    const models = () => selectedModelKeys(this.config, this.payload?.model_catalog);
    const providers = () => Object.keys(this.payload?.provider_catalog ?? this.config?.providers ?? {});
    return {
      "settings.default_agent": { kind: "select", options: keys("agents") },
      "settings.allowed_models": { kind: "multi", options: models },
      "settings.action_policy.validator.model": { kind: "ordered", options: models },
      "agents.*.model": { kind: "ordered", options: models },
      "agents.*.type": Object.keys(this.profileTypes ?? {}).length
        ? { kind: "select", options: () => Object.keys(this.profileTypes ?? {}) }
        : { kind: "text" },
      "agents.*.tools": { kind: "multi", options: keys("tools") },
      "agents.*.base_prompt": { kind: "select", options: () => [...new Set(["base", ...keys("prompt_templates")()])] },
      "tools.*.target_agent": { kind: "select", options: keys("agents") },
      "models.*.provider": { kind: "select", options: providers },
      "compact.summary_model": { kind: "select", options: models },
      "routing.model": { kind: "select", options: models },
      "routing.default_system": { kind: "select", options: () => Object.keys(this.config?.routing?.systems ?? {}) },
      "personal_agents.models": { kind: "multi", options: models },
      "voice.decision_model": { kind: "select", options: models },
      "voice.stt.provider": { kind: "select", options: providers },
      "voice.tts.provider": { kind: "select", options: providers },
    };
  }

  // -- panes -------------------------------------------------------------
  _slot() {
    return rootSlot(() => this.config);
  }

  _card(title, description, body) {
    return h("div.card", {}, h("h3", { text: title }), description ? h("p.card__hint", { text: description }) : null, body);
  }

  _generalPane() {
    const kit = this.kit;
    const root = this._slot();
    const meta = this.payload.meta ?? {};
    const admin = this.payload.is_admin !== false;
    const facts = [
      ["Config file", meta.config_path],
      ["Agents", Object.keys(this.config.agents ?? {}).length],
      ["Tools", Object.keys(this.config.tools ?? {}).length],
      ["Models", selectedModelKeys(this.config, this.payload?.model_catalog).length],
      ["Models file", formatFileRef(this.config.models_file)],
      ["Your workspace", meta.workspace_path],
      ["Isolation", meta.isolation_enabled ? `on (${meta.container_id || "docker"})` : "off"],
    ];
    if (!admin) {
      // The server's settings (paths, proxy, isolation) are not an account's
      // to change; the rest of the system's settings still are.
      return [
        this._card("General", "", kit.objectForm(kit.section("settings"), child(root, "settings"), ["settings"], { only: USER_SETTINGS })),
        this._card("Runtime", "", h("div.factGrid", {}, facts.slice(1).map(([label, value]) =>
          h("div.fact", {}, h("span.fact__label", { text: label }), h("span.fact__value", { text: String(value ?? "—") })),
        ))),
      ];
    }
    return [
      this._card("General", "", kit.objectForm(kit.section("settings"), child(root, "settings"), ["settings"], { only: GENERAL_SETTINGS })),
      this._card(
        "Isolation",
        "Where this system's tools run. A server with accounts always runs users' agents in their own container.",
        kit.objectForm(kit.section("isolation"), child(root, "isolation"), ["isolation"]),
      ),
      this._card(
        "Runtime",
        "",
        h(
          "div.factGrid",
          {},
          facts.map(([label, value]) =>
            h("div.fact", {}, h("span.fact__label", { text: label }), h("span.fact__value", { text: String(value ?? "—") })),
          ),
        ),
      ),
    ];
  }

  _routingPane() {
    const kit = this.kit;
    const form = kit.objectForm(kit.section("routing"), child(this._slot(), "routing"), ["routing"]);
    // The systems are what this tab is for: no fold to open first.
    for (const group of form.querySelectorAll("details.group")) group.open = true;
    return this._card(
      "Routing",
      "The systems the chat routes between, and the model that picks one for each message. Each system's own agents, tools and models are in its tab above.",
      form,
    );
  }

  /**
   * Постоянная цепочка моделей одного агента: узкий GET/PUT
   * /api/settings/model-chain (каталог общего реестра, CAS по revision).
   * Пишется только поле model этого агента; общая кнопка Save вкладку не
   * сохраняет — у цепочки своя кнопка и своя ревизия файла.
   */
  _modelChainsPane() {
    const agents =
      this.config?.agents && typeof this.config.agents === "object" ? Object.keys(this.config.agents) : [];
    const pane = h("div.pane.pane--chains");
    if (!agents.length) {
      this._chainsState = null;
      pane.append(h("p.pane__empty", { text: "This system has no agents to chain models for." }));
      return pane;
    }
    const wanted = this._chainAgent && agents.includes(this._chainAgent) ? this._chainAgent : null;
    this._chainAgent = null;
    const state = {
      agentKey: wanted ?? (agents.includes(this._chainsAgent) ? this._chainsAgent : agents[0]),
      chain: [],
      saved: [],
      catalog: {},
      revision: null,
      target: this.target,
      loading: true,
      saving: false,
      error: "",
    };
    this._chainsAgent = state.agentKey;
    this._chainsState = state;
    const labelOf = (key) => {
      const spec = state.catalog?.[key];
      if (!spec || typeof spec !== "object") return key;
      const named = [spec.name && spec.name !== key ? spec.name : "", spec.provider ?? ""].filter(Boolean);
      return named.length ? `${key} (${named.join(" · ")})` : key;
    };
    const move = (index, step) => {
      const next = index + step;
      if (next < 0 || next >= state.chain.length) return;
      const [key] = state.chain.splice(index, 1);
      state.chain.splice(next, 0, key);
      renderAll();
    };
    const renderAll = () => {
      const dirty = JSON.stringify(state.chain) !== JSON.stringify(state.saved);
      const agentSelect = h(
        "select.control.modelChains__agent",
        {
          "aria-label": "Agent",
          disabled: state.loading || state.saving || undefined,
          on: {
            change: (event) => {
              const el = event.currentTarget ?? event.target;
              state.agentKey = el.value;
              this._chainsAgent = el.value;
              void loadChain();
            },
          },
        },
        agents.map((key) =>
          h("option", { value: key, text: this.config.agents[key]?.name || key }),
        ),
      );
      agentSelect.value = state.agentKey;
      const rows = state.chain.map((key, index) =>
        h(
          "div.ordered__row",
          {},
          h("span.ordered__rank", { text: String(index + 1) }),
          h("span.ordered__name", { text: labelOf(key), title: key }),
          key in state.catalog
            ? null
            : h("span.field__hint", { text: "in this file" }),
          h(
            "button.btn.btn--ghost.btn--small",
            { type: "button", "aria-label": `Move ${key} up`, title: "Move up", disabled: index === 0 || state.saving || undefined, on: { click: () => move(index, -1) } },
            "↑",
          ),
          h(
            "button.btn.btn--ghost.btn--small",
            { type: "button", "aria-label": `Move ${key} down`, title: "Move down", disabled: index === state.chain.length - 1 || state.saving || undefined, on: { click: () => move(index, 1) } },
            "↓",
          ),
          h(
            "button.btn.btn--ghost.btn--small",
            { type: "button", "aria-label": `Remove ${key} from chain`, title: "Remove", disabled: state.chain.length === 1 || state.saving || undefined, on: { click: () => { state.chain.splice(index, 1); renderAll(); } } },
            "✕",
          ),
        ),
      );
      const available = Object.keys(state.catalog ?? {}).filter((key) => !state.chain.includes(key));
      const addSelect = h(
        "select.control.modelChains__addSelect",
        { "aria-label": "Model to add", disabled: state.loading || state.saving || !available.length || undefined },
        available.map((key) => h("option", { value: key, text: labelOf(key), title: key })),
      );
      replace(
        pane,
        h(
          "p.field__hint",
          { text: "Permanent fallback chain for Auto in this system file: the first model that can take a request answers. A chat can pin one exact model over this chain (composer +). Only this agent's model field is written." },
        ),
        h("label.field.modelChains__field", {}, h("span.field__label", { text: "Agent" }), agentSelect),
        state.loading ? h("p.pane__empty", { text: "Loading chain…" }) : null,
        state.error
          ? h(
              "div.modelChains__error",
              {},
              h("p", { role: "alert", text: state.error }),
              h("button.btn.btn--ghost", { type: "button", on: { click: () => void loadChain() } }, "Reload chain"),
            )
          : null,
        h("div.ordered.modelChains__list", {}, ...rows),
        available.length
          ? h(
              "div.modelChains__add",
              {},
              addSelect,
              h(
                "button.btn.btn--ghost",
                {
                  type: "button",
                  disabled: state.saving || undefined,
                  on: {
                    click: () => {
                      if (addSelect.value && !state.chain.includes(addSelect.value)) {
                        state.chain.push(addSelect.value);
                        renderAll();
                      }
                    },
                  },
                },
                "Add model",
              ),
            )
          : h("p.field__hint", { text: "Every catalog model is already in the chain." }),
        h(
          "div.modelChains__actions",
          {},
          h(
            "button.btn.btn--primary",
            {
              type: "button",
              disabled: state.loading || state.saving || !dirty || !state.chain.length || !state.revision || undefined,
              on: { click: () => void saveChain() },
            },
            state.saving ? "Saving…" : "Save chain",
          ),
          dirty ? h("span.field__hint", { text: "Unsaved chain changes." }) : null,
        ),
      );
    };
    const loadChain = async () => {
      state.loading = true;
      state.error = "";
      renderAll();
      try {
        const res = await api.modelChain(this.target, state.agentKey);
        state.chain = [...(res.model_keys ?? [])];
        state.saved = [...state.chain];
        state.catalog = res.catalog ?? {};
        state.revision = res.revision ?? null;
        state.target = res.target ?? this.target;
      } catch (error) {
        state.error = error.message || "Could not load the model chain.";
      } finally {
        state.loading = false;
        renderAll();
      }
    };
    const saveChain = async () => {
      if (state.saving || !state.revision || !state.chain.length) return;
      if (this._dirty() && !window.confirm("Saving the chain reloads this file: unsaved changes in other tabs will be discarded. Save the chain anyway?")) return;
      state.saving = true;
      state.error = "";
      renderAll();
      try {
        await api.saveModelChain(state.target ?? this.target, state.agentKey, [...state.chain], state.revision);
        toast("Model chain saved", { tone: "success" });
        // Файл на сервере изменился: ревизия drawer устарела — перечитываем
        // файл целиком (активная вкладка chains при этом сохранится).
        await this.load(this.target);
        this._status("Model chain saved.", "ok");
        await this.onSaved?.();
      } catch (error) {
        state.error =
          error.status === 409
            ? "Configuration changed since the chain was loaded. Reload the chain to see the current one; your edits stay until then."
            : error.message || "Could not save the model chain.";
        toast(state.error, { tone: "error" });
        renderAll();
      } finally {
        state.saving = false;
      }
    };
    renderAll();
    void loadChain();
    return pane;
  }

  _modelSelectionPane() {
    const catalog = this.payload?.registry_models ?? {};
    const keys = modelOptionKeys(this.config, catalog);
    const list = h("div.modelSelectionGrid");
    const count = h("span.modelSelection__count", {});
    const invalidLine = h("p.field__error", { role: "alert", hidden: true });
    const search = h("input.control.modelSelection__search", { type: "search", placeholder: "Search models…", "aria-label": "Search models" });
    const badgeText = (source) => ({ refine: "refine", inline: "inline", unknown: "unknown", wildcard: "all" })[source] ?? "";
    const lockedReason = (source) =>
      source === "refine"
        ? "Refined in this file (models.refine) — read-only here; change it in the YAML tab or the global models file."
        : source === "inline"
          ? "Defined inline in this file — read-only here; change it in the YAML tab or the global models file."
          : null;
    const updateCount = () => {
      count.textContent = `${selectedModelKeys(this.config, catalog).length} selected`;
    };
    const renderRows = () => {
      const query = search.value.trim().toLowerCase();
      const visible = keys.filter((key) => !query || key.toLowerCase().includes(query));
      if (!visible.length) {
        replace(list, h("p.pane__empty", {}, keys.length ? `No models match “${search.value.trim()}”.` : "No models in the catalog yet."));
        return;
      }
      replace(
        list,
        visible.map((key) => {
          const source = modelSources(this.config, catalog)[key];
          const reason = lockedReason(source);
          const badge = h("span.modelRow__badge", { class: source ? `modelRow__badge--${source}` : "", hidden: !badgeText(source) || undefined, text: badgeText(source) });
          const input = h("input", {
            type: "checkbox",
            checked: Boolean(source),
            disabled: Boolean(reason),
            title: reason ?? (source === "unknown" ? "Not in the catalog — untick to remove it from models.use." : ""),
          });
          input.addEventListener("change", () => {
            const inherited = wildcardKind(this.config);
            if (!input.checked && inherited && !reason) {
              const what = inherited === "models_file" ? "the empty models section with models_file (every catalog model)" : `'${inherited}'`;
              if (!window.confirm(`This replaces ${what} with an explicit list of the ticked models. Models added to the catalog later will not be included automatically. Continue?`)) {
                input.checked = true;
                return;
              }
              setModelSelected(this.config, catalog, key, false);
              updateCount();
              renderRows();
              return;
            }
            setModelSelected(this.config, catalog, key, input.checked);
            const next = modelSources(this.config, catalog)[key];
            badge.textContent = badgeText(next);
            badge.className = next ? `modelRow__badge modelRow__badge--${next}` : "modelRow__badge";
            badge.hidden = !badgeText(next);
            invalidLine.hidden = !invalidUse(this.config);
            if (!invalidLine.hidden) invalidLine.textContent = invalidUse(this.config);
            updateCount();
          });
          return h(
            "label.modelRow",
            { class: source === "unknown" ? "is-unknown" : "", title: reason ?? "" },
            input,
            h("span.modelRow__name", { text: key, title: key }),
            badge,
          );
        }),
      );
    };
    search.addEventListener("input", renderRows);
    updateCount();
    renderRows();
    const inherited = wildcardKind(this.config);
    const invalid = invalidUse(this.config);
    const body = h(
      "div.modelSelection",
      {},
      h("p.modelSelection__file", { text: `Model catalog (models_file): ${formatFileRef(this.config.models_file)}` }),
      h("p.modelSelection__file", { text: `Provider catalog (providers_file): ${formatFileRef(this.config.providers_file)}` }),
      inherited
        ? h("p.card__hint", { text: inherited === "models_file" ? "Every model in the catalog is included while the models section stays empty. Unticking one switches to an explicit list." : `Every catalog model is included automatically while models.use is '${inherited}'. Unticking one switches to an explicit list.` })
        : null,
      invalidLine,
      h("div.modelSelection__bar", {}, search, count),
      list,
    );
    if (invalid) {
      invalidLine.hidden = false;
      invalidLine.textContent = invalid;
    }
    return this._card(
      "Models available to this system",
      "Choose global models; selected keys are added to models.use. Entries badged refine or inline are defined in this file and read-only here — name, provider and price always come from the catalog.",
      body,
    );
  }

  _sectionsPane(sections) {
    const kit = this.kit;
    const root = this._slot();
    return sections.map(([key, title, options]) => {
      // A section may bring its own, purpose-built editor (Voice does): it
      // writes into this.config itself, so Save still sends the whole file.
      if (typeof options === "function") return options();
      const schema = kit.section(key);
      const slot = child(root, key);
      const body = schema.properties
        ? kit.objectForm(schema, slot, [key], options)
        : kit.field(key, schema, slot, [key]);
      return this._card(title, options ? "" : schema.description ?? "", body);
    });
  }

  /** The Voice tab: local engines and providers, one understandable editor. */
  _voicePane() {
    return renderVoiceSettings({ config: this.config, payload: this.payload });
  }

  _collectionPane(section, defName, noun) {
    const kit = this.kit;
    const schema = kit.resolve({ $ref: `#/$defs/${defName}` });
    const list = h("div.recordList");
    const editor = h("div.master__detail");
    const addButton = h("button.btn.btn--ghost", { type: "button" }, "Add");
    const collection = new CollectionEditor({
      list,
      editor,
      addButton,
      noun,
      records: () => (this.config[section] ??= {}),
      describe: (key, value) => describeRecord(section, key, value),
      blank: () => this._blank(section, schema),
      renderDetail: (key) =>
        h(
          "div.pane__form",
          {},
          section === "agents"
            ? this._agentForm(key, schema)
            : kit.objectForm(schema, child(child(this._slot(), section), key), [section, "*"]),
        ),
      onDelete: (key) => this._dropReferences(section, key),
    });
    collection.render();
    return h(
      "div.master",
      {},
      h("div.master__list", {}, h("div.master__head", {}, h("h3", { text: `${capitalize(section)}` }), addButton), list),
      editor,
    );
  }

  /**
   * Редактор агента: явный выбор источника модели — тип из активного
   * профиля либо конкретная цепочка моделей. Неактивное поле убирается,
   * чтобы агент не хранил одновременно type и model после переключения.
   */
  _agentForm(key, schema) {
    const slot = child(child(this._slot(), "agents"), key);
    const root = h("div.agentEditor");
    let mode = slot.get()?.type ? "type" : "chain";
    const knownTypes = () => Object.keys(this.profileTypes ?? {});
    const modelOptions = () => selectedModelKeys(this.config, this.payload?.model_catalog);

    const render = () => {
      const modeSelect = h(
        "select.control.agentModelMode",
        { "aria-label": "Model source" },
        h("option", { value: "type" }, "Model type"),
        h("option", { value: "chain" }, "Model chain (concrete models)"),
      );
      modeSelect.value = mode;
      modeSelect.addEventListener("change", () => {
        const next = modeSelect.value === "type" ? "type" : "chain";
        const agent = slot.get();
        if (!agent || typeof agent !== "object") return;
        mode = next;
        if (next === "type") {
          delete agent.model;
          if (!agent.type) {
            const first = knownTypes()[0];
            if (first) agent.type = first;
          }
        } else {
          delete agent.type;
          if (agent.model == null || agent.model === "") {
            const first = modelOptions()[0];
            if (first) agent.model = first;
          }
        }
        render();
      });
      const typeHint = knownTypes().length
        ? "Resolved through the active model profile."
        : "No model types are available yet; enter a type name or create one in Model Types.";
      const source = h(
        "label.field.agentModelSource",
        {},
        h("span.field__label", { text: "Model source" }),
        modeSelect,
        h(
          "span.field__hint",
          {
            text:
              mode === "type"
                ? `The agent uses a model type instead of a concrete chain. ${typeHint}`
                : "The agent tries these exact model keys in order; its type is cleared.",
          },
        ),
      );
      const form = this.kit.objectForm(schema, slot, ["agents", "*"], mode === "type" ? { skip: ["model"] } : { skip: ["type"] });
      replace(root, source, form);
    };
    render();
    return root;
  }

  _promptsPane() {
    const list = h("div.recordList");
    const editor = h("div.master__detail");
    const addButton = h("button.btn.btn--ghost", { type: "button" }, "Add");
    const collection = new CollectionEditor({
      list,
      editor,
      addButton,
      noun: "prompt",
      records: () => (this.config.prompt_templates ??= {}),
      describe: (key, value) => ({ title: key, meta: `${String(value ?? "").length} characters` }),
      blank: () => "",
      renderDetail: (key) => {
        const area = h("textarea.control.control--area", { rows: 18, spellcheck: "false", placeholder: "System prompt…" });
        area.value = this.config.prompt_templates[key] ?? "";
        area.addEventListener("input", () => {
          this.config.prompt_templates[key] = area.value;
        });
        return h("label.field", {}, h("span.field__label", { text: "Template body" }), area);
      },
    });
    collection.render();
    return h("div.master", {}, h("div.master__list", {}, h("div.master__head", {}, h("h3", { text: "Prompts" }), addButton), list), editor);
  }

  /** The Telegram channel: its bot token, and the admin's own link to it. */
  _telegramPane() {
    return new TelegramPanel({ isAdmin: true }).mount();
  }

  _yamlPane() {
    this.yamlArea = h("textarea.yamlEditor", { spellcheck: "false" });
    this.yamlArea.value = this.payload.raw_yaml ?? "";
    return h(
      "div.card.card--flush",
      {},
      h("h3", { text: "Raw YAML" }),
      h("p.card__hint", { text: "The file as it is on disk. Saving from this tab writes it as typed; edits made in the other tabs are not in it." }),
      this.yamlArea,
    );
  }

  _blank(section, schema) {
    const record = blankOf(schema);
    if (section === "agents") {
      Object.assign(record, { name: "New agent", model: selectedModelKeys(this.config, this.payload?.model_catalog)[0] ?? "", tools: [], description: "" });
    } else if (section === "tools") {
      Object.assign(record, { type: "function", description: "" });
    } else if (section === "models") {
      record.provider = Object.keys(this.payload?.provider_catalog ?? this.config.providers ?? {})[0] ?? "";
    }
    return record;
  }

  /** Deleting a record takes its references with it, so the file stays valid. */
  _dropReferences(section, key) {
    if (section === "agents" && this.config.settings?.default_agent === key) delete this.config.settings.default_agent;
    if (section === "agents") {
      for (const tool of Object.values(this.config.tools ?? {})) {
        if (tool?.target_agent === key) delete tool.target_agent;
      }
    }
    if (section === "tools") {
      for (const agent of Object.values(this.config.agents ?? {})) {
        agent.tools = (agent.tools ?? []).filter((tool) => tool !== key);
      }
    }
    if (section === "models") {
      const remaining = selectedModelKeys(this.config, this.payload?.model_catalog).filter((model) => model !== key);
      const dropFromList = (owner, field) => {
        if (Array.isArray(owner?.[field])) owner[field] = owner[field].filter((model) => model !== key);
      };
      const dropString = (owner, field) => {
        if (owner?.[field] === key) delete owner[field];
      };
      for (const agent of Object.values(this.config.agents ?? {})) {
        if (Array.isArray(agent.model)) agent.model = agent.model.filter((model) => model !== key);
        else if (agent.model === key) agent.model = remaining[0] ?? "";
      }
      dropFromList(this.config.settings, "allowed_models");
      const validator = this.config.settings?.action_policy?.validator;
      if (Array.isArray(validator?.model)) validator.model = validator.model.filter((model) => model !== key);
      else if (validator?.model === key) validator.model = remaining[0] ?? "";
      dropString(this.config.routing, "model");
      dropString(this.config.compact, "summary_model");
      dropString(this.config.voice, "decision_model");
      dropFromList(this.config.personal_agents, "models");
    }
  }
}

const capitalize = (text) => text.charAt(0).toUpperCase() + text.slice(1);

/** A *_file reference (string or list) as one line, or the server's catalog. */
function formatFileRef(ref) {
  if (ref == null || ref === "") return "— (the server's catalog)";
  return Array.isArray(ref) ? ref.join(", ") : String(ref);
}

function describeRecord(section, key, value) {
  switch (section) {
    case "agents": {
      const model = Array.isArray(value.model)
        ? value.model.join(" → ")
        : value.model || (value.type ? `type ${value.type}` : "no model");
      const kind = value.type ? ` · type ${value.type}` : "";
      return { title: value.name || key, meta: `${key} · ${model}${kind} · ${(value.tools ?? []).length} tools` };
    }
    case "tools":
      return { title: value.name || key, meta: `${key} · ${value.type || "function"}` };
    case "models":
      return { title: key, meta: `${value.name || "?"} · ${value.provider || "no provider"}` };
    case "providers":
      return { title: value.name || key, meta: value.base_url || key };
    default:
      return { title: key, meta: "" };
  }
}
