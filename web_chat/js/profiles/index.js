/**
 * Панель профилей моделей: единственный публичный вход — initProfiles().
 *
 * Читает GET /api/model-profiles, рисует выбор готовых и личных профилей,
 * административные типы/цепочки/tiers Orchestrate и встроенное управление
 * ключами/авторизацией. Пользовательский PUT несёт только {active, personal},
 * административный — только {types, profiles, orchestrate}. После каждого
 * успешного ответа сервера на window отправляется событие grid:profile-ready.
 */

import { h } from "../lib/dom.js";
import { api as defaultPlanApi } from "../net/api.js";
import { showOverlay, hideOverlay } from "../ui/overlay.js";
import { profilesApi } from "./api.js";
import {
  activePayload,
  addModel,
  addTier as addTierModel,
  addType as addTypeModel,
  adminPayload,
  clone,
  createPersonalProfile,
  draftFromSnapshot,
  firstProfileId,
  hasWorkingProfile,
  moveModel,
  normalizeProfileMap,
  normalizeModelProfiles,
  removeModel,
  removeTier as removeTierModel,
  removeType as removeTypeModel,
  sameData,
  slugify,
  uniqueId,
  userPayload,
  validateAdminDraft,
} from "./model.js";
import { renderProfiles } from "./view.js";

/** Backend ids are ASCII [A-Za-z0-9_.-]; keep names simple and predictable. */
const safeId = (value) => String(value ?? "")
  .toLowerCase()
  .replace(/[^a-z0-9_.-]+/g, "-")
  .replace(/^[-_.]+|[-_.]+$/g, "");

function resolveElement(target) {
  if (!target) return null;
  if (typeof target === "string") {
    if (typeof document === "undefined") return null;
    if (typeof document.querySelector === "function") return document.querySelector(target);
    if (typeof document.getElementById === "function") return document.getElementById(target);
    return null;
  }
  return target;
}

/** Собственный drawer, если интегратор не передал готовую разметку. */
function createAutoDrawer() {
  if (typeof document === "undefined" || !document.body) return null;
  const closeButton = h("button.iconBtn.profilesDrawer__close", {
    type: "button",
    "aria-label": "Close",
    text: "×",
  });
  const root = h("div.pane.profiles");
  const status = h("span.drawer__status.profilesDrawer__status");
  const backdrop = h("div.drawer__backdrop.profilesDrawer__backdrop");
  const drawer = h(
    "div.drawer.drawer--simple.profilesDrawer",
    { id: "profiles", role: "dialog", "aria-label": "Models & profiles" },
    backdrop,
    h(
      "div.drawer__panel",
      {},
      h(
        "header.drawer__head",
        {},
        h(
          "div",
          {},
          h("h2", { text: "Models & profiles" }),
          h("p", { text: "Built-in and personal model profiles, model types, Orchestrate tiers and provider keys." }),
        ),
        closeButton,
      ),
      h("div.drawer__body", {}, root),
      h("footer.drawer__foot", {}, status),
    ),
  );
  document.body.append(drawer);
  return { drawer, backdrop, closeButton, root, status };
}

export class ProfilesController {
  constructor(options = {}) {
    this.api = options.api ?? profilesApi;
    this.planApi = options.planApi ?? defaultPlanApi;
    this.hostWindow = options.hostWindow ?? (typeof globalThis.window !== "undefined" ? globalThis.window : null);

    let root = resolveElement(options.root);
    let drawer = resolveElement(options.drawer);
    let backdrop = resolveElement(options.backdrop);
    let closeButton = resolveElement(options.closeButton);
    let status = resolveElement(options.status);
    let auto = null;
    if (!root) {
      auto = createAutoDrawer();
      if (auto) {
        root = auto.root;
        drawer = drawer ?? auto.drawer;
        backdrop = backdrop ?? auto.backdrop;
        closeButton = closeButton ?? auto.closeButton;
        status = status ?? auto.status;
      }
    }
    this.root = root;
    this.drawer = drawer;
    this.backdrop = backdrop;
    this.closeButton = closeButton;
    this.openButton = resolveElement(options.openButton);
    this.externalStatus = status;
    this._internalStatus = null;
    this._loadPromise = null;
    this._autoDrawer = Boolean(auto);
    // Отдельные очереди сохранения: активный выбор, личный и админский
    // черновики не блокируют и не перетирают друг друга.
    this._activePromise = null;
    this._activeWanted = false;
    this._activeEpoch = 0;
    this._activeSaving = false;
    this._userPromise = null;
    this._userWanted = false;
    this._userSaving = false;
    this._adminPromise = null;
    this._adminWanted = false;
    this._adminSaving = false;
    this._userEditGen = 0;

    this.state = {
      snapshot: null,
      draft: null,
      loading: false,
      saving: false,
      savingUser: false,
      savingAdmin: false,
      savingActive: false,
      error: "",
      status: "",
      tone: "",
      plan: null,
      planError: "",
      ready: false,
      section: "active",
      profileTab: "",
    };

    for (const method of [
      "open", "close", "reload", "load", "setActive", "createPersonal", "renameProfile",
      "toggleProvider", "addChain", "moveChain", "removeChain", "removePersonal",
      "addBuiltinProfile", "addType", "renameType", "removeType", "setOrchestrateDefault",
      "addTier", "setTierType", "removeTier", "saveUser", "saveAdmin", "save", "credentialAct",
      "addPersonalConnection",
      "showSection", "selectProfileTab", "isDirty", "discard",
      "setStatus", "afterRender",
    ]) {
      this[method] = this[method].bind(this);
    }

    this._bind();
    this.state.loading = Boolean(options.autoLoad !== false);
    this._render();
    this.ready = options.autoLoad === false ? Promise.resolve(null) : this.load();
  }

