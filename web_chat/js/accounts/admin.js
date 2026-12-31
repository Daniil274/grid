/**
 * "Accounts": the admin's view of who may use the server (web_chat/accounts/http.py).
 *
 * Pending actions - what the operator's policy sent to review, from every
 * user's agents; an approval lets that exact action through once.
 * Users - role, state, turns today - with the two changes an admin makes:
 * role and disabled. Invites - a new one is shown once as a link, since only
 * its hash is stored; open ones can be revoked. The server enforces every rule
 * (the last admin stays, nobody disables themselves); refusals are shown as-is.
 */

import { h, replace } from "../lib/dom.js";
import { api } from "../net/api.js";
import { hideOverlay, showOverlay } from "../ui/overlay.js";
import { copyText } from "../ui/toast.js";
import { tokens } from "../lib/format.js";
import { buildLabel, buildTitle } from "./build-info.js";
import { PerfPanel } from "./perf.js";

const when = (seconds) => new Date(seconds * 1000).toLocaleString();
const SERVICE_LABELS = {
  embeddings: "Embeddings",
  policy_decisions: "Policy decisions",
  stt: "STT",
  tts: "TTS",
};
// Черновик формы (без секретов) можно пережить reload в localStorage; сам
// одноразовый код/ссылка — только в sessionStorage, никогда в localStorage.
const DRAFT_KEY = "grid.admin.inviteDraft";
const CREATED_KEY = "grid.admin.createdInvite";
const RESET_KEY = "grid.admin.createdReset";
const storageGet = (store, key) => { try { return JSON.parse(store.getItem(key) || "null"); } catch { return null; } };
const storageSet = (store, key, value) => { try { store.setItem(key, JSON.stringify(value)); } catch { /* storage unavailable */ } };
const storageDel = (store, key) => { try { store.removeItem(key); } catch { /* storage unavailable */ } };

export class AccountsDrawer {
  /**
   * @param {object} nodes drawer, backdrop, closeButton, refreshButton, reviews, users, invites, inviteForm, created, status, perf
   * @param {{currentUser: () => ?object}} options the signed-in admin
   */
  constructor(nodes, { currentUser }) {
    this.nodes = nodes;
    this.currentUser = currentUser;
    this.tiers = [];
    //: Provider presets an invite's key may be for: kind -> the name a person sees.
    this.kinds = {};
    //: The Server card's performance half: read while the drawer is open, stopped when it closes.
    this.perf = new PerfPanel({ root: nodes.perf });
    this._bind();
    document.addEventListener("grid:server-status", (event) => this._renderServer(event.detail));
  }

  async open() {
    this.nodes.drawer.classList.add("is-open");
    showOverlay(this.nodes.drawer);
    this.nodes.created.hidden = true;
    this._status("");
    // Reads on its own timer; opening the drawer is what starts it.
    this.perf.start();
    await this._load();
  }

  close() {
    this.nodes.drawer.classList.remove("is-open");
    hideOverlay(this.nodes.drawer);
    this.perf.stop();
  }

  _bind() {
    const { drawer, backdrop, closeButton, refreshButton, inviteForm } = this.nodes;
    refreshButton.addEventListener("click", () => {
      this._load();
      this.perf.refresh();
    });
    backdrop.addEventListener("click", () => this.close());
    closeButton.addEventListener("click", () => this.close());
    inviteForm.addEventListener("submit", (event) => {
      event.preventDefault();
      this._createInvite(new FormData(inviteForm));
    });
    inviteForm.elements.credential_kind?.addEventListener("change", () => this._showInviteKeyField());
    inviteForm.elements.role?.addEventListener("change", () => this._showInviteAccountType());
    inviteForm.elements.account_type?.addEventListener("change", () => this._showInviteServices());
    inviteForm.addEventListener("input", () => this._saveInviteDraft());
    inviteForm.addEventListener("change", () => { this._showInviteServices(); this._saveInviteDraft(); });
    this.nodes.restartButton.addEventListener("click", () => this._restart());
    document.addEventListener("keydown", (event) => {
      if (event.key === "Escape" && drawer.classList.contains("is-open")) this.close();
    });
  }

