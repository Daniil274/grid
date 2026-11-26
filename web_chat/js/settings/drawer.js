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
import { SchemaKit, blankOf, child, rootSlot } from "./schema-form.js";
import { TelegramPanel } from "./telegram.js";
import { selectedModelKeys, setModelSelected } from "./model-selection.js";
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
    this._bindChrome();
  }

  async open(target) {
    await this.load(target ?? this.target);
    this.nodes.drawer.classList.add("is-open");
    showOverlay(this.nodes.drawer);
    document.body.classList.add("has-overlay");
  }

  close() {
    if (this._dirty() && !window.confirm("Discard unsaved changes?")) return;
    this.nodes.drawer.classList.remove("is-open");
    hideOverlay(this.nodes.drawer);
    document.body.classList.remove("has-overlay");
  }

  async load(target) {
    this._accept(await api.getSettings(target));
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

  // -- chrome ------------------------------------------------------------
  _bindChrome() {
    const { drawer, backdrop, closeButton, saveButton, reloadButton, resetButton } = this.nodes;
    backdrop.addEventListener("click", () => this.close());
    closeButton.addEventListener("click", () => this.close());
    saveButton.addEventListener("click", () => this._save());
    reloadButton.addEventListener("click", async () => {
      if (this._dirty() && !window.confirm("Discard unsaved changes?")) return;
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
    if (this._dirty() && !window.confirm("Discard unsaved changes to this file?")) return;
    try {
      await this.load(key);
    } catch (error) {
      toast(error.message, { tone: "error" });
    }
  }

  _tabs() {
    if (["models", "providers"].includes(this.payload.kind)) {
      const section = this.payload.kind;
      return [[section, capitalize(section), () => this._collectionPane(section, section === "models" ? "ModelConfig" : "ProviderConfig", section.slice(0, -1))], ["yaml", "YAML", () => this._yamlPane()]];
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
      ];
    }
    // An account edits its own version of a system: the forms every system
    // has, and none of the operator's tabs (Telegram, the raw YAML, the
    // server's policy, limits and routing).
    const admin = this.payload.is_admin !== false;
    const tabs = [
      ["general", "General", () => this._generalPane()],
      ["agents", "Agents", () => this._collectionPane("agents", "AgentConfig", "agent")],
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

  _switchTab(id) {
    this.activeTab = id;
    this._renderTabs();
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
      ["Models", Object.keys(this.config.models ?? {}).length],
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

  _modelSelectionPane() {
    const catalog = this.payload?.registry_models ?? {};
    const selected = selectedModelKeys(this.config, catalog);
    const controls = Object.keys(catalog).map((key) => {
      const locked = key in (this.config.models?.refine ?? {}) || key in (this.config.models ?? {});
      const input = h("input", { type: "checkbox", checked: selected.includes(key), disabled: locked });
      input.addEventListener("change", () => {
        setModelSelected(this.config, catalog, key, input.checked);
      });
      return h("label.field", {}, input, ` ${key}`);
    });
    const legacy = Object.entries(this.config.models ?? {}).filter(([key, value]) => !["use", "refine"].includes(key) && value && typeof value === "object");
    const note = legacy.length ? h("p.card__hint", { text: `Legacy inline model definitions are preserved unchanged and are read-only here: ${legacy.map(([key]) => key).join(", ")}.` }) : null;
    return this._card("Models available to this system", "Choose global models; selected keys are added to models.use.", h("div", {}, ...controls, note));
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
        h("div.pane__form", {}, kit.objectForm(schema, child(child(this._slot(), section), key), [section, "*"])),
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
      Object.assign(record, { name: "New agent", model: Object.keys(this.config.models ?? {})[0] ?? "", tools: [], description: "" });
    } else if (section === "tools") {
      Object.assign(record, { type: "function", description: "" });
    } else if (section === "models") {
      record.provider = Object.keys(this.config.providers ?? {})[0] ?? "";
    }
    return record;
  }

  /** Deleting a record takes its references with it, so the file stays valid. */
  _dropReferences(section, key) {
    if (section === "agents" && this.config.settings?.default_agent === key) delete this.config.settings.default_agent;
    if (section === "tools") {
      for (const agent of Object.values(this.config.agents ?? {})) {
        agent.tools = (agent.tools ?? []).filter((tool) => tool !== key);
      }
    }
    if (section === "models") {
      for (const agent of Object.values(this.config.agents ?? {})) {
        if (Array.isArray(agent.model)) agent.model = agent.model.filter((model) => model !== key);
      }
    }
  }
}

const capitalize = (text) => text.charAt(0).toUpperCase() + text.slice(1);

function describeRecord(section, key, value) {
  switch (section) {
    case "agents": {
      const model = Array.isArray(value.model) ? value.model.join(" → ") : value.model || "no model";
      return { title: value.name || key, meta: `${key} · ${model} · ${(value.tools ?? []).length} tools` };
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