  /** События открытия/закрытия и внешняя кнопка запуска. */
  _bind() {
    if (this.openButton) this.openButton.addEventListener("click", () => this.open());
    if (this.backdrop) this.backdrop.addEventListener("click", this.close);
    if (this.closeButton) this.closeButton.addEventListener("click", this.close);
    const onOpen = (event) => this._onOpenProfiles(event);
    if (typeof document !== "undefined" && typeof document.addEventListener === "function") {
      document.addEventListener("keydown", (event) => {
        if (event.key === "Escape" && this.isOpen()) this.close();
      });
      document.addEventListener("grid:open-profiles", onOpen);
    }
    if (this.hostWindow?.addEventListener) {
      // Событие может прийти и из window, и всплыть туда из document:
      // один и тот же объект события обрабатываем один раз.
      this.hostWindow.addEventListener("grid:open-profiles", onOpen);
      // Защита от закрытия/перезагрузки страницы с несохранёнными правками.
      this._onBeforeUnload = (event) => {
        if (!this.isDirty("admin") && !this.isDirty("user")) return undefined;
        if (event) {
          try { event.preventDefault?.(); } catch { /* минимальный DOM */ }
          try { event.returnValue = ""; } catch { /* только чтение */ }
        }
        return "";
      };
      this.hostWindow.addEventListener("beforeunload", this._onBeforeUnload);
    }
  }

  _onOpenProfiles(event) {
    if (!event || event === this._lastOpenEvent) return;
    this._lastOpenEvent = event;
    const detail = event.detail;
    const section = typeof detail === "string" ? detail : detail?.section;
    void this.open({ section });
  }

  isOpen() {
    return Boolean(this.drawer?.classList.contains("is-open"));
  }

  /**
   * Открыть панель. detail.section адресует раздел (active | profiles |
   * types | orchestrate); без него открывается выбор активного профиля.
   * После отрисовки раздел получает фокус и прокручивается к нему.
   */
  open(detail = {}) {
    const section = typeof detail === "string" ? detail : detail?.section ?? "";
    const resolved = this._resolveSection(section);
    if (resolved.ok) this.state.section = resolved.section;
    if (this.drawer) {
      this.drawer.classList.add("is-open");
      try {
        if (typeof showOverlay === "function") showOverlay(this.drawer);
      } catch {
        /* минимальный DOM тестов без layout */
      }
    }
    this._render();
    if (!this.state.snapshot) {
      return this.load().then(() => {
        if (this.state.snapshot) {
          if (resolved.ok) this.state.section = resolved.section;
          this._focusSection(section);
        }
        return this.state.snapshot;
      });
    }
    this._focusSection(section);
    return Promise.resolve(this.state.snapshot);
  }

  _resolveSection(rawSection) {
    const section = String(rawSection ?? "").trim().toLowerCase();
    const requested = section || "active";
    const targets = {
      active: [".profiles__section--active", ".profiles__activeSelect"],
      profiles: [".profiles__section--builtin", ".profilesCard__name"],
      types: [".profiles__section--types", ".profilesTypeRow__label"],
      orchestrate: [".profiles__section--orchestrate", ".profilesOrchestrate__default"],
    };
    if (!targets[requested]) {
      return { ok: false, error: `Unknown Model profiles section: ${rawSection}` };
    }
    const adminOnly = requested === "profiles" || requested === "types" || requested === "orchestrate";
    if (adminOnly && !this.state.snapshot?.admin) {
      return {
        ok: false,
        error: "Model types and server defaults are available only to an administrator.",
      };
    }
    return { ok: true, section: requested, targets: targets[requested] };
  }