  _status(text, tone = "") {
    this.nodes.status.textContent = text;
    this.nodes.status.dataset.tone = tone;
  }

  /** Run a change, report a refusal, and show the lists as they are now. */
  async _act(change, done) {
    try {
      await change();
      if (done) this._status(done, "ok");
    } catch (error) {
      this._status(error.message, "error");
    }
    await this._load();
  }

  async _load() {
    const [reviews, users, invites, server, plans, credentialKinds] = await Promise.all([
      api.reviews(), api.adminUsers(), api.adminInvites(), api.adminServer(), api.adminTiers(),
      api.adminCredentialKinds(),
    ]);
    const names = new Map(users.map((user) => [user.id, user.username]));
    this.tiers = plans.tiers;
    this.kinds = credentialKinds.kinds ?? {};
    this._renderInviteTiers();
    this._renderInviteCredentialKinds();
    this._restoreInviteDraft();
    this._restoreCreatedInvite();
    this._restoreCreatedReset();
    this._renderReviews(reviews);
    this._renderUsers(users);
    this._renderInvites(invites, names);
    this._renderServer(server);
  }

  _renderServer(server) {
    const pending = ["preparing", "restarting"].includes(server.phase);
    this.nodes.restartButton.disabled = !server.enabled || pending;
    const build = buildLabel(server.build);
    if (this.nodes.build) {
      this.nodes.build.textContent = build;
      this.nodes.build.title = buildTitle(server.build);
      this.nodes.build.hidden = !build;
    }
    this.nodes.serverStatus.textContent = server.error || (server.recovery_errors
      ? "Some requests could not resume. Check the affected chats and the server log."
      : server.phase === "preparing" ? `Saving progress. Waiting for ${server.active_turns ?? 0} active request(s) and background work…`
      : server.phase === "restarting" ? "Restarting. Requests will resume automatically…"
      : server.enabled ? "Ready. Chats and sign-in sessions are preserved." : "Restart is unavailable in this server launch mode.");
  }

  async _restart() {
    if (!window.confirm("Restart the server? Active requests will save their current step and continue after restart.")) return;
    this.nodes.restartButton.disabled = true;
    try {
      const server = await api.restartServer();
      document.dispatchEvent(new CustomEvent("grid:server-status", { detail: server }));
    } catch (error) {
      this.nodes.serverStatus.textContent = error.message;
      this.nodes.restartButton.disabled = false;
    }
  }

  _renderReviews(reviews) {
    const decide = (review, decision) =>
      this._act(() => api.resolveReview(review.approval_id, decision), decision === "approve" ? "Approved" : "Denied");
    replace(
      this.nodes.reviews,
      reviews.length
        ? h(
            "table.adminTable",
            {},
            h("thead", {}, h("tr", {}, ["User", "Tool", "Why", "Asked", "Expires", ""].map((title) => h("th", { text: title })))),
            h(
              "tbody",
              {},
              reviews.map((review) =>
                h(
                  "tr",
                  {},
                  h("td", { text: review.username }),
                  h("td", {}, h("code", { text: review.tool })),
                  // Why the policy held it: the filter's route and what it matched.
                  h("td", { text: (review.reasons || []).join(", ") || "—" }),
                  h("td", { text: when(review.created_at) }),
                  h("td", { text: when(review.expires_at) }),
                  h(
                    "td.adminTable__actions",
                    {},
                    h("button.btn.btn--primary.btn--xs", { type: "button", text: "Approve", on: { click: () => decide(review, "approve") } }),
                    h("button.btn.btn--danger.btn--xs", { type: "button", text: "Deny", on: { click: () => decide(review, "deny") } }),
                  ),
                ),
              ),
            ),
          )
        : h("p.pane__empty", { text: "Nothing waits for review." }),
    );
  }

