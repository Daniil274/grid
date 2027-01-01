/**
 * The theme control: the stored choice wins over the system, "system" leaves
 * the root unstamped and follows the OS live, and the `theme-color` bar
 * follows whichever palette is showing.
 */

import assert from "node:assert/strict";
import test from "node:test";

let counter = 0;

/** A fresh module instance against a stub page, storage and OS. */
async function setup({ stored = null, system = "dark", storageThrows = false } = {}) {
  const values = new Map(stored ? [["grid.theme", stored]] : []);
  const root = { dataset: {} };
  const meta = { content: "", setAttribute(_name, value) { this.content = value; } };

  const listeners = [];
  const query = {
    matches: system === "light",
    addEventListener(_type, handler) { listeners.push(handler); },
  };

  globalThis.localStorage = {
    getItem: (key) => {
      if (storageThrows) throw new Error("storage blocked");
      return values.get(key) ?? null;
    },
    setItem: (key, value) => {
      if (storageThrows) throw new Error("storage blocked");
      values.set(key, value);
    },
  };
  globalThis.document = {
    documentElement: root,
    querySelector: (selector) => (selector === 'meta[name="theme-color"]' ? meta : null),
    // The toggle paints its own face with an inline SVG; a bare node stub with
    // the two methods `icon()` touches is enough for the cycle test.
    createElementNS: () => ({
      attrs: {},
      children: [],
      setAttribute(name, value) { this.attrs[name] = value; },
      append(child) { this.children.push(child); },
    }),
  };
  globalThis.matchMedia = () => query;

  const { applyStoredTheme, createThemeToggle } = await import(
    `../apps/web_chat/js/ui/theme.js?case=${++counter}`
  );

  return {
    applyStoredTheme,
    createThemeToggle,
    root,
    meta,
    values,
    setSystem(next) {
      query.matches = next === "light";
      for (const handler of listeners) handler({ matches: query.matches });
    },
  };
}

test("with no choice the root stays unstamped and the OS decides", async () => {
  const page = await setup({ system: "dark" });
  page.applyStoredTheme();

  assert.equal(page.root.dataset.theme, undefined);
  assert.equal(page.meta.content, "#041020");
});

test("the status-bar colour follows a live system change", async () => {
  const page = await setup({ system: "dark" });
  page.applyStoredTheme();

  page.setSystem("light");
  assert.equal(page.meta.content, "#f5f6fb");
  assert.equal(page.root.dataset.theme, undefined);

  page.setSystem("dark");
  assert.equal(page.meta.content, "#041020");
});

test("an explicit choice wins over the system and repaints the bar", async () => {
  const light = await setup({ stored: "light", system: "dark" });
  light.applyStoredTheme();
  assert.equal(light.root.dataset.theme, "light");
  assert.equal(light.meta.content, "#f5f6fb");

  const dark = await setup({ stored: "dark", system: "light" });
  dark.applyStoredTheme();
  assert.equal(dark.root.dataset.theme, "dark");
  assert.equal(dark.meta.content, "#041020");
});

test("the toggle cycles system, light, dark and remembers the choice", async () => {
  const page = await setup({ system: "dark" });
  const handlers = {};
  const button = {
    dataset: {},
    title: "",
    children: [],
    addEventListener(type, handler) { handlers[type] = handler; },
    setAttribute(_name, value) { this["aria"] = value; },
    replaceChildren(...children) { this.children = children; },
  };

  page.createThemeToggle(button);
  assert.equal(page.root.dataset.theme, undefined);
  assert.equal(button.dataset.theme, "system");
  // The face follows the choice: each theme paints its own glyph.
  const glyphs = [button.children.at(-1).children[0].attrs.d];

  handlers.click();
  assert.equal(page.root.dataset.theme, "light");
  assert.equal(page.values.get("grid.theme"), "light");
  assert.equal(page.meta.content, "#f5f6fb");
  glyphs.push(button.children.at(-1).children[0].attrs.d);

  handlers.click();
  assert.equal(page.root.dataset.theme, "dark");
  assert.equal(page.meta.content, "#041020");
  glyphs.push(button.children.at(-1).children[0].attrs.d);

  handlers.click();
  assert.equal(page.root.dataset.theme, undefined);
  assert.equal(page.values.get("grid.theme"), "system");
  assert.equal(page.meta.content, "#041020");

  assert.equal(new Set(glyphs).size, 3);
});

test("blocked storage still applies the system palette", async () => {
  const page = await setup({ system: "light", storageThrows: true });
  page.applyStoredTheme();

  assert.equal(page.root.dataset.theme, undefined);
  assert.equal(page.meta.content, "#f5f6fb");
});