  _focusSection(rawSection) {
    const resolved = this._resolveSection(rawSection);
    if (!resolved.ok) {
      this._setStatus(resolved.error, "error");
      return false;
    }
    const requested = resolved.section;
    const [sectionSelector, controlSelector] = resolved.targets;
    const node = this.root?.querySelector?.(sectionSelector);
    if (!node) {
      this._setStatus(`Model profiles section is unavailable: ${requested}`, "error");
      return false;
    }
    this.state.section = requested;
    const control = node.querySelector?.(controlSelector)
      ?? node.querySelector?.("input")
      ?? node.querySelector?.("select")
      ?? node.querySelector?.("button")
      ?? node;
    try {
      node.setAttribute?.("tabindex", "-1");
      control.focus?.({ preventScroll: true });
    } catch {
      try { control.focus?.(); } catch { /* минимальный DOM без focus */ }
    }
    try {
      node.scrollIntoView?.({ behavior: "smooth", block: "start" });
    } catch {
      try { node.scrollIntoView?.(); } catch { /* минимальный DOM без прокрутки */ }
    }
    return true;
  }

  /** Показать/сфокусировать раздел панели: active | profiles | types | orchestrate. */
  showSection(rawSection) {
    const resolved = this._resolveSection(rawSection);
    if (!resolved.ok) {
      this._setStatus(resolved.error, "error");
      return false;
    }
    const changed = this.state.section !== resolved.section;
    this.state.section = resolved.section;
    if (changed) this._render();
    return this._focusSection(resolved.section);
  }

  /** Выбрать вкладку профиля по id (для view). */
  selectProfileTab(rawId) {
    const id = String(rawId ?? "").trim();
    if (!id) {
      this.state.profileTab = "";
      this._render();
      return "";
    }
    const draft = this.state.draft;
    if (!draft || (!draft.personal?.[id] && !draft.profiles?.[id])) {
      this._setStatus(`Unknown profile: ${rawId}`, "error");
      return null;
    }
    this.state.profileTab = id;
    this._render();
    return id;
  }

  /** Есть ли несохранённые правки независимой секции admin или user. */
  isDirty(kind) {
    const snapshot = this.state.snapshot;
    const draft = this.state.draft;
    if (!snapshot || !draft) return false;
    if (kind === "admin") {
      return !(
        sameData(draft.types, snapshot.types)
        && sameData(draft.profiles, snapshot.profiles)
        && sameData(draft.orchestrate, snapshot.orchestrate)
      );
    }
    if (kind === "user") {
      return String(draft.active ?? "") !== String(snapshot.active ?? "")
        || !sameData(draft.personal, snapshot.personal)
        || Boolean(draft.connectionsChanged);
    }
    return false;
  }

  /** Сбросить только указанную независимую секцию к сохранённому снимку. */
  discard(kind) {
    const snapshot = this.state.snapshot;
    const draft = this.state.draft;
    if (!snapshot || !draft) return false;
    if (kind === "admin") {
      draft.types = clone(snapshot.types);
      draft.profiles = clone(snapshot.profiles);
      draft.orchestrate = clone(snapshot.orchestrate);
      this._setStatus("Admin changes discarded.", "");
      this._render();
      return true;
    }
    if (kind === "user") {
      draft.active = snapshot.active || "";
      draft.personal = clone(snapshot.personal);
      delete draft.providers;
      delete draft.models;
      draft.connectionsChanged = false;
      this._activeEpoch += 1;
      this._activeWanted = false;
      this._userWanted = false;
      this._setStatus("Personal changes discarded.", "");
      this._render();
      return true;
    }
    return false;
  }

  close() {
    if ((this.isDirty("admin") || this.isDirty("user"))
      && typeof this.hostWindow?.confirm === "function") {
      const mayClose = this.hostWindow.confirm("Unsaved profile changes are still open. Close the panel?");
      if (!mayClose) return false;
    }
    if (this.drawer) {
      this.drawer.classList.remove("is-open");
      try {
        if (typeof hideOverlay === "function") hideOverlay(this.drawer);
      } catch {
        /* минимальный DOM тестов без layout */
      }
    }
    return true;
  }

  reload() {
    return this.load();
  }

