/**
 * Phone-layout contracts for the chat shell. These pin the causes of three
 * regressions seen at ~390 CSS px: the header widening the main grid column,
 * the route picker's two independently capped lists hiding its Agents section,
 * and deep reasoning rows whose sticky folds and fixed-width meta crushed the
 * title. Real geometry was checked in Chromium at 390x844 and 360x640; these
 * assertions keep the declarations that produce it from silently disappearing.
 */

import { test } from "node:test";
import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";

const read = (name) => readFile(new URL(`../apps/web_chat/styles/${name}`, import.meta.url), "utf8");

/** The body of the first rule whose selector matches, or "" when absent. */
function rule(css, selector) {
  const escaped = selector.replace(/[.*+?^${}()|[\]\\]/g, "\\$&");
  const match = css.match(new RegExp(`(?:^|\\})\\s*${escaped}\\s*\\{([^}]*)\\}`, "m"));
  return match?.[1] ?? "";
}

/** Every top-level @media block with this query, found by matching braces. */
function mediaBlocks(css, query) {
  const blocks = [];
  for (let start = css.indexOf(`@media ${query}`); start >= 0; start = css.indexOf(`@media ${query}`, start + 1)) {
    const open = css.indexOf("{", start);
    let depth = 0;
    for (let i = open; i < css.length; i += 1) {
      if (css[i] === "{") depth += 1;
      if (css[i] === "}") {
        depth -= 1;
        if (depth === 0) {
          blocks.push(css.slice(open + 1, i));
          break;
        }
      }
    }
  }
  return blocks;
}

/** The rule's body in whichever matching media block declares it. */
function mediaRule(css, query, selector) {
  for (const block of mediaBlocks(css, query)) {
    const body = rule(block, selector);
    if (body) return body;
  }
  return "";
}

const has = (body, declaration) => body.replace(/\s+/g, " ").includes(declaration);

test("the main column cannot be widened by the topbar's contents", async () => {
  const css = await read("layout.css");
  const main = rule(css, ".main");
  assert.ok(has(main, "grid-template-columns: minmax(0, 1fr)"), main);
  // A hidden reference banner must not shift auto-placement onto the composer.
  for (const [selector, row] of [
    [".main > .topbar", "1"],
    [".main > .referenceBanner", "2"],
    [".main > .chatScroll", "3"],
    [".main > .composerWrap", "4"],
  ]) {
    assert.ok(has(rule(css, selector), `grid-row: ${row}`), selector);
  }
  assert.ok(has(rule(css, ".topbar"), "min-width: 0"));
  assert.ok(has(rule(css, ".topbar__route"), "min-width: 0"));
  assert.ok(has(rule(css, ".routeChip"), "min-width: 0"));
  assert.ok(has(rule(css, ".topbar__status"), "overflow: hidden"));
});

test("a phone scrolls the route picker as one list instead of clipping Agents", async () => {
  const css = await read("layout.css");
  const query = "(max-width: 720px)";
  assert.ok(has(mediaRule(css, query, ".routeColumns"), "grid-template-columns: minmax(0, 1fr)"));
  const list = mediaRule(css, query, ".routeList");
  assert.ok(has(list, "max-height: none"), list);
  assert.ok(has(list, "overflow: visible"), list);
});

test("deep reasoning folds are not sticky inside another timeline", async () => {
  const css = await read("reasoning.css");
  assert.ok(has(rule(css, ".step__fold"), "position: sticky"));
  assert.ok(has(rule(css, ".agent__steps .step__fold"), "position: static"));
});

test("a step label keeps its title instead of yielding to bars and badges", async () => {
  const css = await read("reasoning.css");
  assert.ok(has(rule(css, ".step__label"), "flex: 1 1 auto"));
  const title = rule(css, ".step__title");
  assert.ok(has(title, "max-width: 100%"), title);
  assert.ok(has(title, "min-width: 0"), title);
  assert.ok(has(title, "overflow: hidden"), title);
  assert.ok(has(title, "text-overflow: ellipsis"), title);
  assert.ok(has(title, "white-space: nowrap"), title);
});

test("phone gutters shrink and the nested token counter yields first", async () => {
  const css = await read("reasoning.css");
  const query = "(max-width: 600px)";
  assert.ok(has(mediaRule(css, query, ".step"), "padding-left: 16px"));
  assert.ok(has(mediaRule(css, query, ".step__icon"), "width: 16px"));
  assert.ok(has(mediaRule(css, query, ".agent__steps .step__usage"), "display: none"));
});

