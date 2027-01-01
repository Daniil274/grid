/**
 * Вход в панель профилей: постоянный пункт Model profiles в More (DOM JS,
 * независимо от плана/Vault) и адресация секций через window
 * grid:open-profiles с detail.section = types | profiles | orchestrate.
 * Без detail открывается выбор активного профиля. Ошибки видны в статусе.
 */

import { test } from "node:test";
import assert from "node:assert/strict";

import { installFakeDom } from "./fake_dom.mjs";

installFakeDom();

const docListeners = new Map();
document.addEventListener = (type, fn) => {
  if (!docListeners.has(type)) docListeners.set(type, []);
  docListeners.get(type).push(fn);
};
document.removeEventListener = (type, fn) => {
  const list = docListeners.get(type) ?? [];
  const index = list.indexOf(fn);
  if (index >= 0) list.splice(index, 1);
};
document.dispatchEvent = (event) => {
  for (const fn of [...(docListeners.get(event.type) ?? [])]) fn(event);
  return true;
};

const scrolled = [];
const createElement = document.createElement;
document.createElement = (tag) => {
  const node = createElement(tag);
  node.scrollIntoView = (options) => scrolled.push({ node, options });
  return node;
};

const { ensureProfilesMenuEntry, initProfiles } = await import("../apps/web_chat/js/profiles/index.js");

const clone = (value) => JSON.parse(JSON.stringify(value));
const div = () => document.createElement("div");
const settle = () => new Promise((resolve) => setTimeout(resolve, 0));

function makeWindow() {
  const listeners = new Map();
  return {
    CustomEvent: globalThis.CustomEvent,
    addEventListener(type, fn) {
      if (!listeners.has(type)) listeners.set(type, []);
      listeners.get(type).push(fn);
    },
    removeEventListener(type, fn) {
      const list = listeners.get(type) ?? [];
      const index = list.indexOf(fn);
      if (index >= 0) list.splice(index, 1);
    },
    dispatchEvent(event) {
      for (const fn of [...(listeners.get(event.type) ?? [])]) fn(event);
      return true;
    },
  };
}

function makeServer({ admin = false } = {}) {
  const state = {
    admin,
    types: { fast: "Fast", strong: "Strong" },
    profiles: {
      "opencode-go": {
        name: "OpenCode Go",
        providers: ["opencode"],
        types: { fast: ["oc/fast"], strong: ["oc/deep"] },
      },
    },
    personal: {
      custom: {
        name: "Custom",
        providers: ["opencode"],
        types: { fast: ["oc/fast"] },
      },
    },
    active: "custom",
    models: {
      "oc/fast": { name: "Go Fast", provider: "opencode" },
      "oc/deep": { name: "Go Deep", provider: "opencode" },
    },
    providers: {
      opencode: { name: "OpenCode Go", connected: true, kind: "opencode-go" },
    },
    orchestrate: { default: "fast", tiers: { fast: "fast", strong: "strong" } },
  };
  return { get: async () => clone(state) };
}

async function harness({ admin = false } = {}) {
  const root = div();
  const drawer = div();
  const backdrop = div();
  const closeButton = div();
  const status = div();
  const win = makeWindow();
  const controller = initProfiles({
    root,
    drawer,
    backdrop,
    closeButton,
    status,
    api: makeServer({ admin }),
    // Сервер без /api/plan и Vault: панель всё равно должна открываться.
    planApi: { plan: async () => { throw new Error("404 Not Found"); } },
    hostWindow: win,
  });
  await controller.ready;
  return { controller, root, drawer, status, win };
}

test("More получает постоянный видимый пункт Model profiles независимо от плана/Vault", () => {
  const menu = document.createElement("div");
  const planItem = document.createElement("button");
  planItem.id = "open-plan";
  planItem.hidden = true;
  const settings = document.createElement("button");
  settings.id = "open-settings";
  menu.append(planItem, settings);

  let clicks = 0;
  const button = ensureProfilesMenuEntry({ menu, onClick: () => { clicks += 1; } });
  assert.ok(button, "пункт создан из DOM JS");
  assert.equal(button.id, "open-profiles");
  assert.equal(button.textContent, "Model profiles");
  assert.equal(button.hidden, false, "пункт видим, даже если Keys & billing скрыт");
  assert.deepEqual(menu.childNodes.map((node) => node.id), ["open-plan", "open-profiles", "open-settings"]);

  const again = ensureProfilesMenuEntry({ menu, onClick: () => {} });
  assert.equal(again, button, "повторный вызов переиспользует кнопку");
  assert.equal(menu.querySelectorAll("button").filter((node) => node.id === "open-profiles").length, 1);
  button.click();
  assert.equal(clicks, 1, "клик передаётся обработчику");
});

test("window grid:open-profiles адресует админские секции с фокусом и прокруткой", async () => {
  const { root, drawer, win } = await harness({ admin: true });

  const cases = [
    ["types", "profiles__section--types", "profilesTypeRow__label"],
    ["profiles", "profiles__section--builtin", "profilesCard__name"],
    ["orchestrate", "profiles__section--orchestrate", "profilesOrchestrate__default"],
  ];
  for (const [section, sectionClass, controlClass] of cases) {
    scrolled.length = 0;
    win.dispatchEvent(new CustomEvent("grid:open-profiles", { detail: { section } }));
    await settle();
    assert.equal(drawer.classList.contains("is-open"), true, `${section}: панель открыта`);
    assert.ok(root.find(sectionClass), `${section}: секция отрисована`);
    assert.ok(
      document.activeElement?.classList.contains(controlClass),
      `${section}: фокус на элементе секции`,
    );
    assert.equal(scrolled.at(-1)?.node.classList.contains(sectionClass), true, `${section}: прокрутка к секции`);
  }
});

test("window grid:open-profiles без detail фокусирует выбор активного профиля", async () => {
  const { root, drawer, win } = await harness({ admin: false });
  scrolled.length = 0;
  win.dispatchEvent(new CustomEvent("grid:open-profiles"));
  await settle();
  assert.equal(drawer.classList.contains("is-open"), true);
  assert.ok(root.find("profiles__activeSelect"));
  assert.ok(document.activeElement?.classList.contains("profiles__activeSelect"));
  assert.equal(scrolled.at(-1)?.node.classList.contains("profiles__section--active"), true);
});

test("чужая админская секция и неизвестная секция показывают ошибку, не ломая панель", async () => {
  const { root, drawer, status, win } = await harness({ admin: false });
  win.dispatchEvent(new CustomEvent("grid:open-profiles", { detail: { section: "types" } }));
  await settle();
  assert.equal(drawer.classList.contains("is-open"), true);
  assert.equal(status.dataset.tone, "error");
  assert.match(status.textContent, /only to an administrator/i);
  assert.equal(root.findAll("profiles__section--types").length, 0);

  win.dispatchEvent(new CustomEvent("grid:open-profiles", { detail: { section: "nope" } }));
  await settle();
  assert.equal(drawer.classList.contains("is-open"), true);
  assert.equal(status.dataset.tone, "error");
  assert.match(status.textContent, /Unknown Model profiles section/);
});