  async load() {
    if (this._loadPromise) return this._loadPromise;
    this._loadPromise = (async () => {
      this.state.loading = true;
      this.state.error = "";
      this._setStatus("", "");
      this._render();
      let snapshot = null;
      try {
        const raw = await this.api.get();
        snapshot = normalizeModelProfiles(raw);
        this._applySnapshot(snapshot);
        await this._loadPlan();
        this.state.error = "";
        this._setStatus("", "");
      } catch (error) {
        this.state.error = error?.message || String(error);
        this._setStatus(this.state.error, "error");
      } finally {
        this.state.loading = false;
        this._render();
        this._loadPromise = null;
      }
      if (snapshot) this._announce();
      return snapshot;
    })();
    return this._loadPromise;
  }

  async _loadPlan() {
    try {
      this.state.plan = await this.planApi.plan();
      this.state.planError = "";
    } catch (error) {
      this.state.plan = null;
      this.state.planError = error?.message || String(error);
    }
  }

  _render() {
    if (!this.root) return;
    try {
      renderProfiles(this.root, this);
    } catch (error) {
      this._setStatus(error?.message || String(error), "error");
    }
  }

  afterRender() {
    this._internalStatus = this.root?.querySelector?.(".profiles__status") ?? null;
    this._paintStatus();
  }

  _setStatus(text, tone = "") {
    this.state.status = text || "";
    this.state.tone = tone || "";
    this._paintStatus();
  }

  setStatus(text, tone = "") {
    this._setStatus(text, tone);
  }

  _paintStatus() {
    const { status, tone } = this.state;
    if (this._internalStatus) {
      this._internalStatus.textContent = status;
      this._internalStatus.dataset.tone = tone;
    }
    if (this.externalStatus) {
      this.externalStatus.textContent = status;
      this.externalStatus.dataset.tone = tone;
    }
  }

  _announce() {
    const ready = hasWorkingProfile(this.state.snapshot);
    this.state.ready = ready;
    // Знакомство не начинается, пока нет рабочего выбора и подключения:
    // снимок без единой рабочей цепочки — ещё не готовый onboarding.
    if (!this.state.snapshot || !ready) return;
    const Ctor = this.hostWindow?.CustomEvent ?? globalThis.CustomEvent;
    if (!this.hostWindow?.dispatchEvent || !Ctor) return;
    try {
      this.hostWindow.dispatchEvent(new Ctor("grid:profile-ready", { detail: this.state.snapshot }));
    } catch {
      /* нет конструктора событий в окружении */
    }
  }

  /** Готов ли рабочий выбор профиля (для перехода к слайдам знакомства). */
  isReady() {
    return Boolean(this.state.ready);
  }

  /**
   * Применить свежий снимок сервера, не затирая независимые грязные черновики.
   * Чистые секции подтягиваются из GET, грязные остаются как есть.
   */
  _applySnapshot(next) {
    const userDirty = Boolean(this.state.draft) && this.isDirty("user");
    const adminDirty = Boolean(this.state.draft) && this.isDirty("admin");
    this.state.snapshot = next;
    if (!this.state.draft) {
      this.state.draft = draftFromSnapshot(next);
      return;
    }
    const draft = this.state.draft;
    if (!userDirty) {
      draft.active = next.active || "";
      draft.personal = clone(next.personal);
      delete draft.providers;
      delete draft.models;
      draft.connectionsChanged = false;
    }
    if (!adminDirty) {
      draft.types = clone(next.types);
      draft.profiles = clone(next.profiles);
      draft.orchestrate = clone(next.orchestrate);
    }
  }

  _applyServerResponse(raw) {
    this._applySnapshot(normalizeModelProfiles(raw));
  }

  /** После личного PUT обновляем только личную часть снимка. */
  _applyUserSnapshot(server) {
    this.state.snapshot = {
      ...this.state.snapshot,
      personal: clone(server.personal),
      providers: clone(server.providers),
      models: clone(server.models),
    };
  }

  /** После админского PUT обновляем только админские секции снимка. */
  _applyAdminSnapshot(server) {
    this.state.snapshot = {
      ...this.state.snapshot,
      types: clone(server.types),
      profiles: clone(server.profiles),
      orchestrate: clone(server.orchestrate),
    };
  }

  /** После выбора активного обновляем выбор и (если нет других сохранений) подключения. */
  _applyActiveSnapshot(server) {
    const busy = this._userSaving || this._adminSaving;
    this.state.snapshot = {
      ...this.state.snapshot,
      active: server.active,
      ...(busy ? {} : { providers: clone(server.providers), models: clone(server.models) }),
    };
  }

  _syncSaving() {
    this.state.savingUser = Boolean(this._userSaving);
    this.state.savingAdmin = Boolean(this._adminSaving);
    this.state.savingActive = Boolean(this._activeSaving);
    this.state.saving = this.state.savingUser || this.state.savingAdmin || this.state.savingActive;
  }

