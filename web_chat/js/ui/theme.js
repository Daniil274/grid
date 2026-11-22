/**
 * Theme control: system, light, dark.
 *
 * "System" is the default and stamps nothing on the root, so the stylesheet's
 * `prefers-color-scheme` block decides. An explicit choice stamps
 * `data-theme` and wins in both directions.
 */

const STORAGE_KEY = "grid.theme";
const CYCLE = ["system", "light", "dark"];
const LABEL = { system: "Theme: system", light: "Theme: light", dark: "Theme: dark" };

/* The browser's own chrome (address/status bar) follows the palette too: the
 * `theme-color` meta is the top of the page in each theme. */
const BAR = { dark: "#041020", light: "#f5f6fb" };
const LIGHT_QUERY = "(prefers-color-scheme: light)";

const read = () => {
  try {
    const stored = localStorage.getItem(STORAGE_KEY);
    return CYCLE.includes(stored) ? stored : "system";
  } catch {
    return "system"; // a browser that refuses storage still gets the system palette
  }
};

/** The palette a `system` choice resolves to, for things CSS cannot repaint. */
function systemTheme() {
  try {
    return globalThis.matchMedia?.(LIGHT_QUERY)?.matches ? "light" : "dark";
  } catch {
    return "dark"; // a browser without matchMedia keeps the default palette
  }
}

function paintBar(theme) {
  const meta = document.querySelector?.('meta[name="theme-color"]');
  if (meta) meta.setAttribute("content", BAR[theme === "system" ? systemTheme() : theme]);
}

/* The palette itself follows the system live through the stylesheet. Only the
 * meta colour needs a listener, and only one per page. */
let watching = false;
function watchSystem() {
  if (watching) return;
  const query = globalThis.matchMedia?.(LIGHT_QUERY);
  if (!query?.addEventListener) return;
  watching = true;
  query.addEventListener("change", () => paintBar(read()));
}

function apply(theme) {
  if (theme === "system") delete document.documentElement.dataset.theme;
  else document.documentElement.dataset.theme = theme;
  paintBar(theme);
  watchSystem();
}

/** Apply the stored choice on a page that shows no toggle (the sign-in page). */
export function applyStoredTheme() {
  apply(read());
}

export function createThemeToggle(button) {
  let theme = read();
  apply(theme);

  const sync = () => {
    button.title = LABEL[theme];
    button.setAttribute("aria-label", LABEL[theme]);
    button.dataset.theme = theme;
  };

  button.addEventListener("click", () => {
    theme = CYCLE[(CYCLE.indexOf(theme) + 1) % CYCLE.length];
    try {
      localStorage.setItem(STORAGE_KEY, theme);
    } catch {
      /* The page still switches; only the choice is not remembered. */
    }
    apply(theme);
    sync();
  });

  sync();
}
