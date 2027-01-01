/**
 * Configuration: административные разделы Model Types / Model Profiles /
 * Orchestrate и явный выбор типа либо конкретной цепочки в редакторе агента.
 */

import test from "node:test";
import assert from "node:assert/strict";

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

const { SettingsDrawer } = await import("../apps/web_chat/js/settings/drawer.js");

const div = () => document.createElement("div");
const fireChange = (el, value) => {
  el.value = value;
  for (const fn of el.listeners.change ?? []) fn({ currentTarget: el, target: el });
};
const buttonsIn = (node) => {
  const found = [];
  const walk = (current) => {
    if (current.tagName === "BUTTON") found.push(current);
    for (const child of current.childNodes ?? []) walk(child);
  };
  walk(node);
  return found;
};
const button = (node, label) => buttonsIn(node).find((item) => item.textContent === label);

function makeNodes() {
  return {
    drawer: div(),
    backdrop: div(),
    closeButton: div(),
    saveButton: div(),
    reloadButton: div(),
    resetButton: div(),
    status: div(),
    title: div(),
    subtitle: div(),
    files: div(),
    tabs: div(),
    body: div(),
  };
}

function fakeWindow() {
  const events = [];
  return {
    events,
    CustomEvent: globalThis.CustomEvent,
    confirm: () => true,
    dispatchEvent(event) {
      events.push(event);
      return true;
    },
  };
}

const AGENT_SCHEMA = {
  $defs: {
    AgentConfig: {
      type: "object",
      properties: {
        name: { type: "string" },
        model: { type: "string" },
        type: { type: "string" },
        tools: { type: "array", items: { type: "string" } },
      },
    },
  },
  properties: {
    settings: { type: "object", properties: {} },
    isolation: { type: "object", properties: {} },
    agents: { type: "object", additionalProperties: { $ref: "#/$defs/AgentConfig" } },
    tools: { type: "object", additionalProperties: { type: "object", properties: {} } },
    prompt_templates: { type: "object", additionalProperties: { type: "string" } },
  },
};

function payload({ admin = true, kind = "system" } = {}) {
  return {
    target: kind === "catalog" ? "__catalog__" : "system_a",
    kind,
    is_admin: admin,
    files: [{ key: "system_a", name: "System A", kind: "system", path: "/tmp/a.yaml" }],
    config: {
      settings: { default_agent: "a" },
      agents: { a: { name: "Agent A", type: "fast", model: "m1", tools: [] } },
      tools: {},
      prompt_templates: {},
    },
    registry_models: { m1: { name: "M1", provider: "p" }, m2: { name: "M2", provider: "p" } },
    model_catalog: { m1: { name: "M1", provider: "p" }, m2: { name: "M2", provider: "p" } },
    provider_catalog: { p: { name: "P" } },
    schema: AGENT_SCHEMA,
    revision: "1",
    raw_yaml: "",
    meta: {},
  };
}

test("admin sees Model Types, Model Profiles and Orchestrate as standalone sections in Configuration", () => {
  documentListeners.clear();
  const win = fakeWindow();
  globalThis.window = win;
  const nodes = makeNodes();
  const drawer = new SettingsDrawer(nodes);
  drawer._accept(payload());

  for (const label of ["Model Types", "Model Profiles", "Orchestrate"]) {
    assert.ok(button(nodes.tabs, label), `missing admin section ${label}`);
  }

  const expected = {
    "Model Types": "types",
    "Model Profiles": "profiles",
    "Orchestrate": "orchestrate",
  };
  for (const [label, section] of Object.entries(expected)) {
    nodes.drawer.classList.add("is-open");
    win.events.length = 0;
    button(nodes.tabs, label).click();
    assert.equal(nodes.drawer.classList.contains("is-open"), false, "Configuration closes before opening profiles");
    const opened = win.events.filter((event) => event.type === "grid:open-profiles");
    assert.equal(opened.length, 1);
    assert.equal(opened[0].detail.section, section);
  }
});

test("a user has no administrative profile sections and cannot dispatch them", () => {
  documentListeners.clear();
  const win = fakeWindow();
  globalThis.window = win;
  const nodes = makeNodes();
  const drawer = new SettingsDrawer(nodes);
  drawer._accept(payload({ admin: false }));

  for (const label of ["Model Types", "Model Profiles", "Orchestrate"]) {
    assert.equal(button(nodes.tabs, label) ?? null, null, `${label} must stay admin-only`);
  }
  drawer._switchTab("model-types");
  assert.equal(win.events.filter((event) => event.type === "grid:open-profiles").length, 0);
});

test("closing Configuration from an admin section keeps unsaved edits when the reader cancels", () => {
  documentListeners.clear();
  const win = fakeWindow();
  globalThis.window = win;
  const nodes = makeNodes();
  const drawer = new SettingsDrawer(nodes);
  drawer._accept(payload());
  drawer.config.settings.default_agent = "changed";
  nodes.drawer.classList.add("is-open");

  win.confirm = () => false;
  button(nodes.tabs, "Model Profiles").click();
  assert.equal(nodes.drawer.classList.contains("is-open"), true, "cancel keeps Configuration open");
  assert.equal(win.events.filter((event) => event.type === "grid:open-profiles").length, 0);
  assert.equal(drawer.config.settings.default_agent, "changed", "unsaved edit survives the cancelled close");

  win.confirm = () => true;
  button(nodes.tabs, "Model Profiles").click();
  assert.equal(nodes.drawer.classList.contains("is-open"), false);
  assert.equal(win.events.filter((event) => event.type === "grid:open-profiles").length, 1);
});

test("the agent editor explicitly chooses a model type or a concrete chain", () => {
  documentListeners.clear();
  const win = fakeWindow();
  globalThis.window = win;
  const nodes = makeNodes();
  const drawer = new SettingsDrawer(nodes);
  drawer.profileTypes = { fast: "Fast", strong: "Strong" };
  drawer.activeTab = "agents";
  drawer._accept(payload());

  const selectMode = () => nodes.body.querySelector(".agentModelMode");
  assert.equal(selectMode().value, "type", "an agent with type opens in type mode");
  assert.equal(nodes.body.querySelector(".ordered"), null, "the concrete chain is hidden in type mode");

  const agent = drawer.config.agents.a;
  fireChange(selectMode(), "chain");
  assert.equal(agent.type, undefined, "switching to a chain clears the type");
  assert.equal(agent.model, "m1", "the existing concrete chain stays");
  assert.ok(nodes.body.querySelector(".ordered"), "the chain picker is shown in chain mode");

  fireChange(selectMode(), "type");
  assert.equal(agent.model, undefined, "switching to a type clears the concrete chain");
  assert.equal(agent.type, "fast", "the first available profile type is selected");
  assert.ok(selectMode());
});