  /** The plan choice of the invite form: only when the config defines plans. */
  _renderInviteTiers() {
    const select = this.nodes.inviteForm.elements.tier;
    if (!select) return;
    select.closest(".field").hidden = !this.tiers.length;
    replace(select, h("option", { value: "", text: "default" }), this.tiers.map((tier) => h("option", { value: tier, text: tier })));
  }

  /** The key an invite may hand over: a provider's name, then its key. */
  _renderInviteCredentialKinds() {
    const select = this.nodes.inviteForm.elements.credential_kind;
    if (!select) return;
    const chosen = select.value;
    const kinds = Object.entries(this.kinds);
    select.closest(".field").hidden = !kinds.length;
    replace(
      select,
      h("option", { value: "", text: "No key" }),
      kinds.map(([kind, label]) => h("option", { value: kind, text: label, selected: kind === chosen })),
    );
    this._showInviteKeyField();
  }

  /** The key field appears only with a provider chosen: a key without one means nothing. */
  _showInviteKeyField() {
    const form = this.nodes.inviteForm;
    const field = form.querySelector("#admin-invite-key-field");
    const secret = form.elements.credential_secret;
    if (!field || !secret) return;
    const wanted = Boolean(form.elements.credential_kind?.value);
    field.hidden = !wanted;
    secret.disabled = !wanted;
    if (!wanted) secret.value = "";
  }

  _tierSelect(user) {
    return h(
      "select.control.control--sm",
      {
        "aria-label": `Plan of ${user.username}`,
        on: { change: (event) => this._act(() => api.updateUser(user.id, { tier: event.target.value }), `${user.username} is on ${event.target.value || "the default plan"}`) },
      },
      h("option", { value: "", text: "default", selected: !user.tier }),
      this.tiers.map((tier) => h("option", { value: tier, text: tier, selected: user.tier === tier })),
    );
  }

  _renderUsers(users) {
    const me = this.currentUser()?.id;
    replace(
      this.nodes.users,
      h(
        "table.adminTable",
        {},
        h("thead", {}, h("tr", {}, ["User", "Role", ...(this.tiers.length ? ["Plan"] : []), "State", "Turns today", "Tokens today", ""].map((title) => h("th", { text: title })))),
        h(
          "tbody",
          {},
          users.map((user) => {
            const otherRole = user.role === "admin" ? "user" : "admin";
            return h(
              "tr",
              { class: user.disabled ? "is-muted" : "" },
              h("td", {}, h("strong", { text: user.username }), user.id === me ? h("span.adminTable__you", { text: " (you)" }) : null),
              h("td", { text: user.account_type === "tester" ? "user (tester)" : user.role }),
              this.tiers.length ? h("td", {}, user.role === "admin" ? h("span", { text: "admin" }) : this._tierSelect(user)) : null,
              h("td", { text: user.disabled ? "disabled" : "active" }),
              h("td", { text: String(user.turns_today ?? 0) }),
              h("td", { text: tokens(user.tokens_today ?? 0) || "0" }),
              h(
                "td.adminTable__actions",
                {},
                h("button.btn.btn--ghost.btn--xs", {
                  type: "button",
                  text: `Make ${otherRole}`,
                  on: { click: () => this._act(() => api.updateUser(user.id, { role: otherRole }), `${user.username} is now ${otherRole === "admin" ? "an admin" : "a user"}`) },
                }),
                h("button.btn.btn--ghost.btn--xs", {
                  type: "button",
                  text: "Reset password",
                  on: { click: () => this._createPasswordReset(user) },
                }),
                user.id === me
                  ? null
                  : h("button.btn.btn--ghost.btn--xs", {
                      type: "button",
                      text: user.disabled ? "Enable" : "Disable",
                      on: {
                        click: () =>
                          this._act(
                            () => api.updateUser(user.id, { disabled: !user.disabled }),
                            `${user.username} ${user.disabled ? "enabled" : "disabled"}`,
                          ),
                      },
                    }),
              ),
            );
          }),
        ),
      ),
    );
  }