  /** Общая часть сохранения: PUT, затем обязательная сверка сохранённого по GET. */
  async _putAndVerify(payload, verify) {
    await this.api.put(payload);
    const raw = await this.api.get();
    const next = normalizeModelProfiles(raw);
    verify(next);
    return next;
  }

  _verifyUserSnapshot(server, payload) {
    const expected = normalizeProfileMap(payload.personal ?? {});
    if (!sameData(server.personal, expected)) {
      throw new Error("Server did not confirm saved personal profiles.");
    }
    if (payload.providers) {
      for (const pid of Object.keys(payload.providers)) {
        if (!server.providers?.[pid]?.personal) {
          throw new Error(`Server did not confirm personal provider "${pid}".`);
        }
      }
      for (const key of Object.keys(payload.models ?? {})) {
        if (!server.models?.[key]) {
          throw new Error(`Server did not confirm personal model "${key}".`);
        }
      }
    }
  }

  _verifyAdminSnapshot(server, payload) {
    const expected = normalizeModelProfiles({
      types: payload.types,
      profiles: payload.profiles,
      orchestrate: payload.orchestrate,
    });
    if (!sameData(server.types, expected.types)
      || !sameData(server.profiles, expected.profiles)
      || !sameData(server.orchestrate, expected.orchestrate)) {
      throw new Error("Server did not confirm saved admin sections.");
    }
  }

  async _saveUserOnce() {
    if (!this.state.draft) return null;
    const draft = this.state.draft;
    const payload = userPayload(draft);
    const editGen = this._userEditGen;
    this._userSaving = true;
    this._syncSaving();
    this._setStatus("Saving…", "");
    this._render();
    try {
      const next = await this._putAndVerify(payload, (server) => this._verifyUserSnapshot(server, payload));
      this._applyUserSnapshot(next);
      if (this._userEditGen === editGen) draft.connectionsChanged = false;
      await this._loadPlan();
      this._userSaving = false;
      this._syncSaving();
      if (this.isDirty("user")) {
        this._setStatus("Saved, but newer changes are still unsaved.", "");
      } else {
        this._setStatus("Saved", "ok");
      }
      this._render();
      this._announce();
      return this.state.snapshot;
    } catch (error) {
      this._userSaving = false;
      this._syncSaving();
      this._setStatus(error?.message || String(error), "error");
      this._render();
      return null;
    }
  }

  saveUser() {
    if (!this.state.draft) return Promise.resolve(null);
    this._userWanted = true;
    if (!this._userPromise) {
      this._userPromise = (async () => {
        let result = null;
        while (this._userWanted) {
          this._userWanted = false;
          result = await this._saveUserOnce();
          if (result === null && !this._userWanted) break;
        }
        this._userPromise = null;
        return result;
      })();
    }
    return this._userPromise;
  }

  async _saveAdminOnce() {
    if (!this.state.draft || !this.state.snapshot?.admin) return null;
    const draft = this.state.draft;
    const errors = validateAdminDraft(draft);
    if (errors.length) {
      this._setStatus(errors[0], "error");
      this._render();
      return null;
    }
    const payload = adminPayload(draft);
    this._adminSaving = true;
    this._syncSaving();
    this._setStatus("Saving…", "");
    this._render();
    try {
      const next = await this._putAndVerify(payload, (server) => this._verifyAdminSnapshot(server, payload));
      this._applyAdminSnapshot(next);
      await this._loadPlan();
      this._adminSaving = false;
      this._syncSaving();
      if (this.isDirty("admin")) {
        this._setStatus("Saved, but newer admin changes are still unsaved.", "");
      } else {
        this._setStatus("Saved", "ok");
      }
      this._render();
      this._announce();
      return this.state.snapshot;
    } catch (error) {
      this._adminSaving = false;
      this._syncSaving();
      this._setStatus(error?.message || String(error), "error");
      this._render();
      return null;
    }
  }

  saveAdmin() {
    if (!this.state.draft || !this.state.snapshot?.admin) return Promise.resolve(null);
    this._adminWanted = true;
    if (!this._adminPromise) {
      this._adminPromise = (async () => {
        let result = null;
        while (this._adminWanted) {
          this._adminWanted = false;
          result = await this._saveAdminOnce();
          if (result === null && !this._adminWanted) break;
        }
        this._adminPromise = null;
        return result;
      })();
    }
    return this._adminPromise;
  }

  /** Совместимость: save("admin"|"user") делегирует независимым сохранениям. */
  save(kind) {
    return kind === "admin" ? this.saveAdmin() : this.saveUser();
  }

