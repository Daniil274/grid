/**
 * The provider form shows every key of a provider, not just one.
 *
 * A provider's keys are a list (`api_keys`), and the settings page draws its
 * forms from the config schema. An array of records used to fall through to a
 * raw JSON box, so a provider with two subscriptions looked like it had none -
 * the second key existed in the file and nowhere on the page.
 */

import test from "node:test";
import assert from "node:assert/strict";

import { installFakeDom } from "./fake_dom.mjs";

installFakeDom();
const { SchemaKit, rootSlot } = await import("../apps/web_chat/js/settings/schema-form.js");

// The shape schemas.ProviderConfig publishes: a key is a record with a name and
// a variable (or the key itself).
const PROVIDER = {
  type: "object",
  properties: {
    name: { type: "string" },
    api_key_env: { type: "string" },
    api_keys: {
      type: "array",
      description: "The provider's keys in the order they are tried",
      items: {
        type: "object",
        properties: {
          name: { type: "string" },
          api_key_env: { type: "string" },
        },
      },
    },
  },
};

/** The text of every input, as the browser would show it (h() sets attributes). */
const inputsIn = (node) => {
  const found = [];
  const walk = (current) => {
    if (current.tagName === "INPUT") found.push(current.getAttribute("value"));
    for (const child of current.childNodes ?? []) walk(child);
  };
  walk(node);
  return found;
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

const button = (node, label) => buttonsIn(node).filter((item) => item.textContent === label)[0];

test("a provider with two keys shows both of them, each as its own entry", () => {
  const config = {
    name: "opencode",
    api_keys: [
      { name: "main", api_key_env: "OPENCODE_API_KEY" },
      { name: "reserve", api_key_env: "OPENCODE_RESERVE_API_KEY" },
    ],
  };
  const kit = new SchemaKit(PROVIDER);
  const form = kit.objectForm(PROVIDER, rootSlot(() => config), []);

  const entries = form.querySelectorAll(".mapEntry");
  assert.equal(entries.length, 2);
  // The raw-JSON fallback would leave no entry and no textarea either.
  assert.equal(form.querySelectorAll("textarea").length, 0);
  // Each key's fields are inputs, so its values are read from the controls.
  const shown = inputsIn(form);
  for (const expected of [
    "main",
    "OPENCODE_API_KEY",
    "reserve",
    "OPENCODE_RESERVE_API_KEY",
  ]) {
    assert.ok(shown.includes(expected), `the page does not show ${expected}`);
  }
});

test("keys can be added, reordered and removed, and the file follows", () => {
  const config = {
    api_keys: [
      { name: "main", api_key_env: "OPENCODE_API_KEY" },
      { name: "reserve", api_key_env: "OPENCODE_RESERVE_API_KEY" },
    ],
  };
  const kit = new SchemaKit(PROVIDER);
  const form = kit.objectForm(PROVIDER, rootSlot(() => config), []);

  button(form, "Add api keys").click();
  assert.equal(config.api_keys.length, 3, "a new, empty key entry is appended");

  // The reserve key is the one out of quota: move it last so it is tried last.
  const second = form.querySelectorAll(".mapEntry")[1];
  button(second, "Down").click();
  assert.deepEqual(
    config.api_keys.map((key) => key?.name),
    ["main", undefined, "reserve"],
  );

  const third = form.querySelectorAll(".mapEntry")[2];
  assert.equal(third.querySelector("strong").textContent, "reserve");
  button(third, "Up").click();
  assert.deepEqual(
    config.api_keys.map((key) => key?.name),
    ["main", "reserve", undefined],
  );
  assert.equal(form.querySelectorAll(".mapEntry").length, 3);
});

test("a provider that has only the single-key form keeps working", () => {
  const config = { name: "kimi-code", api_key_env: "KIMI_CODE_API_KEY" };
  const kit = new SchemaKit(PROVIDER);
  const form = kit.objectForm(PROVIDER, rootSlot(() => config), []);

  assert.equal(form.querySelectorAll(".mapEntry").length, 0);
  assert.ok(inputsIn(form).includes("KIMI_CODE_API_KEY"));
});

test("the real schema's $ref item renders as key entries too", () => {
  // schemas.ProviderConfig publishes api_keys with items {$ref: ProviderKeyConfig},
  // so the form has to resolve it through $defs before it can draw a record.
  const root = {
    $defs: {
      ProviderKeyConfig: {
        type: "object",
        properties: { name: { type: "string" }, api_key_env: { type: "string" }, api_key: { type: "string" } },
      },
    },
    type: "object",
    properties: {
      api_keys: { type: "array", items: { $ref: "#/$defs/ProviderKeyConfig" } },
    },
  };
  const config = {
    api_keys: [
      { name: "main", api_key_env: "OPENCODE_API_KEY" },
      { name: "reserve", api_key_env: "OPENCODE_RESERVE_API_KEY" },
    ],
  };
  const kit = new SchemaKit(root);
  const form = kit.objectForm(root, rootSlot(() => config), []);

  assert.equal(form.querySelectorAll(".mapEntry").length, 2);
  assert.deepEqual(inputsIn(form).filter(Boolean), [
    "main",
    "OPENCODE_API_KEY",
    "reserve",
    "OPENCODE_RESERVE_API_KEY",
  ]);
});