  _renderInvites(invites, names) {
    const now = Date.now() / 1000;
    const state = (invite) =>
      invite.used_at ? `used by ${names.get(invite.used_by) ?? "a removed user"}` : invite.expires_at <= now ? "expired" : "open";
    // What may be said about the key an invite hands over: its provider and the hint, never the key.
    const keyBadge = (invite) =>
      invite.credential_hint
        ? h("span.statusChip", { dataset: { status: "active" }, title: `provider ${invite.credential_kind}`, text: invite.credential_hint })
        : h("span", { text: "—" });
    replace(
      this.nodes.invites,
      invites.length
        ? h(
            "table.adminTable",
            {},
            h("thead", {}, h("tr", {}, ["Note", "Role", ...(this.tiers.length ? ["Plan"] : []), "Services", "Key", "Valid until", "State", ""].map((title) => h("th", { text: title })))),
            h(
              "tbody",
              {},
              invites.map((invite) =>
                h(
                  "tr",
                  { class: state(invite) === "open" ? "" : "is-muted" },
                  h("td", { text: invite.note || "-" }),
                  h("td", { text: invite.account_type === "tester" ? "user (tester)" : invite.role }),
                  this.tiers.length ? h("td", { text: invite.tier || "default" }) : null,
                  h("td", { text: (invite.services || []).map((name) => SERVICE_LABELS[name] || name).join(", ") || "—" }),
                  h("td", {}, keyBadge(invite)),
                  h("td", { text: when(invite.expires_at) }),
                  h("td", { text: state(invite) }),
                  h(
                    "td.adminTable__actions",
                    {},
                    invite.used_at
                      ? null
                      : h("button.btn.btn--ghost.btn--xs", {
                          type: "button",
                          text: "Revoke",
                          on: { click: () => this._act(() => api.revokeInvite(invite.id), "Invite revoked") },
                        }),
                  ),
                ),
              ),
            ),
          )
        : h("p.pane__empty", { text: "No invites yet." }),
    );
  }

  _showInviteAccountType() {
    const form = this.nodes.inviteForm;
    const role = form.elements.role?.value;
    const select = form.elements.account_type;
    if (!select) return;
    const locked = role === "admin";
    select.disabled = locked;
    if (locked) select.value = "";
    select.closest(".field").hidden = locked;
    this._showInviteServices();
  }

  _showInviteServices() {
    const form = this.nodes.inviteForm;
    const field = form.querySelector("#admin-invite-services-field");
    const tester = form.elements.account_type?.value === "tester";
    if (!field) return;
    field.hidden = !tester;
    for (const box of field.querySelectorAll("input[type=checkbox]")) {
      box.disabled = !tester;
      if (!tester) box.checked = false;
    }
  }

  /** Save only non-secret invite form fields; never save code/secret. */
  _saveInviteDraft() {
    const form = this.nodes.inviteForm;
    const services = [...form.querySelectorAll('input[name=services]:checked')].map((box) => box.value);
    storageSet(localStorage, DRAFT_KEY, {
      role: form.elements.role?.value || "user",
      account_type: form.elements.account_type?.value || "",
      services,
      tier: form.elements.tier?.value || "",
      days: form.elements.days?.value || "7",
      note: form.elements.note?.value || "",
      credential_kind: form.elements.credential_kind?.value || "",
    });
  }

  _restoreInviteDraft() {
    const draft = storageGet(localStorage, DRAFT_KEY);
    if (!draft) return;
    const form = this.nodes.inviteForm;
    if (form.elements.role && draft.role) form.elements.role.value = draft.role;
    if (form.elements.account_type) form.elements.account_type.value = draft.account_type || "";
    if (form.elements.tier && draft.tier) form.elements.tier.value = draft.tier;
    if (form.elements.days && draft.days) form.elements.days.value = draft.days;
    if (form.elements.note && draft.note) form.elements.note.value = draft.note;
    if (form.elements.credential_kind && draft.credential_kind) form.elements.credential_kind.value = draft.credential_kind;
    const chosen = new Set(draft.services || []);
    for (const box of form.querySelectorAll('input[name=services]')) box.checked = chosen.has(box.value);
    this._showInviteAccountType();
    this._showInviteKeyField();
  }

