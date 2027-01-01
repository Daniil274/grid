// Карандаш у галерейных изображений: событие аннотации, увеличение картинки
// и сохранность исходника — для обеих ролей, live и history.
//
// Клик по картинке разворачивает её на месте (renderImage в message.js), а
// карандаш слева должен открывать редактор, не трогая картинку и не меняя
// само сообщение: клик уходит всплывающим CustomEvent от кнопки с полным
// исходником в detail.src. Стили кнопки и профилактика нативного скроллбара
// пустой textarea (:placeholder-shown в chat.css) проверяются по тексту CSS —
// fake DOM раскладку не считает.

import { test } from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { installFakeDom } from "./fake_dom.mjs";
import { h } from "../apps/web_chat/js/lib/dom.js";
import { renderMarkdownBlocks } from "../apps/web_chat/js/lib/markdown.js";
import { createMessage, decorateInlineImages } from "../apps/web_chat/js/ui/message.js";

installFakeDom();
globalThis.requestAnimationFrame ??= (fn) => { fn(); return 1; };

const SRC = "/api/workspace/files/uploads/image-20260101-120000-abcdef12-1.png?context=chat-1";
const SRC2 = "data:image/png;base64,iVBORw0KGgo=";

/** Fake DOM не умеет dispatchEvent — перехватываем его на самой кнопке. */
function captureDispatch(button) {
  const seen = [];
  button.dispatchEvent = function (event) { seen.push({ event, from: this }); return true; };
  return seen;
}

/**
 * Узел с markdown-картинкой внутри абзаца — таким его видит декоратор после
 * того, как браузер распарсил HTML блока. Fake DOM innerHTML не парсит,
 * поэтому собираем узел вручную, но src берём настоящий (см. тесты ниже).
 */
function inlineHolder(src) {
  const image = h("img.msg__inlineImage", { src, alt: "shot", loading: "lazy" });
  const holder = h("div", {}, h("p", {}, image));
  return { holder, image };
}

test("карандаш виден у каждой картинки галереи обеих ролей (history)", () => {
  for (const role of ["user", "assistant"]) {
    const message = createMessage({ role, content: "look", messageId: `m-${role}`, images: [SRC, SRC2] });
    const pencils = message.el.findAll("attachment__edit");
    assert.equal(pencils.length, 2, role);
    for (const pencil of pencils) {
      assert.equal(pencil.getAttribute("type"), "button");
      assert.equal(pencil.getAttribute("aria-label"), "Annotate image");
      assert.equal(pencil.getAttribute("title"), "Annotate image");
      // Карандаш — сосед картинки внутри обёртки, а не ребёнок img.
      assert.equal(pencil.parentNode.classList.contains("msg__imageWrap"), true);
    }
    // Исходник картинки сохранён как передан, без разрешения в абсолютный URL.
    const sources = message.el.findAll("msg__image").map((node) => node.getAttribute("src"));
    assert.deepEqual(sources, [SRC, SRC2]);
  }
});

test("клик карандаша шлёт всплывающий grid:annotate-image с полным src и не разворачивает картинку", () => {
  const message = createMessage({ role: "user", content: "look", messageId: "m1", images: [SRC] });
  const pencil = message.el.find("attachment__edit");
  const seen = captureDispatch(pencil);
  pencil.click();

  assert.equal(seen.length, 1);
  assert.equal(seen[0].from, pencil); // событие именно от элемента кнопки
  assert.equal(seen[0].event.type, "grid:annotate-image");
  assert.equal(seen[0].event.bubbles, true);
  assert.deepEqual(seen[0].event.detail, { src: SRC });

  const image = message.el.find("msg__image");
  assert.equal(image.classList.contains("is-expanded"), false);
});

test("клик по картинке по-прежнему разворачивает и сворачивает её", () => {
  const message = createMessage({ role: "user", content: "look", messageId: "m1", images: [SRC] });
  const image = message.el.find("msg__image");
  const wrap = image.parentNode;

  image.click();
  assert.equal(image.classList.contains("is-expanded"), true);
  assert.equal(wrap.classList.contains("is-expanded"), true);

  image.click();
  assert.equal(image.classList.contains("is-expanded"), false);
  assert.equal(wrap.classList.contains("is-expanded"), false);
});

test("live-картинка получает карандаш, а повторная та же картинка не дублируется", () => {
  const message = createMessage({ role: "assistant", content: "", messageId: "a1" });
  message.addImage(SRC);
  message.addImage(SRC); // дедуп по src внутри обёрток обязан выжить
  message.addImage(SRC2);

  assert.equal(message.el.findAll("msg__image").length, 2);
  const pencils = message.el.findAll("attachment__edit");
  assert.equal(pencils.length, 2);

  const seen = captureDispatch(pencils[1]);
  pencils[1].click();
  assert.deepEqual(seen[0].event.detail, { src: SRC2 });
});

