/**
 * Раскладка фронтенда по функциональным областям и целостность связей.
 *
 * Тест фиксирует три свойства структуры web_chat/js и web_chat/styles:
 * 1) модули сгруппированы по предметным каталогам, а в корне js остаются
 *    только точки входа и общий контроллер чата;
 * 2) все относительные статические и динамические импорты разрешаются;
 * 3) статические URL из HTML и JS указывают на существующие файлы, а
 *    одинаковых реализаций (дублей по содержимому) нет.
 */

import { test } from "node:test";
import assert from "node:assert/strict";
import { createHash } from "node:crypto";
import { existsSync } from "node:fs";
import { readdir, readFile } from "node:fs/promises";
import { fileURLToPath } from "node:url";
import path from "node:path";

const ROOT = path.resolve(fileURLToPath(new URL("..", import.meta.url)));
const WEB_CHAT = path.join(ROOT, "apps", "web_chat");
const JS = path.join(WEB_CHAT, "js");
const STYLES = path.join(WEB_CHAT, "styles");

/** Функциональные области фронтенда и представительные модули в каждой. */
const AREAS = {
  accounts: ["admin.js", "build-info.js", "password.js", "perf.js", "plan.js"],
  agents: ["drawer.js"],
  devices: ["page.js"],
  files: ["download-origin.js", "page.js", "transfer.js"],
  grid: ["api.js", "explorer.js", "inspector.js", "layers.js", "layout.js", "live.js", "main.js", "page.js"],
  lazy: ["dialogs.js", "edit.js", "format.js", "history.js", "page.js", "repeat.js", "timeline.js"],
  lib: ["bytes.js", "coalesce.js", "dom.js", "files.js", "format.js", "markdown.js", "store.js"],
  media: ["player.js"],
  net: ["api.js", "chat-socket.js", "server-monitor.js"],
  notify: ["check.js"],
  profiles: ["api.js", "index.js", "model.js", "view.js"],
  review: ["page.js"],
  settings: ["collection.js", "drawer.js", "fields.js", "model-selection.js", "schema-form.js", "telegram-page.js", "voice.js"],
  systems: ["page.js"],
  tasks: ["mutations.js", "page.js", "theme.js"],
  ui: ["alerts.js", "composer.js", "icons.js", "message.js", "rail.js", "reasoning.js", "sidebar.js", "transcript.js"],
  usage: ["charts.js", "data.js", "page.js", "quotas.js"],
};

/** В корне js допустимы только общие точки входа и контроллер чата. */
const ROOT_MODULES = new Set(["auth.js", "chat.js", "main.js", "project-share.js", "share.js"]);

/** Поставляемые библиотеки не проверяем на импорты и дубли. */
const VENDORED = new Set([
  "lib/highlight.lib.js",
  "lib/highlight.extra.js",
  "lib/mermaid.lib.js",
  "lib/katex/katex.min.js",
  "lib/katex/katex.min.css",
]);

async function walk(dir) {
  const result = [];
  for (const entry of await readdir(dir, { withFileTypes: true })) {
    const full = path.join(dir, entry.name);
    if (entry.isDirectory()) result.push(...(await walk(full)));
    else result.push(full);
  }
  return result;
}

function relative(file) {
  return path.relative(WEB_CHAT, file).split(path.sep).join("/");
}