  _showCreated(entry, kind) {
    if (!entry) return;
    replace(
      this.nodes.created,
      h("p.field__hint", {
        text: kind === "reset"
          ? "Send this one-time password reset link. It works once and expires in 30 days; every session is signed out."
          : "Send this link to the person you invite. It is shown only now.",
      }),
      entry.note ? h("p.field__hint", { text: entry.note }) : null,
      h(
        "div.inviteLink",
        {},
        h("code.inviteLink__url", { text: entry.link }),
        h("button.btn.btn--primary.btn--xs", { type: "button", text: "Copy", on: { click: () => copyText(entry.link, kind === "reset" ? "Reset link copied" : "Invite link copied") } }),
      ),
    );
    this.nodes.created.hidden = false;
  }

  _restoreCreatedInvite() {
    const saved = storageGet(sessionStorage, CREATED_KEY);
    if (!saved) return;
    if (saved.expires_at && saved.expires_at * 1000 <= Date.now()) {
      storageDel(sessionStorage, CREATED_KEY);
      return;
    }
    this._showCreated(saved, "invite");
  }

  _restoreCreatedReset() {
    const saved = storageGet(sessionStorage, RESET_KEY);
    if (!saved) return;
    if (saved.expires_at && saved.expires_at * 1000 <= Date.now()) {
      storageDel(sessionStorage, RESET_KEY);
      return;
    }
    this._showCreated(saved, "reset");
  }

  async _createPasswordReset(user) {
    if (!window.confirm(`Create a one-time password reset link for ${user.username}?`)) return;
    try {
      const response = await fetch(`/api/admin/users/${encodeURIComponent(user.id)}/password-reset`, {
        method: "POST",
        credentials: "same-origin",
        headers: { "Content-Type": "application/json" },
        body: "{}",
      });
      const body = await response.json().catch(() => null);
      if (!response.ok) throw new Error(body?.detail || `Could not create reset (${response.status})`);
      const entry = { link: `${location.origin}${body.link || `/login#reset=${body.code}`}`, expires_at: body.expires_at, note: `One-time reset for ${user.username} (expires ${when(body.expires_at)}).` };
      storageSet(sessionStorage, RESET_KEY, entry);
      this._showCreated(entry, "reset");
      this._status(`Password reset created for ${user.username}`, "ok");
    } catch (error) {
      this._status(error.message, "error");
    }
  }

  async _createInvite(data) {
    let invite = null;
    // The key never comes back: it is sealed for the invited person's vault alone.
    const credentialKind = String(data.get("credential_kind") ?? "");
    const credentialSecret = credentialKind ? String(data.get("credential_secret") ?? "").trim() : "";
    const accountType = String(data.get("account_type") ?? "");
    const services = accountType === "tester" ? data.getAll("services").map(String) : [];
    await this._act(async () => {
      invite = await api.createInvite({
        role: data.get("role"),
        account_type: accountType,
        services,
        tier: String(data.get("tier") ?? ""),
        days: Number(data.get("days")),
        note: String(data.get("note") ?? "").trim(),
        credential_kind: credentialKind,
        credential_secret: credentialSecret,
      });
    });
    if (!invite) return;
    const link = `${location.origin}/login#invite=${invite.code}`;
    const note = (invite.credential_hint
      ? `It also hands over the key ${invite.credential_hint}`
        + (invite.credential_note ? ` (${invite.credential_note})` : "") + ". "
      : "")
      + (services.length ? `Tester services: ${services.map((name) => SERVICE_LABELS[name] || name).join(", ")}.` : "");
    const entry = { link, expires_at: invite.expires_at, note };
    // Одноразовая ссылка переживает reload вкладки, но не хранится в localStorage.
    storageSet(sessionStorage, CREATED_KEY, entry);
    this._showCreated(entry, "invite");
    this.nodes.inviteForm.reset();
    this._showInviteAccountType();
    this._showInviteKeyField();
    storageDel(localStorage, DRAFT_KEY);
  }
}