test("markdown-картинка ассистента: настоящий рендерер даёт workspace-src и live, и в истории", () => {
  // Live: тот же ключ документа растёт, как при стриминге appendText.
  const liveKey = "inline-live";
  const streaming = renderMarkdownBlocks("![shot](plots/shot.png)", liveKey).join("\n");
  const grown = renderMarkdownBlocks("![shot](plots/shot.png)\n\nследом текст", liveKey).join("\n");
  // History: свежий ключ и полный текст, как при начальном paint/setText.
  const history = renderMarkdownBlocks("![shot](plots/shot.png)\n\nследом текст", "inline-history").join("\n");

  for (const html of [streaming, grown, history]) {
    assert.ok(html.includes("msg__inlineImage"), html);
    assert.ok(html.includes('src="/api/workspace/files/plots/shot.png?inline=1"'), html);
  }

  // Шаг браузера, которого fake DOM не умеет: scopeWorkspaceLinks дописывает
  // в src параметр context текущего чата. Эмулируем итоговый атрибут.
  const rawSrc = streaming.match(/src="([^"]+)"/)?.[1];
  assert.equal(rawSrc, "/api/workspace/files/plots/shot.png?inline=1");
  const scopedSrc = `${rawSrc}&context=chat-1`;

  const { holder, image } = inlineHolder(scopedSrc);
  decorateInlineImages(holder);
  decorateInlineImages(holder); // повторно: второй карандаш не появляется

  const wrap = image.parentNode;
  assert.equal(wrap.classList.contains("msg__inlineImageWrap"), true);
  assert.equal(wrap.parentNode.tagName, "P");
  const pencils = holder.findAll("attachment__edit");
  assert.equal(pencils.length, 1);
  assert.equal(pencils[0].parentNode, wrap);

  const seen = captureDispatch(pencils[0]);
  pencils[0].click();
  assert.equal(seen.length, 1);
  assert.equal(seen[0].event.type, "grid:annotate-image");
  assert.equal(seen[0].event.bubbles, true);
  // Полный scoped src, а не исходный из markdown без context.
  assert.deepEqual(seen[0].event.detail, { src: scopedSrc });
  assert.equal(image.classList.contains("is-expanded"), false);
});

test("markdown-картинка: клик разворачивает обёртку, а внешний src карандаша не получает", () => {
  const scopedSrc = "/api/workspace/files/plots/shot.png?inline=1&context=chat-1";
  const { holder, image } = inlineHolder(scopedSrc);
  decorateInlineImages(holder);
  const wrap = image.parentNode;

  // Делегирование на теле сообщения — настоящий обработчик createMessage;
  // fake DOM всплытие не моделирует, зовём его с целью-картинкой напрямую.
  const message = createMessage({ role: "assistant", content: "пример", messageId: "inline-expand" });
  const body = message.el.find("msg__body");
  const onBodyClick = body.listeners.click.at(-1);
  onBodyClick({ target: image });
  assert.equal(image.classList.contains("is-expanded"), true);
  assert.equal(wrap.classList.contains("is-expanded"), true);
  onBodyClick({ target: image });
  assert.equal(image.classList.contains("is-expanded"), false);
  assert.equal(wrap.classList.contains("is-expanded"), false);

  // Защита в глубину: картинка с внешним src не оборачивается и карандаша не получает.
  for (const badSrc of ["https://example.com/a.png", "data:image/png;base64,AAA", "/api/other/a.png"]) {
    const bad = inlineHolder(badSrc);
    decorateInlineImages(bad.holder);
    assert.equal(bad.holder.findAll("attachment__edit").length, 0, badSrc);
    assert.equal(bad.image.parentNode.tagName, "P", badSrc);
  }

  // Галерейная картинка (класс msg__image) декоратором inline не трогается: у неё свой рендер.
  const galleryImage = h("img.msg__image", { src: scopedSrc, alt: "Image" });
  const galleryHolder = h("div", {}, galleryImage);
  decorateInlineImages(galleryHolder);
  assert.equal(galleryHolder.findAll("attachment__edit").length, 0);
  assert.equal(galleryImage.parentNode, galleryHolder);
});

test("CSS: карандаш слева зеркалкой крестика composer, а скроллбар подавлен только у пустой textarea", () => {
  const css = readFileSync(new URL("../apps/web_chat/styles/chat.css", import.meta.url), "utf8");

  const editRule = css.match(/\.attachment__edit\s*\{([^}]*)\}/);
  assert.ok(editRule, ".attachment__edit rule");
  assert.match(editRule[1], /left:\s*3px/);
  assert.match(editRule[1], /width:\s*20px/); // размер — как у .attachment__remove в composer
  assert.match(css, /\.attachment__edit:focus-visible/);

  // Обёртка inline-картинки: точка позиционирования карандаша, отступ у неё.
  const wrapRule = css.match(/\.msg__inlineImageWrap\s*\{([^}]*)\}/);
  assert.ok(wrapRule, ".msg__inlineImageWrap rule");
  assert.match(wrapRule[1], /position:\s*relative/);
  assert.match(css, /\.msg__inlineImageWrap \.msg__inlineImage\s*\{[^}]*margin:\s*0/);

  const emptyRule = css.match(/\.composer__input:placeholder-shown\s*\{([^}]*)\}/);
  assert.ok(emptyRule, ":placeholder-shown rule");
  assert.match(emptyRule[1], /overflow:\s*hidden/);
  assert.match(css, /\.composer__input:placeholder-shown::-webkit-scrollbar/);

  // Обычное правило поля overflow не задаёт: с введённым текстом :placeholder-shown
  // не совпадает, и длинный текст прокручивается внутри max-height как раньше.
  const baseRule = css.match(/\.composer__input\s*\{([^}]*)\}/);
  assert.ok(baseRule, "base .composer__input rule");
  assert.doesNotMatch(baseRule[1], /overflow/);
});
