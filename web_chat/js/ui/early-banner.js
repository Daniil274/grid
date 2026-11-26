/**
 * The one-time notice of the site's early version.
 *
 * It is shown once per user: the server keeps the fact in its database
 * (`show_early_notice` in /api/chat/bootstrap, `POST /api/auth/early-notice-seen`
 * to record it), so it does not come back on the next load, in another browser
 * or after the local storage is cleared. The same notice points at the bug
 * button - the one place where a bug, an idea or a wish can be filed.
 */

import { h, icon, replace } from "../lib/dom.js";
import { api } from "../net/api.js";
import { ICONS } from "./icons.js";
import { openBugReport } from "./report-dialog.js";

const TEXT =
  "Сайт находится в ранней версии — разработчик и агенты будут признательны за помощь в его улучшении "
  + "с помощью функции «Сообщить о баге» (иконка жука в сайдбаре и на страницах сайта), "
  + "через которую также можно отправить пожелания и идеи.";

/** Whether the server has already recorded the notice as seen (one call a visit). */
let recorded = false;

/** Record the notice as seen; a failure leaves the flag alone, so it is asked again. */
function markSeen() {
  if (recorded) return;
  recorded = true;
  api.markEarlyNoticeSeen().catch(() => {
    recorded = false; // offline or refused: the next visit asks again
  });
}

/**
 * Draw the notice from the server's flag; hide it for everybody else.
 *
 * @param {object} options
 * @param {HTMLElement} options.container the banner slot in index.html
 * @param {boolean} options.shown the user's `show_early_notice`
 * @param {{set: (state: object) => void}} [options.store] told when it is dismissed
 */
export function renderEarlyBanner({ container, shown, store }) {
  if (!container) return null;
  container.hidden = !shown;
  if (!shown) {
    replace(container);
    return null;
  }

  const hide = () => {
    container.hidden = true;
    replace(container);
    store?.set?.({ showEarlyNotice: false });
  };

  const report = h(
    "button.btn.btn--ghost.btn--xs.earlyBanner__action",
    {
      type: "button",
      on: {
        click: () => {
          markSeen();
          hide();
          openBugReport();
        },
      },
    },
    icon(ICONS.bug, { size: 14 }),
    "Сообщить о баге / идее",
  );
  const understood = h("button.btn.btn--ghost.btn--xs.earlyBanner__action", {
    type: "button",
    text: "Понятно",
    on: {
      click: () => {
        markSeen();
        hide();
      },
    },
  });

  replace(
    container,
    h("div.referenceBanner__body", {},
      h("div.referenceBanner__head", {},
        h("strong", { text: "Ранняя версия" }),
        h("span.referenceBanner__badge", { text: "beta" }),
      ),
      h("p.referenceBanner__text", { text: TEXT }),
    ),
    h("div.earlyBanner__actions", {}, report, understood),
  );

  // Shown is enough: the flag is recorded now, so a reload does not ask twice.
  markSeen();
  return container;
}