test("the phone composer stays compact and above the fold", async () => {
  const css = await read("chat.css");
  const query = "(max-width: 720px)";
  assert.ok(has(mediaRule(css, query, ".composer__input"), "max-height: 28dvh"));
  // The bottom edge never falls below 8px, so the composer clears a home
  // indicator without floating up on phones that have none.
  assert.ok(
    has(
      mediaRule(css, query, ".composerWrap"),
      "padding: 4px 10px max(8px, env(safe-area-inset-bottom))",
    ),
  );
  assert.ok(has(mediaRule(css, query, ".composer"), "padding: 8px"));
});

test("the lazy page scrolls its own document, not a locked chat shell", async () => {
  // base.css locks the chat's body (overflow: hidden, height: 100%); a page
  // that grows past the viewport has to undo both, or the lower task cards
  // and their Pause/Edit buttons cannot be reached.
  const css = await read("lazy.css");
  const page = rule(css, ".lazyPage");
  assert.ok(has(page, "height: auto"), page);
  assert.ok(has(page, "overflow: auto"), page);
});

test("a collapsed execution row is not clipped by the message's paint containment", async () => {
  const css = await read("reasoning.css");
  const toggle = rule(css, ".reasoning__toggle");
  assert.ok(has(toggle, "border-radius: var(--radius-md)"), toggle);
  // A negative margin hung the row outside the message box, whose
  // content-visibility clips; the left rounding disappeared with it.
  assert.ok(has(toggle, "margin-left: 0"), toggle);
});

test("a message with a wide table opts out of content-visibility clipping", async () => {
  const css = await read("chat.css");
  const msg = rule(css, ".msg");
  assert.ok(has(msg, "content-visibility: auto"), "messages keep the scroll optimisation");
  const table = rule(css, ".msg:has(.tableScroll)");
  assert.ok(has(table, "content-visibility: visible"), table);
});

test("a task card never lays its rows out wider than the card", async () => {
  // The card is a grid with one auto column, and the title is one nowrap line:
  // the column took its minimum from that title (~550px), every row - steps,
  // buttons - was laid out at that width, and `overflow: hidden` cut the right
  // part of the card off on a phone (~370 CSS px).
  const css = await read("lazy.css");
  const card = rule(css, ".taskCard");
  assert.ok(has(card, "grid-template-columns: minmax(0, 1fr)"), card);
  // Rows that wrap keep their place instead of starting at the left edge.
  assert.ok(has(mediaRule(css, "(max-width: 640px)", ".taskCard__actions .lazyMenu"), "margin-left: auto"));
});

test("the chips in the topbar keep their glyphs inside the pill", async () => {
  // The workdir chip was two bare glyphs, and on the phone they hung out of
  // the pill: 14px glyphs drawn at stroke 0.99px with a folder whose box sat
  // half a unit below centre, a chevron turned by `rotate(90deg)` (7x3.5px
  // against the folder's 10.5x8.75) and 12/10px padding that leaned left.
  const [layout, targets] = await Promise.all([read("layout.css"), read("targets.css")]);
  const chip = rule(layout, ".routeChip");
  assert.ok(has(chip, "overflow: hidden"), "a shrinking chip clips instead of spilling its glyphs");
  assert.ok(has(chip, "padding: 5px 12px"), "the pill is even on both sides");
  assert.ok(has(chip, "gap: 8px"), chip);
  assert.ok(has(chip, "flex: 0 1 auto"), chip);

  // Both glyphs sit in the same square box, whatever the path draws inside.
  for (const [css, selector] of [[targets, ".routeChip__icon"], [layout, ".routeChip__chevron"]]) {
    const box = rule(css, selector);
    assert.ok(has(box, "display: inline-flex"), `${selector}: ${box}`);
    assert.ok(has(box, "flex: 0 0 16px"), `${selector}: ${box}`);
    assert.ok(has(box, "width: 16px"), `${selector}: ${box}`);
    assert.ok(has(box, "height: 16px"), `${selector}: ${box}`);
    assert.ok(has(box, "align-items: center"), `${selector}: ${box}`);
    assert.ok(has(box, "justify-content: center"), `${selector}: ${box}`);
  }
  assert.doesNotMatch(rule(layout, ".routeChip__chevron"), /rotate/, "the chevron is drawn down, not turned");

  // The compact chip - whose text is gone - keeps the same even padding.
  assert.ok(has(rule(targets, ".routeChip.is-compact"), "padding: 5px 10px"));

  // The folder glyph spans y 5..19 and x 3..21: centred on (12, 12), so it
  // lines up with the chevron beside it, with a tab tall enough to read.
  const icons = await readFile(new URL("../apps/web_chat/js/ui/icons.js", import.meta.url), "utf8");
  const glyph = (name) => icons.match(new RegExp(`\\b${name}:\\s*"([^"]+)"`))?.[1];
  assert.equal(glyph("folder"), "M3 7a2 2 0 0 1 2-2h4.2l2 2.6H19a2 2 0 0 1 2 2V17a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2z");
  assert.equal(glyph("chevronDown"), "M6 9l6 6 6-6");
});

