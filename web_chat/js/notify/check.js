/**
 * What this browser can do about a system notification, said plainly.
 *
 * The chat itself announces a finished answer quietly when it cannot notify -
 * once, and in the tab, where nobody looks after the fact. This page is the
 * place to ask the same questions on the phone that should be buzzing: every
 * answer is printed, none of them is inferred, and "Send a test notification"
 * goes through exactly the path the chat uses (the page's own constructor,
 * then the service worker, web_chat/js/ui/alerts.js).
 */

import { notificationProblem, registerWorker } from "../ui/alerts.js";

const list = document.querySelector("#checks");
const verdict = document.querySelector("#verdict");
const report = document.querySelector("#report");
const result = document.querySelector("#result");
const lines = [];

const OK = "ok";
const WARN = "warn";
const FAIL = "fail";

/** One line of the answer: what was asked, and the browser's own reply. */
function check(state, title, detail) {
  const row = document.createElement("li");
  row.className = `checkRow is-${state}`;
  const mark = document.createElement("span");
  mark.className = "checkRow__mark";
  mark.textContent = state === OK ? "✓" : state === WARN ? "!" : "✗";
  const text = document.createElement("span");
  text.className = "checkRow__text";
  const name = document.createElement("strong");
  name.textContent = title;
  const note = document.createElement("span");
  note.textContent = detail ? ` ${detail}` : "";
  text.append(name, note);
  row.append(mark, text);
  list.append(row);
  lines.push(`${state === OK ? "ok  " : state === WARN ? "warn" : "FAIL"} ${title}${detail ? `: ${detail}` : ""}`);
}

const secure = globalThis.isSecureContext;

/** Ask everything again, from the top: the buttons may have changed the answers. */
async function run() {
  list.replaceChildren();
  lines.length = 0;

  check(
    secure === false ? FAIL : OK,
    "Secure address",
    `${location.protocol}//${location.host}${secure === false ? " — notifications and service workers need https:// or localhost" : ""}`,
  );

  const hasApi = "Notification" in globalThis;
  check(hasApi ? OK : FAIL, "Notification API", hasApi ? `constructor ${typeof globalThis.Notification}` : "absent — this browser has none here");

  const permission = globalThis.Notification?.permission ?? "none";
  check(
    permission === "granted" ? OK : permission === "default" ? WARN : FAIL,
    "Permission",
    permission === "granted"
      ? "granted"
      : permission === "default"
        ? "not asked yet — press “Ask for permission”"
        : permission === "denied"
          ? "denied — allow notifications for this site in the browser settings"
          : "this browser cannot ask",
  );

  const hasWorker = "serviceWorker" in navigator;
  check(hasWorker ? OK : FAIL, "Service worker support", hasWorker ? "" : "absent");

  let registration = null;
  if (hasWorker) {
    try {
      registration = await registerWorker();
    } catch {
      registration = null;
    }
    const canShow = Boolean(registration?.showNotification);
    check(
      canShow ? OK : FAIL,
      "Service worker registered",
      registration
        ? `${registration.scope}${canShow ? "" : " — this registration cannot show notifications"}`
        : "not registered — /sw.js did not load (the server needs a restart after an update)",
    );
  }

  try {
    const response = await fetch("/manifest.webmanifest", { cache: "no-store" });
    const manifest = response.ok ? await response.json() : null;
    check(
      manifest ? OK : FAIL,
      "Installable manifest",
      manifest ? `${manifest.name} · ${manifest.display}` : `HTTP ${response.status} — an iPhone cannot install Grid, so it cannot notify`,
    );
  } catch (error) {
    check(FAIL, "Installable manifest", error.message);
  }

  const standalone =
    globalThis.matchMedia?.("(display-mode: standalone)")?.matches || globalThis.navigator?.standalone === true;
  check(
    standalone ? OK : WARN,
    "Installed app",
    standalone
      ? "opened as an installed app"
      : "opened in a browser tab — an iPhone notifies only from the Home Screen",
  );

  const problem = notificationProblem({ Notifier: globalThis.Notification });
  verdict.textContent = problem ?? "This browser can show a system notification. Press “Send a test notification”.";
  verdict.dataset.state = problem ? "fail" : "ok";

  report.textContent = [
    `Grid notifications check · ${new Date().toISOString()}`,
    `agent: ${navigator.userAgent}`,
    ...lines,
  ].join("\n");
}

document.querySelector("#ask").addEventListener("click", async () => {
  result.textContent = "";
  try {
    const answer = await globalThis.Notification?.requestPermission?.();
    result.textContent = `The browser answered: ${answer ?? "nothing"}`;
  } catch (error) {
    result.textContent = `The browser refused to ask: ${error.message}`;
  }
  await run();
});

document.querySelector("#show").addEventListener("click", async () => {
  const title = "Grid";
  const body = "If this is not in the notification shade, the browser refused it.";
  const tag = `check-${Date.now()}`;
  const options = { body, tag, renotify: true, icon: "/static/apple-touch-icon.png", data: { contextId: null } };
  try {
    new globalThis.Notification(title, options);
    result.textContent = "Shown by the page's own constructor.";
    return;
  } catch {
    // Chrome on Android, and an iPhone: only the worker can show it.
  }
  try {
    const registration = await registerWorker();
    if (!registration?.showNotification) throw new Error("no service worker registration");
    await registration.showNotification(title, options);
    result.textContent = "Shown through the service worker.";
  } catch (error) {
    result.textContent = `Nothing could be shown: ${error.message}`;
  }
});

document.querySelector("#copy").addEventListener("click", async () => {
  try {
    await navigator.clipboard.writeText(report.textContent);
    result.textContent = "The report is copied.";
  } catch {
    result.textContent = "The browser blocked the clipboard; select the report below instead.";
  }
});

void run();