  /**
   * Режим {active} хранит выбор лично у пользователя. До рестарта старый
   * сервер без personal_active_supported мог записать выбор администратора
   * в глобальный default — такой запрос блокируется.
   */
  _canSetActive(id) {
    const snapshot = this.state.snapshot;
    if (!snapshot) return false;
    if (!snapshot.admin || snapshot.personal_active_supported) return true;
    const personalIds = snapshot.personal ?? {};
    if (Object.prototype.hasOwnProperty.call(personalIds, id)) return true;
    this._setStatus(
      "Restart the server to save an administrator's personal active profile: the old server would change the global choice.",
      "error",
    );
    this._render();
    return false;
  }

  async _pumpActive() {
    let result = null;
    while (this._activeWanted) {
      this._activeWanted = false;
      const wanted = String(this.state.draft?.active ?? "");
      if (!wanted) break;
      const epoch = this._activeEpoch;
      this._activeSaving = true;
      this._syncSaving();
      this._setStatus("Saving…", "");
      this._render();
      try {
        await this.api.put(activePayload(wanted));
        const raw = await this.api.get();
        const server = normalizeModelProfiles(raw);
        if (epoch !== this._activeEpoch) continue;
        if (server.active !== wanted) {
          throw new Error(`Server confirmed active profile "${server.active || ""}" instead of "${wanted}".`);
        }
        this._applyActiveSnapshot(server);
        result = this.state.snapshot;
        if (!this._activeWanted && String(this.state.draft?.active ?? "") === wanted) {
          this._setStatus("Saved", "ok");
          this._announce();
        }
      } catch (error) {
        if (epoch !== this._activeEpoch) continue;
        if (!this._activeWanted && String(this.state.draft?.active ?? "") === wanted) {
          this.state.draft.active = this.state.snapshot?.active || "";
          this._setStatus(error?.message || String(error), "error");
        }
      } finally {
        this._activeSaving = false;
        this._syncSaving();
        this._render();
      }
    }
    this._activePromise = null;
    return result;
  }

  setActive(id) {
    const draft = this.state.draft;
    if (!draft || !id) return Promise.resolve(null);
    const target = String(id);
    if (!this._canSetActive(target)) return Promise.resolve(null);
    draft.active = target;
    this._activeWanted = true;
    this._setStatus("Saving…", "");
    this._render();
    if (!this._activePromise) this._activePromise = this._pumpActive();
    return this._activePromise;
  }

  _profile(scope, id) {
    return this.state.draft?.[scope]?.[id] ?? null;
  }

  createPersonal(kind, name) {
    const draft = this.state.draft;
    if (!draft) return;
    // id личного профиля не должен совпадать со встроенным (в реальном
    // контракте встроенный custom есть по умолчанию).
    const taken = { ...draft.profiles, ...draft.personal };
    if (kind === "custom") {
      const id = uniqueId("custom", taken);
      const result = createPersonalProfile(draft.personal, id, "Custom", []);
      if (!result.ok) return this._setStatus(result.error, "error");
      this._userEditGen += 1;
      this._setStatus("New Custom profile added; Save my profiles to keep it.", "");
      this._render();
      return;
    }
    const label = String(name ?? "").trim();
    if (!label) return this._setStatus("Enter a name for the new profile.", "error");
    const id = uniqueId(label, taken);
    const result = createPersonalProfile(draft.personal, id, label, []);
    if (!result.ok) return this._setStatus(result.error, "error");
    this._userEditGen += 1;
    this._setStatus("New profile added; Save my profiles to keep it.", "");
    this._render();
  }

  removePersonal(id) {
    const draft = this.state.draft;
    if (!draft?.personal?.[id]) return;
    delete draft.personal[id];
    if (draft.active === id) draft.active = firstProfileId(this.state.snapshot, draft);
    this._userEditGen += 1;
    this._setStatus("Profile removed; Save my profiles to keep the change.", "");
    this._render();
  }

  renameProfile(scope, id, name) {
    const profile = this._profile(scope, id);
    if (profile) profile.name = name;
    if (scope === "personal") this._userEditGen += 1;
  }

  toggleProvider(scope, id, providerId, checked) {
    const profile = this._profile(scope, id);
    if (!profile) return;
    const current = new Set(profile.providers ?? []);
    if (checked) current.add(providerId);
    else current.delete(providerId);
    profile.providers = [...current];
    if (scope === "personal") this._userEditGen += 1;
    this._render();
  }