test("the folder popover shows the whole path instead of clipping it", async () => {
  // The popover was one flex row - Up, the path, Refresh, "Use this folder" -
  // and on a phone the path got ~100px of it, so the ellipsis cut the end:
  // the bar said "/root/Gri…", the one part a person reads to know where they
  // are. The path now owns a wrapping row of crumbs, the buttons a row of
  // their own, and the two forms are folded away.
  const css = await read("targets.css");

  const bar = rule(css, ".workdirBar");
  assert.ok(has(bar, "display: flex"), bar);
  assert.doesNotMatch(bar, /nowrap/, bar);

  const path = rule(css, ".workdirPath");
  assert.ok(has(path, "flex-wrap: wrap"), path);
  assert.ok(has(path, "min-width: 0"), path);
  assert.ok(has(path, "overflow-wrap: anywhere"), path);
  assert.doesNotMatch(path, /text-overflow:\s*ellipsis/, "the path is never cut: " + path);
  assert.doesNotMatch(path, /white-space:\s*nowrap/, "the path wraps instead of running off: " + path);

  // Each segment is whole and clickable; the folder shown is plain text.
  assert.ok(has(rule(css, ".workdirPath__crumb"), "display: inline-flex"));
  assert.ok(has(rule(css, ".workdirPath__sep"), "user-select: none"));
  assert.ok(has(rule(css, ".workdirPath__seg.is-current"), "font-weight: 600"));
  assert.ok(has(rule(css, "button.workdirPath__seg:hover,\nbutton.workdirPath__seg:focus-visible"), "background: var(--bg-3)"));

  // The buttons never squeeze the path: hint on its own line, primary right.
  const actions = rule(css, ".workdirActions");
  assert.ok(has(actions, "flex-wrap: wrap"), actions);
  assert.ok(has(rule(css, ".workdirHint"), "flex: 1 1 100%"));
  assert.ok(has(rule(css, ".workdirActions__use"), "margin-left: auto"));

  // The folder the chat works in is marked, and its button is not a question.
  assert.ok(has(rule(css, ".workdirRow.is-current .workdirRow__open"), "background: var(--bg-3)"));

  // The two forms are folded: the folder list is the reason for the popover.
  assert.ok(has(rule(css, ".workdirMore"), "border-top: 1px solid var(--line)"));
  assert.ok(has(rule(css, ".workdirMore__summary"), "cursor: pointer"));
  assert.ok(has(rule(css, ".workdirForm .field"), "flex: 1 1 180px"));
});

/** Every body the selector has in the matching media blocks, in order. */
function mediaRules(css, query, selector) {
  const escaped = selector.replace(/[.*+?^${}()|[\]\\]/g, "\\$&");
  const pattern = new RegExp(`(?:^|\\})\\s*${escaped}\\s*\\{([^}]*)\\}`, "gm");
  return mediaBlocks(css, query).flatMap((block) => [...block.matchAll(pattern)].map((match) => match[1]));
}

test("the folder popover opens under the bar on a phone, never off the screen", async () => {
  const css = await read("targets.css");
  const query = "(max-width: 720px)";
  // Declarations only: the comments below explain the two traps by name, and
  // reading them as CSS would make the "not fixed, not at the bottom" checks
  // pass for the wrong reason (and fail for the wrong one).
  const plain = (text) => text.replace(/\/\*[\s\S]*?\*\//g, "");
  const block = plain(mediaBlocks(css, query).join("\n"));

  // `.topbar` carries a `backdrop-filter` (styles/layout.css), and an element
  // with one is the containing block of its `position: fixed` children: the
  // bottom sheet measured `bottom: 0` against the bar's lower edge and hung
  // above the top of the screen (y = -281..50 on a 390x844 phone), leaving one
  // 50px strip of it visible. Both popovers hang from the bar and open down.
  const shared = /\.popover--target,\s*\.popover--workdir\s*\{([^}]*)\}/.exec(block);
  assert.ok(shared, "both popovers hang from the bar on a phone");
  const body = shared[1];
  assert.ok(has(body, "top: calc(100% + 6px)"), body);
  assert.ok(has(body, "left: 12px"), body);
  assert.ok(has(body, "right: 12px"), body);
  assert.ok(has(body, "width: auto"), body);
  assert.ok(has(body, "max-height: calc(100dvh - 80px)"), body);
  assert.ok(!has(body, "position: fixed"), body);

  // No popover of the bar is fixed or reaches for the bottom edge: that is
  // what put it behind the top of the screen.
  assert.ok(
    !/\.popover[^{},]*\{[^}]*position:\s*fixed/.test(block),
    "no popover is position: fixed inside a bar with a backdrop-filter",
  );
  for (const panel of [...mediaRules(plain(css), query, ".popover--workdir"), ...mediaRules(plain(css), query, ".popover--target")]) {
    assert.ok(!has(panel, "position: fixed"), panel);
    assert.ok(!has(panel, "bottom: 0"), panel);
  }

  // A column: the head, the path and the buttons stay where they are and one
  // scroll - the list - is what moves.
  const open = mediaRule(css, query, ".popover--workdir.is-open");
  assert.ok(has(open, "display: flex"), open);
  assert.ok(has(open, "flex-direction: column"), open);
  assert.ok(has(open, "overflow: hidden"), open);

  const list = mediaRule(css, query, ".popover--workdir .workdirList");
  assert.ok(has(list, "overflow-y: auto"), list);
  assert.ok(has(list, "min-height: 0"), list);

  // Three lines of crumbs at most, and then the path scrolls inside its box.
  assert.match(mediaRule(css, query, ".popover--workdir .workdirPath"), /max-height: calc\(3 \* 1\.5em \+ 12px\)/);
  // The one thing to press takes its own line under the path.
  assert.ok(has(mediaRule(css, query, ".popover--workdir .workdirActions__use"), "flex: 1 1 100%"));
});