/** Убирает комментарии, чтобы примеры из JSDoc не считались импортами. */
function stripComments(source) {
  return source
    .replace(/\/\*[\s\S]*?\*\//g, "")
    .replace(/(^|[^:\\])\/\/[^\n]*/g, "$1");
}

/** Относительные спецификаторы из import/export, включая import(). */
function importSpecifiers(source) {
  const clean = stripComments(source);
  const specs = [];
  const patterns = [
    /(?:^|[;\n])\s*(?:import|export)\s+(?:[^;"']*?\s+from\s+)?["']([^"']+)["']/g,
    /\bimport\s*\(\s*["']([^"']+)["']\s*\)/g,
  ];
  for (const pattern of patterns) {
    for (const match of clean.matchAll(pattern)) specs.push(match[1]);
  }
  return specs;
}

function resolveFrom(file, spec) {
  const clean = spec.split(/[?#]/)[0];
  const base = clean.startsWith(".")
    ? path.resolve(path.dirname(file), clean)
    : clean.startsWith("/static/")
      ? path.resolve(WEB_CHAT, clean.slice("/static/".length))
      : null;
  if (!base) return null;
  return [base, `${base}.js`, `${base}.css`].find((candidate) => existsSync(candidate));
}

test("модули js разложены по функциональным областям", async () => {
  const entries = await readdir(JS, { withFileTypes: true });
  const rootFiles = entries.filter((entry) => entry.isFile() && entry.name.endsWith(".js")).map((entry) => entry.name);
  for (const name of rootFiles) {
    assert.ok(ROOT_MODULES.has(name), `плоский модуль вне области: web_chat/js/${name}`);
  }
  for (const name of ROOT_MODULES) {
    assert.ok(rootFiles.includes(name), `потеряна корневая точка входа: web_chat/js/${name}`);
  }

  for (const [area, files] of Object.entries(AREAS)) {
    const dir = path.join(JS, area);
    const present = (await readdir(dir)).filter((name) => name.endsWith(".js"));
    assert.ok(present.length > 0, `пустая область web_chat/js/${area}`);
    for (const file of files) {
      assert.ok(present.includes(file), `нет модуля web_chat/js/${area}/${file}`);
    }
  }

  // Стили сгруппированы по имени области и лежат в одном каталоге styles.
  const css = (await readdir(STYLES)).filter((name) => name.endsWith(".css"));
  for (const name of ["tokens.css", "base.css", "layout.css", "chat.css", "tasks.css", "grid.css", "settings.css"]) {
    assert.ok(css.includes(name), `нет стиля web_chat/styles/${name}`);
  }
});

test("статические и динамические импорты разрешаются", async () => {
  const files = (await walk(JS)).filter((file) => file.endsWith(".js"));
  const broken = [];
  for (const file of files) {
    if (VENDORED.has(relative(file))) continue;
    const source = await readFile(file, "utf8");
    for (const spec of importSpecifiers(source)) {
      if (!spec.startsWith(".")) continue;
      const target = resolveFrom(file, spec);
      if (!target) broken.push(`${relative(file)}: ${spec}`);
    }
  }
  assert.deepEqual(broken, [], `неразрешённые импорты:\n${broken.join("\n")}`);

  // Динамические импорты карты GRID проверяются явно.
  const page = await readFile(path.join(JS, "grid", "page.js"), "utf8");
  for (const spec of ["./space.js", "./office.js"]) {
    assert.ok(page.includes(`import("${spec}")`), `нет динамического импорта ${spec}`);
    assert.ok(existsSync(path.join(JS, "grid", spec)), `не найден ${spec}`);
  }
});

test("статические URL из HTML и JS сохраняются", async () => {
  const htmlFiles = (await readdir(WEB_CHAT)).filter((name) => name.endsWith(".html"));
  const pages = await Promise.all(
    htmlFiles.map(async (name) => ({ name, source: await readFile(path.join(WEB_CHAT, name), "utf8") })),
  );
  const broken = [];
  for (const { name, source } of pages) {
    for (const match of source.matchAll(/(?:src|href)="(\/static\/[^"]+)"/g)) {
      const url = match[1].split(/[?#]/)[0];
      const file = path.join(WEB_CHAT, url.slice("/static/".length));
      if (!existsSync(file)) broken.push(`${name}: ${url}`);
    }
  }

  // CSS, подгружаемый из JS (telegram.css), тоже должен существовать.
  const urls = [];
  for (const file of await walk(JS)) {
    if (!file.endsWith(".js") || VENDORED.has(relative(file))) continue;
    const source = await readFile(file, "utf8");
    for (const match of source.matchAll(/["'](\/static\/[^"']+)["']/g)) urls.push(match[1]);
  }
  for (const url of urls) {
    const clean = url.split(/[?#]/)[0];
    if (!clean.startsWith("/static/")) continue;
    const file = path.join(WEB_CHAT, clean.slice("/static/".length));
    if (!existsSync(file)) broken.push(`js: ${url}`);
  }
  assert.deepEqual(broken, [], `битые статические URL:\n${broken.join("\n")}`);
});

test("в frontend нет дублирующих реализаций", async () => {
  const files = [
    ...(await walk(JS)).filter((file) => file.endsWith(".js") && !VENDORED.has(relative(file))),
    ...(await readdir(STYLES)).map((name) => path.join(STYLES, name)),
  ];
  const seen = new Map();
  const duplicates = [];
  for (const file of files) {
    const digest = createHash("sha256").update(await readFile(file)).digest("hex");
    if (seen.has(digest)) duplicates.push(`${relative(seen.get(digest))} == ${relative(file)}`);
    else seen.set(digest, file);
  }
  assert.deepEqual(duplicates, [], `дублирующиеся файлы:\n${duplicates.join("\n")}`);
});