  _connectionsDraft() {
    const draft = this.state.draft;
    if (!draft) return null;
    if (!draft.providers || !draft.models) {
      const providers = {};
      const models = {};
      for (const [pid, provider] of Object.entries(this.state.snapshot?.providers ?? {})) {
        if (!provider?.personal) continue;
        providers[pid] = {
          name: provider.name || pid,
          base_url: provider.base_url || "",
          kind: provider.kind || "custom",
        };
        for (const [key, spec] of Object.entries(provider.personal_models ?? {})) {
          models[key] = clone(spec);
        }
      }
      draft.providers = providers;
      draft.models = models;
    }
    return draft;
  }

  /** Создать именованное личное подключение к разрешённому endpoint и модель. */
  addPersonalConnection(profileId, endpointId, rawName, rawModel) {
    const snapshot = this.state.snapshot;
    const draft = this.state.draft;
    if (!snapshot || !draft) return null;
    const endpoint = snapshot.providers?.[endpointId];
    if (!endpoint || !endpoint.personal_key_allowed || endpoint.personal) {
      this._setStatus("Choose an endpoint allowed by the administrator.", "error");
      return null;
    }
    const name = String(rawName ?? "").trim();
    const modelName = String(rawModel ?? "").trim();
    if (!name) return this._setStatus("Enter a name for the connection.", "error");
    if (!modelName) return this._setStatus("Enter the model id for this connection.", "error");
    const connections = this._connectionsDraft();
    const takenProviders = {};
    for (const id of [...Object.keys(snapshot.providers ?? {}), ...Object.keys(connections.providers)]) {
      takenProviders[id] = true;
    }
    let id = safeId(slugify(name, "connection"));
    if (!id || takenProviders[id]) id = uniqueId(id || "connection", takenProviders);
    const takenModels = {};
    for (const key of [...Object.keys(snapshot.models ?? {}), ...Object.keys(connections.models)]) {
      takenModels[key] = true;
    }
    let modelKey = safeId(slugify(`${id}-${modelName}`, `${id}-model`));
    if (!modelKey || takenModels[modelKey]) modelKey = uniqueId(modelKey || `${id}-model`, takenModels);
    connections.providers[id] = {
      name,
      base_url: endpoint.base_url || "",
      kind: "custom",
      personal: true,
      personal_key_allowed: true,
      credential_kind: endpoint.credential_kind || "",
    };
    connections.models[modelKey] = { name: modelName, provider: id };
    draft.connectionsChanged = true;
    this._userEditGen += 1;
    const profile = draft.personal?.[profileId];
    if (profile) {
      const current = new Set(profile.providers ?? []);
      current.add(id);
      profile.providers = [...current];
    }
    this._setStatus("Connection added; paste its key and save my profiles to keep it.", "");
    this._render();
    return { id, modelKey };
  }

  addChain(scope, id, typeId, modelKey) {
    const profile = this._profile(scope, id);
    if (!profile || !modelKey) return;
    if (!addModel(profile, typeId, modelKey)) {
      this._setStatus("This model is already in the chain for that type.", "error");
      return;
    }
    this._render();
  }

  moveChain(scope, id, typeId, index, delta) {
    const profile = this._profile(scope, id);
    if (profile && moveModel(profile, typeId, index, delta)) this._render();
  }

  removeChain(scope, id, typeId, index) {
    const profile = this._profile(scope, id);
    if (profile && removeModel(profile, typeId, index)) this._render();
  }

  addBuiltinProfile(rawId, rawName) {
    if (!this.state.snapshot?.admin) return;
    const draft = this.state.draft;
    const name = String(rawName ?? "").trim();
    const id = String(rawId ?? "").trim() || slugify(name, "preset");
    if (!name && !String(rawId ?? "").trim()) return this._setStatus("Enter a preset id or name.", "error");
    const result = createPersonalProfile(draft.profiles, id, name || id, []);
    if (!result.ok) return this._setStatus(result.error, "error");
    this._render();
  }

  addType(rawId, rawLabel) {
    if (!this.state.snapshot?.admin) return;
    const result = addTypeModel(this.state.draft.types, rawId, rawLabel);
    if (!result.ok) return this._setStatus(result.error, "error");
    this._render();
  }

  renameType(typeId, label) {
    if (!this.state.draft?.types) return;
    if (Object.prototype.hasOwnProperty.call(this.state.draft.types, typeId)) {
      this.state.draft.types[typeId] = label;
    }
  }

  removeType(typeId) {
    if (!this.state.snapshot?.admin) return;
    if (!this.state.draft?.types?.[typeId]) return;
    removeTypeModel(this.state.draft, typeId);
    this._render();
  }

  setOrchestrateDefault(typeId) {
    if (!this.state.snapshot?.admin) return;
    this.state.draft.orchestrate ??= { default: "", tiers: {} };
    this.state.draft.orchestrate.default = typeId;
    this._render();
  }

