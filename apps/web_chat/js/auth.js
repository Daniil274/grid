/**
 * The sign-in page: sign in, join with an invite link, or set a new password
 * from a one-time reset link.
 *
 * An invite link is `/login#invite=<code>`; a reset link is
 * `/login#reset=<code>`. The code travels in the fragment, which browsers
 * never send to a server, so it stays out of access logs and Referer headers;
 * the page reads it, then removes it from the address bar and history. The
 * server sets the session cookie on success and the page moves on to the chat.
 */

import { applyStoredTheme } from "./ui/theme.js";

applyStoredTheme();

const signIn = document.getElementById("sign-in");
const signUp = document.getElementById("sign-up");
const resetForm = document.getElementById("reset-password");

/** The one-time code from the address, removed from it at once. */
function takeCode(name) {
  const code = new URLSearchParams(location.hash.slice(1)).get(name);
  if (code) history.replaceState(null, "", location.pathname);
  return code;
}

async function post(url, body) {
  const response = await fetch(url, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(body),
  });
  if (response.ok) return;
  const payload = await response.json().catch(() => null);
  const detail = typeof payload?.detail === "string" ? payload.detail : null;
  if (response.status === 429) throw new Error(detail || "Too many attempts. Try again later.");
  throw new Error(detail || `Something went wrong (${response.status}). Try again.`);
}

/** Run *submit* for *form*, showing progress and any error in the form. */
function handle(form, submit, { redirect = "/" } = {}) {
  const error = form.querySelector(".authError");
  const button = form.querySelector("button[type=submit]");
  form.addEventListener("submit", async (event) => {
    event.preventDefault();
    error.hidden = true;
    button.disabled = true;
    try {
      await submit(new FormData(form));
      location.replace(redirect);
    } catch (failure) {
      error.textContent = failure.message;
      error.hidden = false;
      button.disabled = false;
    }
  });
}

handle(signIn, (data) =>
  post("/api/auth/login", { username: data.get("username").trim(), password: data.get("password") }),
);

const resetCode = takeCode("reset");
if (resetCode) {
  signIn.hidden = true;
  signUp.hidden = true;
  resetForm.hidden = false;
  document.getElementById("auth-lead").textContent = "Choose a new password. The link works once.";
  document.getElementById("foot-sign-in").hidden = true;
  document.getElementById("foot-sign-up").hidden = true;
  document.getElementById("foot-reset").hidden = false;
  handle(resetForm, (data) => {
    if (data.get("password") !== data.get("repeat")) throw new Error("The passwords differ.");
    return post("/api/auth/reset-password", {
      code: resetCode,
      password: data.get("password"),
    });
  }, { redirect: "/login" });
} else {
  const invite = takeCode("invite");
  if (invite) {
    signIn.hidden = true;
    signUp.hidden = false;
    document.getElementById("auth-lead").textContent = "You are invited. Choose a username and a password.";
    document.getElementById("foot-sign-in").hidden = true;
    document.getElementById("foot-sign-up").hidden = false;
    handle(signUp, (data) => {
      if (data.get("password") !== data.get("repeat")) throw new Error("The passwords differ.");
      return post("/api/auth/register", {
        invite,
        username: data.get("username").trim(),
        password: data.get("password"),
      });
    });
  }
}

document.querySelector("form:not([hidden]) input")?.focus();