test("the folder popover keeps every id the chat's code drives", async () => {
  const html = await readFile(new URL("../apps/web_chat/index.html", import.meta.url), "utf8");
  const popover = html.slice(html.indexOf('id="workdir-popover"'), html.indexOf('id="workdir-status"'));
  // The path, the actions and the forms are there under the ids js/main.js
  // hands to the picker - the redesign is markup, not a new contract.
  for (const id of [
    "workdir-up",
    "workdir-path",
    "workdir-copy",
    "workdir-hint",
    "workdir-reload",
    "workdir-use",
    "workdir-bookmarks",
    "workdir-list",
    "workdir-more",
    "workdir-new-form",
    "workdir-new",
    "workdir-path-form",
    "workdir-input",
  ]) {
    assert.ok(popover.includes(`id="${id}"`), id);
  }
  // The rare way through is folded, and both forms live inside it.
  assert.equal((popover.match(/<details/g) ?? []).length, 1);
  assert.equal((popover.match(/class="workdirForm"/g) ?? []).length, 2);
});

test("pressed message toggles rest without a fill or ring on hover and focus", async () => {
  const css = await read("chat.css");
  // Both settings (work mode and child messages outside) share the resting
  // treatment: the on state is the icon tint only. A persistent accent
  // background or inset ring reads as a stuck focus/hover remnant after a
  // click, so pressed hover/focus must not paint the box either - the
  // generic hover fill and the focus outline cover those states.
  const pressed = rule(css, '.msgAction[aria-pressed="true"]');
  assert.ok(has(pressed, "color: var(--accent)"), pressed);
  assert.ok(!has(pressed, "background:"), pressed);
  assert.ok(!has(pressed, "box-shadow:"), pressed);
  assert.equal(rule(css, '.msgAction[aria-pressed="true"]:hover'), "");
  assert.equal(rule(css, '.msgAction[aria-pressed="true"]:focus-visible'), "");
  const focused = rule(css, ".msgAction:focus-visible");
  assert.ok(has(focused, "outline: 2px solid var(--accent-line)"), focused);
  assert.ok(!has(focused, "background:"), focused);
});

test("the main agent's plates are pinned to the project blue in both themes", async () => {
  const css = await read("chat.css");
  // Header/final signature (marked by ui/author.js) and stream comments
  // (marked by the activity view on top-level badges only) share the blue.
  for (const selector of [".msg__author[data-main-agent=\"true\"]", ".msg__activityAuthor[data-main-agent=\"true\"]"]) {
    const body = rule(css, selector);
    assert.ok(has(body, "background: var(--author-main-bg) !important"), `${selector}: ${body}`);
    assert.ok(has(body, "color: var(--author-main-ink) !important"), `${selector}: ${body}`);
  }
  // The tokens exist in the dark palette and in both light palettes
  // (system preference and the explicit light choice).
  const tokens = await read("tokens.css");
  assert.equal((tokens.match(/--author-main-bg:/g) ?? []).length, 3);
  assert.equal((tokens.match(/--author-main-ink:/g) ?? []).length, 3);
  assert.ok(tokens.includes("--author-main-bg: rgb(139 140 255 / 30%)"));
  assert.equal((tokens.match(/--author-main-bg: rgb\(79 70 229 \/ 14%\)/g) ?? []).length, 2);
});