  addTier(tierId, typeId) {
    if (!this.state.snapshot?.admin) return;
    if (!typeId) return this._setStatus("Add a model type before adding a tier.", "error");
    this.state.draft.orchestrate ??= { default: "", tiers: {} };
    const result = addTierModel(this.state.draft.orchestrate, tierId, typeId);
    if (!result.ok) return this._setStatus(result.error, "error");
    this._render();
  }

  setTierType(tierId, typeId) {
    if (!this.state.snapshot?.admin) return;
    if (!this.state.draft?.orchestrate?.tiers) return;
    if (Object.prototype.hasOwnProperty.call(this.state.draft.orchestrate.tiers, tierId)) {
      this.state.draft.orchestrate.tiers[tierId] = typeId;
    }
    this._render();
  }

  removeTier(tierId) {
    if (!this.state.snapshot?.admin) return;
    if (removeTierModel(this.state.draft.orchestrate, tierId)) this._render();
  }

  /** Обновить справочники после сохранения ключа, не теряя черновик. */
  async _refreshAfterCredential() {
    try {
      const raw = await this.api.get();
      // Обновляем снимок подключений, но не затираем несохранённые черновики.
      this._applySnapshot(normalizeModelProfiles(raw));
    } catch {
      /* профили могли не обновиться; ключи уже сохранены */
    }
    await this._loadPlan();
  }

  /** Обработчик для общих полей ключей/ChatGPT из accounts/plan.js. */
  credentialAct() {
    return async (change, done) => {
      this._setStatus("Saving…", "");
      try {
        await change();
        await this._refreshAfterCredential();
        this._setStatus(done || "Saved", "ok");
        this._announce();
      } catch (error) {
        this._setStatus(error?.message || String(error), "error");
      }
      this._render();
    };
  }
}

/**
 * Постоянный пункт «Model profiles» в меню More, создаваемый из DOM JS.
 *
 * Не зависит от /api/plan и Vault: пункт виден всем и переживает
 * перерисовку меню, не требуя перезапуска сервера. Повторный вызов
 * переиспользует уже созданную кнопку.
 *
 * @param {{menu?: HTMLElement, onClick?: Function}} [options]
 * @returns {HTMLElement|null}
 */
export function ensureProfilesMenuEntry({ menu, onClick } = {}) {
  if (!menu || typeof document === "undefined" || typeof document.createElement !== "function") return null;
  let button = [...(menu.querySelectorAll?.("button") ?? [])].find((node) => node.id === "open-profiles") ?? null;
  if (!button) {
    button = h("button.railPopover__item", {
      id: "open-profiles",
      type: "button",
      role: "menuitem",
      "data-icon": "sliders",
      "data-icon-size": "15",
    }, "Model profiles");
    // В минимальном тестовом DOM id не отражается свойством автоматически.
    if (!button.id) button.id = "open-profiles";
    const children = menu.children ? [...menu.children] : [...(menu.childNodes ?? [])];
    const settings = children.find((node) => node.id === "open-settings");
    const planItem = children.find((node) => node.id === "open-plan");
    if (settings && typeof menu.insertBefore === "function") {
      menu.insertBefore(button, settings);
    } else if (planItem && typeof menu.insertBefore === "function") {
      const index = children.indexOf(planItem);
      menu.insertBefore(button, children[index + 1] ?? null);
    } else {
      menu.append(button);
    }
  }
  button.hidden = false;
  if (typeof onClick === "function" && !button.dataset.profilesEntryBound) {
    button.addEventListener("click", onClick);
    button.dataset.profilesEntryBound = "true";
  }
  return button;
}

/**
 * Подключить панель профилей к странице.
 *
 * @param {object} [options]
 * @param {HTMLElement|string} [options.root] контейнер панели; без него создаётся свой drawer
 * @param {HTMLElement} [options.drawer] готовый drawer (классы .drawer)
 * @param {HTMLElement} [options.backdrop] фон drawer
 * @param {HTMLElement} [options.closeButton] кнопка закрытия
 * @param {HTMLElement} [options.openButton] кнопка открытия
 * @param {HTMLElement} [options.status] внешний статусный узел
 * @param {object} [options.api] переопределение {get, put}
 * @param {object} [options.planApi] переопределение API ключей (api из net/api.js)
 * @param {Window} [options.hostWindow] окно для события grid:profile-ready
 * @param {boolean} [options.autoLoad=true] читать профили сразу
 * @returns {ProfilesController}
 */
export function initProfiles(options = {}) {
  return new ProfilesController(options);
}

export { renderProfiles };
