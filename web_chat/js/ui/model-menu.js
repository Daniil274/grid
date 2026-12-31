/**
 * Попап модели в композере: один компактный экран без переходов.
 *
 * Сверху — выбор настраиваемого агента активной системы; смена агента
 * подгружает его запись, каталог цепочки и capabilities. Модель агента —
 * «Авто»/«Точная модель»; шестерёнка у поля модели открывает постоянную
 * цепочку выбранного агента в настройках. Ниже — секции инструментов,
 * которые строятся только из серверных capabilities выбранного агента;
 * нет схемы — секции нет. Никакой кнопки сохранения: каждое изменение
 * сразу уходит PUT по карте этого чата (очередь + debounce, CAS-revision,
 * 409 — перечитать сервер, ошибка — откатить к сохранённому и показать).
 * Выбор агента в попапе маршрут чата не меняет: запись пары пишется по
 * выбранному агенту, подпись кнопки отражает сохранённый маршрут.
 */

import { h, icon, replace } from "../lib/dom.js";
import { api as defaultApi } from "../net/api.js";
import { toast } from "./toast.js";
import { ICONS } from "./icons.js";
import {
  activeSystemKey,
  effortsFor,
  entryFor,
  modelLabel,
  normalizePreferences,
  normalizeToolSettings,
  sanitizeEntry,
  scopeFor,
  systemByKey,
  toolSettingValues,
  toolsForAgent,
  withTarget,
  withToolSetting,
} from "./model-choice.js";

const clone = (value) => (value == null ? value : JSON.parse(JSON.stringify(value)));

export function createModelMenu({
  button,
  currentNode,
  container,
  store,
  api = defaultApi,
  onEditChain,
  onOpen,
  debounceMs = 250,
}) {
  const state = {
    open: false,
    // Выбранный в попапе агент: не маршрут, а область редактирования.
    selectedAgent: null,
    systemKey: null,
    // Оптимистичная карта (что показывает попап); saved — последний ответ сервера.
    prefs: null,
    toolSettings: {},
    // Выбранная редактируемая область Tier по инструменту: только UI-состояние,
    // в prefs не пишется и PUT не вызывает; ключ "" — область Default.
    selectedTiers: {},
    savedPrefs: null,
    savedToolSettings: {},
    revision: null,
    catalog: {},
    // Полный каталог для Exact (payload.exact_catalog, той же формы, что
    // catalog). null — поля в ответе нет (старый API): Exact-списки и
    // начальный пик строятся по прежней логике из catalog.
    exactCatalog: null,
    modelEfforts: {},
    chain: [],
    capabilities: { agents: {} },
    loadedKey: null,
    loadingKey: null,
    loading: false,
    saving: false,
    dirty: false,
    error: "",
    loadToken: 0,
  };
  let changeSeq = 0;
  let saveTimer = null;
  let saveChain = Promise.resolve();
  let loadedContextKey = null;

  const hasExactCatalog = (payload) =>
    Boolean(payload) && Object.prototype.hasOwnProperty.call(payload, "exact_catalog");
  const cleanExactCatalog = (value) => (value && typeof value === "object" && !Array.isArray(value) ? value : {});
  const exactSource = () => state.exactCatalog ?? state.catalog;
  const exactKeys = () => Object.keys(exactSource());
  const savableCatalog = () => (state.exactCatalog ? { ...state.catalog, ...state.exactCatalog } : state.catalog);
  const isSavableModel = (key) => Boolean(key) && key in savableCatalog();
  const exactModelLabel = (key) => modelLabel(key in exactSource() ? exactSource() : state.catalog, key);

  const agentValid = (systemKey, agentKey) =>
    Boolean(agentKey) && (systemByKey(store.get(), systemKey)?.agents ?? []).some((a) => a.key === agentKey);

  /** Агент области по умолчанию для маршрута (пин или default системы). */
  function routeAgent(systemKey, preferences = state.prefs) {
    const scope = scopeFor(store.get(), preferences);
    return scope.systemKey === systemKey ? scope.agentKey : null;
  }

  // Подпись кнопки — только сохранённое, не оптимистичный черновик.
  function summaryText() {
    const prefs = state.savedPrefs ?? state.prefs;
    const { systemKey, agentKey } = scopeFor(store.get(), prefs);
    const entry = entryFor(prefs, systemKey, agentKey);
    // Чужая/исчезнувшая модель (профиль сменил каталог) не показывается как
    // Exact, если её нет даже в Exact-каталоге; сохранённый Exact не теряем.
    if (entry.mode !== "manual" || !entry.model_key || !isSavableModel(entry.model_key)) {
      return "Auto";
    }
    const label = exactModelLabel(entry.model_key).split("·")[0].trim() || entry.model_key;
    return [label, entry.effort].filter(Boolean).join(" · ");
  }

  function paintSummary() {
    const text = summaryText();
    if (currentNode) currentNode.textContent = text;
    button?.setAttribute("aria-label", `Model for this chat: ${text}`);
  }

  function focusControl(control, value = null) {
    const nodes = [...container.querySelectorAll(".modelMenu__control")];
    const node = nodes.find(
      (candidate) =>
        candidate.dataset.control === control &&
        (value === null || String(candidate.value ?? candidate.getAttribute("value") ?? "") === String(value)),
    );
    node?.focus?.();
  }

  // --- собственный listbox вместо нативного select ---------------------------
  // Триггер — настоящая кнопка (aria-haspopup=listbox), фокус при открытом
  // меню остаётся на ней, активный пункт адресуется aria-activedescendant.
  // Само меню переносится в body и позиционируется fixed от прямоугольника
  // триггера: overflow прокручиваемого попапа его не клиппует, а направление
  // (вниз/вверх) и max-height выбираются по месту в viewport. Выбор пункта
  // зовёт тот же onSelect, что раньше слушал change у select, — ровно один
  // раз и только при смене значения.
  let dropdownSeq = 0;
  let openDropdown = null;
  // Контрола, которой нужно вернуть фокус после рендера: в flush-рендере
  // триггер disabled (Saving…), и focus() на disabled молча не срабатывает.
  let pendingFocus = null;

  const removeAttr = (node, name) => {
    if (node.removeAttribute) node.removeAttribute(name);
    else if (node.attributes) delete node.attributes[name];
  };
  const isDisabledNode = (node) => Boolean(node.disabled || node.getAttribute?.("disabled") != null);

  function closeDropdown({ focus = false } = {}) {
    if (!openDropdown) return;
    const entry = openDropdown;
    openDropdown = null;
    entry.listbox.hidden = true;
    entry.trigger.setAttribute("aria-expanded", "false");
    removeAttr(entry.trigger, "aria-activedescendant");
    entry.listbox.remove?.();
    if (focus) entry.trigger.focus?.();
  }

  function positionDropdown(entry) {
    const { trigger, listbox } = entry;
    const rect = trigger.getBoundingClientRect?.() ?? { left: 0, top: 0, bottom: 0, width: 0, height: 38 };
    const root = document.documentElement ?? {};
    const vw = globalThis.innerWidth || root.clientWidth || 1024;
    const vh = globalThis.innerHeight || root.clientHeight || 768;
    const margin = 8;
    const gap = 6;
    // Длинные подписи моделей не должны резаться по ширине триггера:
    // меню шире его (в пределах viewport), оценка — по самому длинному лейблу.
    const longestLabel = entry.options.reduce((max, option) => Math.max(max, String(option.label ?? "").length), 0);
    const preferredWidth = Math.ceil(longestLabel * 7 + 56);
    const width = Math.max(rect.width || 0, Math.min(preferredWidth, 340), 160);
    const fittedWidth = Math.min(width, Math.max(vw - margin * 2, 0)) || Math.min(width, vw);
    const contentHeight = listbox.scrollHeight || listbox.offsetHeight || entry.options.length * 36 + 8;
    const belowSpace = vh - rect.bottom - gap - margin;
    const aboveSpace = rect.top - gap - margin;
    const placeBelow = belowSpace >= contentHeight || belowSpace >= aboveSpace;
    const available = Math.max(Math.min(placeBelow ? belowSpace : aboveSpace, vh - margin * 2), 80);
    const left = Math.max(margin, Math.min(rect.left || margin, vw - fittedWidth - margin));
    listbox.style.left = `${Math.round(left)}px`;
    listbox.style.width = `${Math.round(fittedWidth)}px`;
    listbox.style.maxHeight = `${Math.round(available)}px`;
    listbox.style.top = `${Math.round(placeBelow ? rect.bottom + gap : margin)}px`;
    const measured = listbox.offsetHeight || Math.min(contentHeight, available);
    if (!placeBelow) {
      listbox.style.top = `${Math.round(Math.max(margin, rect.top - gap - measured))}px`;
    }
    listbox.classList.toggle("is-above", !placeBelow);
  }

  function setDropdownActive(entry, index, { scroll = true } = {}) {
    if (!entry.options.length) return;
    const next = ((index % entry.options.length) + entry.options.length) % entry.options.length;
    entry.activeIndex = next;
    entry.options.forEach((option, i) => {
      option.node.classList.toggle("is-active", i === next);
    });
    entry.trigger.setAttribute("aria-activedescendant", entry.options[next].id);
    if (scroll) entry.options[next].node.scrollIntoView?.({ block: "nearest" });
  }

  function openDropdownMenu(entry) {
    if (isDisabledNode(entry.trigger)) return;
    if (openDropdown === entry) {
      closeDropdown();
      return;
    }
    closeDropdown();
    openDropdown = entry;
    document.body?.append(entry.listbox);
    entry.listbox.hidden = false;
    entry.trigger.setAttribute("aria-expanded", "true");
    positionDropdown(entry);
    setDropdownActive(entry, entry.selectedIndex >= 0 ? entry.selectedIndex : 0);
  }

  function chooseDropdown(entry, index) {
    const option = entry.options[index];
    if (!option || openDropdown !== entry) return;
    closeDropdown();
    // Тот же пункт, что уже выбран: нативный select change не слал бы.
    if (String(option.value ?? "") === String(entry.selectedValue ?? "")) return;
    entry.onSelect(option.value);
  }

  function createDropdown({ control, ariaLabel, options, value, disabled, onSelect }) {
    const id = `model-menu-listbox-${(dropdownSeq += 1)}`;
    const foundIndex = options.findIndex((option) => String(option.value ?? "") === String(value ?? ""));
    const selectedIndex = foundIndex >= 0 ? foundIndex : 0;
    const selected = options[selectedIndex] ?? { value: "", label: "" };
    let suppressClick = false;

    const entry = {
      control,
      options: [],
      selectedIndex,
      selectedValue: selected.value ?? "",
      onSelect,
      trigger: null,
      listbox: null,
      activeIndex: selectedIndex >= 0 ? selectedIndex : 0,
    };

    const optionNodes = options.map((option, index) => {
      const optionId = `${id}-option-${index}`;
      const node = h(
        "div.modelMenu__option",
        {
          role: "option",
          id: optionId,
          tabindex: "-1",
          "aria-selected": String(index === selectedIndex),
          dataset: { value: String(option.value ?? ""), control },
          title: option.title || undefined,
          on: {
            click: (event) => {
              event?.stopPropagation?.();
              chooseDropdown(entry, index);
            },
            mousedown: (event) => event?.preventDefault?.(),
            pointerdown: (event) => event?.stopPropagation?.(),
            mouseenter: () => {
              if (openDropdown === entry) setDropdownActive(entry, index, { scroll: false });
            },
          },
        },
        h("span.modelMenu__optionLabel", { text: option.label ?? String(option.value ?? "") }),
        index === selectedIndex
          ? h("span.modelMenu__optionCheck", { "aria-hidden": "true" }, icon(ICONS.check, { size: 14 }))
          : h("span.modelMenu__optionCheck", { "aria-hidden": "true" }),
      );
      entry.options.push({ value: option.value ?? "", label: option.label ?? "", id: optionId, node });
      return node;
    });

    const listbox = h(
      "div.modelMenu__listbox",
      {
        role: "listbox",
        id,
        "aria-label": ariaLabel,
        dataset: { dropdownFor: control },
        hidden: true,
      },
      optionNodes,
    );
    entry.listbox = listbox;

    const onKeydown = (event) => {
      const key = event?.key ?? "";
      if (openDropdown !== entry) {
        if (key === "ArrowDown" || key === "ArrowUp") {
          event.preventDefault?.();
          event.stopPropagation?.();
          openDropdownMenu(entry);
        }
        return;
      }
      if (key === "ArrowDown") {
        event.preventDefault?.();
        setDropdownActive(entry, entry.activeIndex + 1);
      } else if (key === "ArrowUp") {
        event.preventDefault?.();
        setDropdownActive(entry, entry.activeIndex - 1);
      } else if (key === "Home") {
        event.preventDefault?.();
        setDropdownActive(entry, 0);
      } else if (key === "End") {
        event.preventDefault?.();
        setDropdownActive(entry, entry.options.length - 1);
      } else if (key === "Enter" || key === " " || key === "Spacebar") {
        event.preventDefault?.();
        event.stopPropagation?.();
        suppressClick = true;
        chooseDropdown(entry, entry.activeIndex);
      } else if (key === "Escape") {
        event.preventDefault?.();
        event.stopPropagation?.();
        closeDropdown({ focus: true });
      } else if (key === "Tab") {
        closeDropdown();
      } else if (key.length === 1) {
        // Печатный символ: прыжок к следующему пункту с той же буквы.
        const needle = key.toLowerCase();
        for (let step = 1; step <= entry.options.length; step += 1) {
          const candidate = (entry.activeIndex + step) % entry.options.length;
          if (String(entry.options[candidate].label ?? "").trim().toLowerCase().startsWith(needle)) {
            setDropdownActive(entry, candidate);
            break;
          }
        }
      }
    };

    const trigger = h(
      "button.modelMenu__select.modelMenu__dropdownButton.modelMenu__control",
      {
        type: "button",
        value: String(selected.value ?? ""),
        dataset: { control, value: String(selected.value ?? "") },
        "aria-haspopup": "listbox",
        "aria-expanded": "false",
        "aria-controls": id,
        "aria-label": ariaLabel,
        title: selected.title || undefined,
        disabled: disabled || undefined,
        on: {
          click: (event) => {
            event?.stopPropagation?.();
            if (suppressClick) {
              suppressClick = false;
              return;
            }
            if (openDropdown === entry) closeDropdown();
            else openDropdownMenu(entry);
          },
          keydown: onKeydown,
        },
      },
      h("span.modelMenu__dropdownValue", { text: selected.label ?? String(selected.value ?? "") }),
      h("span.modelMenu__dropdownChevron", { "aria-hidden": "true" }, icon(ICONS.chevronDown, { size: 14 })),
    );
    if (disabled) trigger.disabled = true;
    entry.trigger = trigger;
    // Пункты в body могут получать фокус по клику в браузере — те же клавиши.
    optionNodes.forEach((node) => node.addEventListener("keydown", onKeydown));
    return h("div.modelMenu__dropdown", {}, trigger);
  }

  function adoptPayload(payload, { optimistic = false } = {}) {
    const prefs = normalizePreferences(payload?.preferences);
    const toolSettings = normalizeToolSettings(payload?.tool_settings ?? payload?.preferences?.tool_settings);
    state.revision = payload?.revision ?? state.revision;
    state.savedPrefs = clone(prefs);
    state.savedToolSettings = clone(toolSettings);
    if (!optimistic) {
      state.prefs = prefs;
      state.toolSettings = toolSettings;
      state.dirty = false;
    }
    if (payload?.catalog) state.catalog = payload.catalog;
    if (hasExactCatalog(payload)) state.exactCatalog = cleanExactCatalog(payload.exact_catalog);
    if (payload?.model_efforts) state.modelEfforts = payload.model_efforts;
    if (Array.isArray(payload?.chain)) state.chain = payload.chain;
    if (payload?.capabilities) state.capabilities = payload.capabilities;
  }

  async function load({ force = false, agentKey = null, focus = false } = {}) {
    const { contextId } = store.get();
    if (!contextId) {
      state.prefs = null;
      state.savedPrefs = null;
      state.revision = null;
      state.loadedKey = null;
      loadedContextKey = null;
      paintSummary();
      render();
      return;
    }
    const systemKey = activeSystemKey(store.get());
    const contextKey = `${contextId}|${systemKey ?? ""}`;
    const contextChanged = loadedContextKey !== null && loadedContextKey !== contextKey;
    let wanted = agentKey;
    if (!wanted) {
      // Новый чат/смена чата: старые prefs прошлого чата не подсказывают
      // агента — берём маршрут/дефолт системы.
      wanted =
        contextChanged || !agentValid(systemKey, state.selectedAgent)
          ? routeAgent(systemKey, contextChanged ? null : state.prefs)
          : state.selectedAgent;
    }
    const key = `${contextKey}|${wanted ?? ""}`;
    if (!force && state.loading && state.loadingKey === key) return;
    const token = (state.loadToken += 1);
    state.loading = true;
    state.loadingKey = key;
    state.error = "";
    render();
    try {
      const payload = await api.modelPreferences(contextId, systemKey ?? undefined, wanted ?? undefined);
      if (token !== state.loadToken) return;
      state.selectedAgent = wanted;
      state.systemKey = systemKey;
      if (contextChanged) state.selectedTiers = {};
      loadedContextKey = contextKey;
      state.loadedKey = key;
      state.catalog = payload?.catalog ?? {};
      state.exactCatalog = hasExactCatalog(payload) ? cleanExactCatalog(payload.exact_catalog) : null;
      state.modelEfforts = payload?.model_efforts ?? {};
      state.chain = Array.isArray(payload?.chain) && payload.chain.length ? payload.chain : Object.keys(state.catalog);
      adoptPayload(payload);
      state.dirty = false;
    } catch (error) {
      if (token !== state.loadToken) return;
      state.error = "Failed to load";
      toast(error?.message ?? "Failed to load model settings", { tone: "error" });
    } finally {
      if (token === state.loadToken) {
        state.loading = false;
        state.loadingKey = null;
      }
    }
    if (token !== state.loadToken) return;
    paintSummary();
    render();
    if (focus && state.open) focusControl("agent");
  }

  function buildBody() {
    // Карта как есть (targets + легаси-поле области) и полная карта
    // обобщённых настроек: присланная карта заменяет серверную целиком.
    return {
      revision: state.revision,
      ...clone(state.prefs),
      tool_settings: clone(state.toolSettings),
    };
  }

  async function flushOnce() {
    if (!state.dirty || !state.prefs || !state.revision || !store.get().contextId) return;
    state.saving = true;
    state.error = "";
    render();
    const seq = changeSeq;
    const token = state.loadToken;
    const contextId = store.get().contextId;
    const systemKey = state.systemKey;
    const agentKey = state.selectedAgent;
    try {
      const saved = await api.saveModelPreferences(contextId, buildBody(), {
        systemKey: systemKey ?? undefined,
        agentKey: agentKey ?? undefined,
      });
      adoptPayload(saved, { optimistic: seq !== changeSeq });
      // Свежих правок за время PUT нет — оптимистичную карту заменяет ответ.
      // Есть свежие — оставляем её и следом шлём уже по новой ревизии.
      state.saving = false;
      if (seq === changeSeq) state.dirty = false;
      paintSummary();
      render();
      if (seq !== changeSeq && state.dirty && token === state.loadToken) void enqueueSave();
    } catch (error) {
      state.saving = false;
      if (error?.status === 409) {
        // Чужое изменение: не перезаписываем, перечитываем сервер и показываем его.
        state.error = "Changed elsewhere — refreshed";
        toast("The model was changed in another window. Showing the saved value.", { tone: "error" });
        if (saveTimer) clearTimeout(saveTimer);
        await load({ force: true, agentKey: state.selectedAgent });
        state.error = "Changed elsewhere — refreshed";
        paintSummary();
        render();
        return;
      }
      // Прочая ошибка: откат к последнему сохранённому сервером состоянию.
      state.prefs = clone(state.savedPrefs ?? state.prefs);
      state.toolSettings = clone(state.savedToolSettings ?? {});
      state.dirty = false;
      changeSeq += 1;
      state.error = "Failed to save";
      toast(error?.message ? `Failed to save: ${error.message}` : "Failed to save changes", {
        tone: "error",
      });
      paintSummary();
      render();
    }
  }

  /** Последовательная очередь записей: следующий PUT ждёт предыдущий (CAS). */
  function enqueueSave() {
    saveChain = saveChain.then(flushOnce).catch(() => {});
    return saveChain;
  }

  function markDirty() {
    if (!state.prefs || !state.revision) return;
    state.dirty = true;
    state.error = "";
    changeSeq += 1;
    if (saveTimer) clearTimeout(saveTimer);
    saveTimer = setTimeout(() => {
      saveTimer = null;
      void enqueueSave();
    }, debounceMs);
  }

  async function flushNow() {
    if (saveTimer) {
      clearTimeout(saveTimer);
      saveTimer = null;
    }
    if (state.dirty) await enqueueSave();
    else await saveChain;
  }

  async function switchAgent(agentKey) {
    if (!agentKey || agentKey === state.selectedAgent) return;
    // Сначала досылаем накопленное по прежнему агенту, потом грузим новый.
    await flushNow();
    state.selectedAgent = agentKey;
    await load({ force: true, agentKey, focus: true });
  }

  // --- основная пара: Авто / Точная модель -----------------------------------

  function firstChainModel() {
    return state.chain.find(isSavableModel) ?? exactKeys()[0] ?? null;
  }

  function applyMainEntry(next, control, value = null) {
    const clean = sanitizeEntry(next, savableCatalog(), state.modelEfforts);
    state.prefs = withTarget(state.prefs, state.systemKey, state.selectedAgent, clean);
    markDirty();
    render();
    focusControl(control, value);
  }

  function mainSection(systemKey, agentKey) {
    const entry = entryFor(state.prefs, systemKey, agentKey);
    // Exact только для модели из текущего каталога/Exact-каталога, иначе
    // UI показывает Auto (как и кнопка-подпись) и не расходится с dropdown.
    const manual = entry.mode === "manual" && isSavableModel(entry.model_key);
    const efforts = manual ? effortsFor(state.modelEfforts, entry.model_key) : effortsFor(state.modelEfforts, null);
    const applyKind = (kind, rawValue) => {
      const value = String(rawValue ?? "");
      const next = { ...entry };
      if (kind === "mode") {
        next.mode = value;
        if (next.mode === "manual") {
          if (!isSavableModel(next.model_key)) next.model_key = firstChainModel();
          if (next.effort && !effortsFor(state.modelEfforts, next.model_key).includes(next.effort)) next.effort = null;
        } else {
          next.model_key = null;
          next.effort = null;
        }
      } else if (kind === "model") {
        next.model_key = value || null;
        if (!next.model_key) {
          next.mode = "auto";
          next.effort = null;
        } else {
          next.mode = "manual";
          if (next.effort && !effortsFor(state.modelEfforts, next.model_key).includes(next.effort)) next.effort = null;
        }
      } else {
        next.effort = value || null;
      }
      applyMainEntry(next, kind === "mode" ? "target-mode" : `target-${kind}`, kind === "mode" ? value : null);
    };
    const on = (kind) => (event) => applyKind(kind, (event.currentTarget ?? event.target)?.value);

    const modeRadio = (value, label) => {
      const radio = h("input.modelMenu__control", {
        type: "radio",
        name: "model-menu-mode",
        value,
        dataset: { control: "target-mode" },
        on: { change: on("mode") },
      });
      radio.checked = manual ? value === "manual" : value === "auto";
      const segment = h("label.modelMenu__segment", {}, radio, h("span.modelMenu__segmentLabel", { text: label }));
      if (radio.checked) segment.classList.add("is-active");
      return segment;
    };

    const modelDropdown = createDropdown({
      control: "target-model",
      ariaLabel: "Model",
      value: entry.model_key ?? "",
      disabled: state.saving || !exactKeys().length,
      options: [
        { value: "", label: "Auto" },
        ...exactKeys().map((key) => ({ value: key, label: exactModelLabel(key), title: key })),
      ],
      onSelect: (value) => applyKind("model", value),
    });

    const effortDropdown = createDropdown({
      control: "target-effort",
      ariaLabel: "Reasoning",
      value: entry.effort ?? "",
      disabled: state.saving || !manual || !efforts.length,
      options: [
        { value: "", label: "Default" },
        ...efforts.map((effort) => ({ value: effort, label: effort })),
      ],
      onSelect: (value) => applyKind("effort", value),
    });

    const gear = h(
      "button.iconBtn.modelMenu__gear",
      {
        type: "button",
        title: "Persistent chain",
        "aria-label": "Agent persistent chain",
        dataset: { control: "edit-chain" },
        on: {
          click: () => {
            closeMenu();
            onEditChain?.({ systemKey, agentKey });
          },
        },
      },
      icon(ICONS.gear ?? ICONS.sliders, { size: 18 }),
    );

    return h(
      "section.modelMenu__block",
      {},
      h("div.modelMenu__segments", { role: "radiogroup", "aria-label": "Model mode" }, modeRadio("auto", "Auto"), modeRadio("manual", "Exact model")),
      h(
        "div.modelMenu__field",
        {},
        h("span.modelMenu__fieldLabel", { text: "Model" }),
        h("div.modelMenu__modelRow", {}, modelDropdown, gear),
      ),
      h(
        "div.modelMenu__field",
        {},
        h("span.modelMenu__fieldLabel", { text: "Reasoning" }),
        effortDropdown,
      ),
    );
  }

  // --- секции инструментов из capabilities -----------------------------------
  // Схема приходит с сервера: у каждого поля свои kind/options/значение.
  // Шаблон не знает имён инструментов: поле модели даёт своей цепочки
  // первую доступную модель при «Точная модель», как основная пара выше.

  const KIND_LABELS = { model: "Model", effort: "Reasoning" };

  function optionValues(setting) {
    return (setting?.options ?? [])
      .map((option) => option?.value)
      .filter((value) => value !== null && value !== undefined && value !== "");
  }

  function firstToolModel(tool, setting) {
    const values = optionValues(setting);
    const inOptions = (key) => Boolean(key) && values.includes(key);
    return (tool.model_chain ?? []).find(inOptions) ?? values[0] ?? null;
  }

  function applyToolValues(tool, updates, control, value = null) {
    let next = state.toolSettings;
    for (const [field, fieldValue] of Object.entries(updates)) {
      next = withToolSetting(next, state.systemKey, tool.tool_key, field, fieldValue);
    }
    state.toolSettings = next;
    markDirty();
    render();
    focusControl(control, value);
  }

  // --- области Tier инструмента ---------------------------------------------
  // capability может прислать tool.tiers {имя:[ключи]} и tool.chain (базовую
  // цепочку; fallback — model_chain старого backend). Настройки со
  // scope="tier" редактируют не flat-запись инструмента, а запись выбранной
  // области в tool_settings[system][tool].tiers[имя] = {model_key, effort};
  // ключ "" — Default. Явная запись области (даже {}) отменяет наследование
  // flat, отсутствие ключа наследует flat. Лейблы и efforts — из общего catalog.
  function toolTierNames(tool) {
    const tiers = tool?.tiers;
    if (!tiers || typeof tiers !== "object" || Array.isArray(tiers)) return [];
    return Object.keys(tiers).filter((name) => Array.isArray(tiers[name]));
  }
  function toolBaseChain(tool) {
    if (Array.isArray(tool?.chain) && tool.chain.length) return tool.chain;
    return Array.isArray(tool?.model_chain) ? tool.model_chain : [];
  }
  function toolTierChain(tool, tierName) {
    const keys = tierName ? tool?.tiers?.[tierName] : toolBaseChain(tool);
    return Array.isArray(keys) ? keys : toolBaseChain(tool);
  }
  const isTierScoped = (setting) => setting?.scope === "tier";
  function selectedTierFor(tool) {
    const picked = state.selectedTiers[tool.tool_key] ?? "";
    return toolTierNames(tool).includes(picked) ? picked : "";
  }
  function tierEffectiveValues(tool, tierName) {
    const flat = toolSettingValues(state.toolSettings, state.systemKey, tool);
    // Семантика та же, что у ModelPreferences.tool_tier_values: запись
    // области > явный tiers={} целиком (Auto всем) > легаси-flat. При
    // непустой карте отсутствующее имя области наследует flat.
    const hasTiers = flat.tiers && typeof flat.tiers === "object" && !Array.isArray(flat.tiers);
    const tiersMap = hasTiers ? flat.tiers : null;
    const hasEntry = tiersMap !== null && Object.prototype.hasOwnProperty.call(tiersMap, tierName);
    let source = flat;
    if (tiersMap !== null) {
      if (hasEntry) {
        source = tiersMap[tierName] && typeof tiersMap[tierName] === "object" ? tiersMap[tierName] : {};
      } else if (Object.keys(tiersMap).length === 0) {
        source = {};
      }
    }
    const modelSetting = (tool.settings ?? []).find((s) => s.kind === "model" && isTierScoped(s));
    const effortSetting = (tool.settings ?? []).find((s) => s.kind === "effort" && isTierScoped(s));
    return {
      model_key: source.model_key ?? (modelSetting ? source[modelSetting.name] : undefined) ?? null,
      effort: source.effort ?? (effortSetting ? source[effortSetting.name] : undefined) ?? null,
    };
  }
  function applyTierToolValues(tool, tierName, updates, control, value = null) {
    const settings = tool.settings ?? [];
    const scopedModel = settings.find((s) => s.kind === "model" && isTierScoped(s));
    const scopedEffort = settings.find((s) => s.kind === "effort" && isTierScoped(s));
    const effective = tierEffectiveValues(tool, tierName);
    const has = (name) => Object.prototype.hasOwnProperty.call(updates, name);
    const nextModel = scopedModel && has(scopedModel.name) ? updates[scopedModel.name] || null : effective.model_key || null;
    let nextEffort = scopedEffort && has(scopedEffort.name) ? updates[scopedEffort.name] || null : effective.effort || null;
    if (scopedModel && !nextModel) nextEffort = null;
    const entry = {};
    if (scopedModel && nextModel) entry.model_key = nextModel;
    if (scopedEffort && nextEffort && (entry.model_key || !scopedModel)) entry.effort = nextEffort;
    else if (scopedEffort && entry.model_key) entry.effort = null;
    // Все scoped пустые -> {}: явный Auto области, отменяет legacy flat.
    const flat = toolSettingValues(state.toolSettings, state.systemKey, tool);
    const tiersMap = { ...(flat.tiers && typeof flat.tiers === "object" && !Array.isArray(flat.tiers) ? flat.tiers : {}) };
    tiersMap[tierName] = entry;
    let next = withToolSetting(state.toolSettings, state.systemKey, tool.tool_key, "tiers", tiersMap);
    // Не-scoped поля того же апдейта — обычным flat путём.
    for (const [field, fieldValue] of Object.entries(updates)) {
      const setting = settings.find((s) => s.name === field);
      if (setting && isTierScoped(setting)) continue;
      next = withToolSetting(next, state.systemKey, tool.tool_key, field, fieldValue);
    }
    state.toolSettings = next;
    markDirty();
    render();
    focusControl(control, value);
  }
  function toolModelValuesFor(setting, chainKeys) {
    const all = optionValues(setting);
    if (!chainKeys?.length) return all;
    const inChain = chainKeys.filter((key) => !all.length || all.includes(key));
    const inCatalog = inChain.filter((key) => state.catalog[key]);
    return inCatalog.length ? inCatalog : inChain.length ? inChain : all;
  }

  function toolModelSetting(tool, setting, values, opts = {}) {
    // opts — область Tier: chainKeys своей цепочки и apply своей записи;
    // без opts поведение прежнее (flat, цепочка tool.model_chain).
    const current = values[setting.name] ?? null;
    // С exact_catalog список Exact инструмента — полный каталог (цепочки
    // tiers/model_chain остаются только начальным пиком); без поля — прежняя
    // фильтрация по своей цепочке и опциям настройки.
    const exactPresent = state.exactCatalog !== null;
    const valuesList = exactPresent ? exactKeys() : toolModelValuesFor(setting, opts.chainKeys ?? null);
    const applyTool = opts.apply
      ? (updates, control, value = null) => opts.apply(updates, control, value)
      : (updates, control, value = null) => applyToolValues(tool, updates, control, value);
    const firstFromChain = () =>
      (opts.chainKeys?.length ? opts.chainKeys : tool.model_chain ?? []).find((key) =>
        exactPresent ? isSavableModel(key) : valuesList.includes(key),
      ) ??
      valuesList[0] ??
      null;
    const manual = Boolean(current && (exactPresent ? isSavableModel(current) : valuesList.includes(current)));
    const effortField = tool.settings.find((field) => field.kind === "effort");
    const cleanEffort = (modelValue) => {
      if (!effortField) return {};
      const effort = values[effortField.name] ?? null;
      if (!modelValue || !effort) return { [effortField.name]: null };
      return optionValues(effortField).includes(effort) ? {} : { [effortField.name]: null };
    };
    const applyModel = (modelValue, control, focusValue = null) =>
      applyTool({ [setting.name]: modelValue, ...cleanEffort(modelValue) }, control, focusValue);

    const modeRadio = (value, label) => {
      const radio = h("input.modelMenu__control", {
        type: "radio",
        name: `model-menu-tool-${tool.tool_key}`,
        value,
        dataset: { control: `${tool.tool_key}-model-mode` },
        on: {
          change: (event) => {
            const el = event.currentTarget ?? event.target;
            if (el.value === "manual") {
              applyModel(manual ? current : firstFromChain(), `${tool.tool_key}-model-mode`, "manual");
            } else {
              applyModel(null, `${tool.tool_key}-model-mode`, "auto");
            }
          },
        },
      });
      radio.checked = manual ? value === "manual" : value === "auto";
      const segment = h("label.modelMenu__segment", {}, radio, h("span.modelMenu__segmentLabel", { text: label }));
      if (radio.checked) segment.classList.add("is-active");
      return segment;
    };

    const dropdown = createDropdown({
      control: `${tool.tool_key}-model`,
      ariaLabel: setting.label || KIND_LABELS.model,
      value: current ?? "",
      disabled: state.saving || !valuesList.length,
      options: [
        { value: "", label: "Auto" },
        ...valuesList.map((value) => {
          const option = (setting.options ?? []).find((candidate) => candidate.value === value);
          return { value, label: option?.label ?? (exactPresent ? exactModelLabel(value) : value) };
        }),
      ],
      onSelect: (value) => applyModel(value || null, `${tool.tool_key}-model`),
    });

    return [
      h("div.modelMenu__segments", { role: "radiogroup", "aria-label": "Model mode" }, modeRadio("auto", "Auto"), modeRadio("manual", "Exact model")),
      h(
        "div.modelMenu__field",
        {},
        h("span.modelMenu__fieldLabel", { text: setting.label?.trim() || KIND_LABELS.model }),
        dropdown,
      ),
    ];
  }

  function genericSetting(tool, setting, values, modelManual, opts = {}) {
    const applyTool = opts.apply
      ? (updates, control, value = null) => opts.apply(updates, control, value)
      : (updates, control, value = null) => applyToolValues(tool, updates, control, value);
    const label = setting.label?.trim() || KIND_LABELS[setting.kind] || setting.name;
    const current = values[setting.name] ?? null;
    const control = `${tool.tool_key}-${setting.name}`;
    if (setting.kind === "effort") {
      const dropdown = createDropdown({
        control,
        ariaLabel: label,
        value: current ?? "",
        disabled: state.saving || modelManual === false,
        options: [
          { value: "", label: "Default" },
          ...(setting.options ?? []).map((option) => ({ value: option.value, label: option.label ?? option.value })),
        ],
        onSelect: (value) => {
          const selected = value || null;
          applyTool({ [setting.name]: optionValues(setting).includes(selected) ? selected : null }, control);
        },
      });
      return h("div.modelMenu__field", {}, h("span.modelMenu__fieldLabel", { text: label }), dropdown);
    }
    if (setting.kind === "enum") {
      const dropdown = createDropdown({
        control,
        ariaLabel: label,
        value: current ?? "",
        disabled: state.saving,
        options: [
          { value: "", label: "Default" },
          ...(setting.options ?? []).map((option) => ({ value: option.value, label: option.label ?? option.value })),
        ],
        onSelect: (value) => {
          const selected = value || null;
          applyTool({ [setting.name]: optionValues(setting).includes(selected) ? selected : null }, control);
        },
      });
      return h("div.modelMenu__field", {}, h("span.modelMenu__fieldLabel", { text: label }), dropdown);
    }
    if (setting.kind === "bool") {
      const box = h("input.modelMenu__control", {
        type: "checkbox",
        dataset: { control },
        "aria-label": label,
        disabled: state.saving || undefined,
        on: {
          change: (event) => {
            const el = event.currentTarget ?? event.target;
            applyToolValues(tool, { [setting.name]: Boolean(el.checked) }, control);
          },
        },
      });
      box.checked = Boolean(current);
      return h("label.modelMenu__check", {}, box, h("span", { text: label }));
    }
    if (setting.kind === "int") {
      const input = h("input.modelMenu__input.modelMenu__control", {
        type: "number",
        dataset: { control },
        "aria-label": label,
        disabled: state.saving || undefined,
        ...(setting.minimum != null ? { min: String(setting.minimum) } : {}),
        ...(setting.maximum != null ? { max: String(setting.maximum) } : {}),
        on: {
          change: (event) => {
            const el = event.currentTarget ?? event.target;
            const raw = String(el.value ?? "").trim();
            let value = raw === "" ? null : Math.trunc(Number(raw));
            if (value !== null && !Number.isFinite(value)) value = null;
            if (value !== null && setting.minimum != null) value = Math.max(value, Number(setting.minimum));
            if (value !== null && setting.maximum != null) value = Math.min(value, Number(setting.maximum));
            applyToolValues(tool, { [setting.name]: value }, control);
          },
        },
      });
      input.value = current == null ? "" : String(current);
      return h("label.modelMenu__field", {}, h("span.modelMenu__fieldLabel", { text: label }), input);
    }
    if (setting.kind === "string") {
      const input = h("input.modelMenu__input.modelMenu__control", {
        type: "text",
        dataset: { control },
        "aria-label": label,
        disabled: state.saving || undefined,
        on: {
          change: (event) => {
            const el = event.currentTarget ?? event.target;
            const value = String(el.value ?? "");
            applyToolValues(tool, { [setting.name]: value === "" ? null : value }, control);
          },
        },
      });
      input.value = current ?? "";
      return h("label.modelMenu__field", {}, h("span.modelMenu__fieldLabel", { text: label }), input);
    }
    return null;
  }

  function toolSection(tool) {
    const values = toolSettingValues(state.toolSettings, state.systemKey, tool);
    const modelField = tool.settings.find((field) => field.kind === "model");
    const modelManual = modelField
      ? Boolean(values[modelField.name] && optionValues(modelField).includes(values[modelField.name]))
      : undefined;
    const children = [h("h4.modelMenu__toolTitle", { text: tool.label || tool.tool_key })];

    // Область Tier: строка только при tiers в capability и scope="tier"
    // хотя бы у одной настройки; выбор области меняет редактируемую запись
    // локально, без PUT, и переживает ререндеры в state.selectedTiers.
    const tierNames = toolTierNames(tool);
    const tierMode = Boolean(tierNames.length && tool.settings.some(isTierScoped));
    const tierName = tierMode ? selectedTierFor(tool) : "";
    const tierChain = tierMode ? toolTierChain(tool, tierName) : null;
    let areaValues = values;
    let tierApply = null;
    if (tierMode) {
      const effective = tierEffectiveValues(tool, tierName);
      areaValues = { ...values };
      for (const setting of tool.settings) {
        if (!isTierScoped(setting)) continue;
        if (setting.kind === "model") areaValues[setting.name] = effective.model_key;
        else if (setting.kind === "effort") areaValues[setting.name] = effective.effort;
      }
      tierApply = (updates, control, value = null) => applyTierToolValues(tool, tierName, updates, control, value);
      const tierControl = `${tool.tool_key}-tier`;
      children.push(
        h(
          "div.modelMenu__field",
          {},
          h("span.modelMenu__fieldLabel", { text: "Tier" }),
          createDropdown({
            control: tierControl,
            ariaLabel: "Tier",
            value: tierName,
            disabled: state.saving,
            options: [
              { value: "", label: "Default" },
              ...tierNames.map((name) => ({ value: name, label: name })),
            ],
            onSelect: (value) => {
              state.selectedTiers[tool.tool_key] = value;
              render();
              focusControl(tierControl, value);
            },
          }),
        ),
      );
    }

    for (const setting of tool.settings) {
      if (setting.kind === "model") {
        const scoped = tierMode && isTierScoped(setting);
        children.push(
          ...toolModelSetting(tool, setting, scoped ? areaValues : values, scoped ? { chainKeys: tierChain, apply: tierApply } : {}),
        );
      } else {
        const scoped = tierMode && isTierScoped(setting) && setting.kind === "effort";
        let manualForEffort = modelManual;
        if (scoped) {
          const modelSetting = tool.settings.find((s) => s.kind === "model" && isTierScoped(s));
          manualForEffort = modelSetting
            ? state.exactCatalog
              ? isSavableModel(areaValues[modelSetting.name] ?? null)
              : toolModelValuesFor(modelSetting, tierChain).includes(areaValues[modelSetting.name] ?? null)
            : modelManual;
        }
        const control = genericSetting(
          tool,
          setting,
          scoped ? areaValues : values,
          manualForEffort,
          scoped ? { apply: tierApply } : {},
        );
        if (control) children.push(control);
      }
    }
    return h("section.modelMenu__tool", { dataset: { tool: tool.tool_key } }, children);
  }

  // --- рендер одного экрана ----------------------------------------------------

  function render() {
    closeDropdown();
    // Автосейв перерендеривает контроли: фокус не должен падать в body —
    // запоминаем контролу активного элемента и вернём фокус после замены.
    const focused = document.activeElement;
    const focusedControl = focused && container.contains(focused) ? focused.dataset?.control : null;
    const focusedValue = focusedControl
      ? (focused.dataset?.value ?? focused.getAttribute?.("value") ?? focused.value ?? null)
      : null;
    const children = [];
    const systemKey = state.systemKey ?? activeSystemKey(store.get());
    const system = systemByKey(store.get(), systemKey);
    const agents = system?.agents ?? [];
    const agentKey = agentValid(systemKey, state.selectedAgent) ? state.selectedAgent : null;

    if (agents.length) {
      const agentDropdown = createDropdown({
        control: "agent",
        ariaLabel: "Agent",
        value: agentKey ?? "",
        disabled: state.loading,
        options: agents.map((agent) => ({ value: agent.key, label: agent.name || agent.key })),
        onSelect: (value) => {
          void switchAgent(value);
        },
      });
      children.push(
        h(
          "div.modelMenu__head",
          {},
          h("div.modelMenu__field.modelMenu__agentField", {}, h("span.modelMenu__fieldLabel", { text: "Agent" }), agentDropdown),
          state.saving ? h("span.modelMenu__status", { text: "Saving\u2026" }) : null,
        ),
      );
    }

    if (state.loading && !state.prefs) {
      children.push(h("p.modelMenu__note", { text: "Loading\u2026" }));
    } else if (state.prefs && agentKey) {
      children.push(mainSection(systemKey, agentKey));
      for (const tool of toolsForAgent(state.capabilities, agentKey)) {
        if (Array.isArray(tool.settings) && tool.settings.length) children.push(toolSection(tool));
      }
    }

    if (state.error) {
      children.push(h("p.modelMenu__error", { role: "alert", text: state.error }));
    }

    replace(container, ...children);
    if (focusedControl) pendingFocus = { control: focusedControl, value: focusedValue };
    if (!state.open) pendingFocus = null;
    if (pendingFocus) {
      const nodes = [...container.querySelectorAll(".modelMenu__control")];
      const node =
        nodes.find(
          (candidate) =>
            candidate.dataset.control === pendingFocus.control &&
            (pendingFocus.value === null || String(candidate.value ?? candidate.getAttribute("value") ?? "") === String(pendingFocus.value)),
        ) ?? nodes.find((candidate) => candidate.dataset.control === pendingFocus.control);
      // Disabled-триггер сфокусировать нельзя: pendingFocus доживёт до рендера
      // после завершения сохранения, где кнопка снова активна.
      if (node && !isDisabledNode(node)) {
        node.focus?.();
        if (document.activeElement === node) pendingFocus = null;
      }
    }
  }

  function closeMenu() {
    closeDropdown();
    if (!state.open) return;
    state.open = false;
    container.hidden = true;
    button?.setAttribute("aria-expanded", "false");
    // Закрыли раньше debounce — досылаем накопленное, а не теряем.
    void flushNow();
  }

  function openMenu() {
    if (state.open) return;
    state.open = true;
    container.hidden = false;
    button?.setAttribute("aria-expanded", "true");
    onOpen?.();
    render();
    void load({ focus: true });
  }

  function toggle() {
    if (state.open) closeMenu();
    else openMenu();
  }

  button?.addEventListener("click", (event) => {
    event?.stopPropagation?.();
    toggle();
  });
  document.addEventListener("pointerdown", (event) => {
    if (!state.open) return;
    const target = event.target;
    // Меню живёт в body вне попапа: клик по нему или по его триггеру —
    // не outside-click попапа, а взаимодействие самого listbox.
    if (openDropdown && (openDropdown.listbox.contains(target) || openDropdown.trigger.contains(target))) return;
    if (button?.contains(target)) return;
    if (container.contains(target)) {
      // Клик внутри попапа, но вне открытого меню: закрываем только меню.
      closeDropdown();
      return;
    }
    closeMenu();
  });
  document.addEventListener("keydown", (event) => {
    if (!state.open || event.key !== "Escape") return;
    if (openDropdown) {
      // Первый Escape закрывает только listbox и возвращает фокус триггеру;
      // попап закрывает следующий Escape (обработчик триггера останавливает
      // всплытие, сюда событие доходит лишь с прочего фокуса).
      closeDropdown({ focus: true });
      event.preventDefault?.();
      return;
    }
    closeMenu();
    button?.focus?.();
  });
  document.addEventListener("focusin", (event) => {
    if (pendingFocus && !container.contains(event.target)) pendingFocus = null;
  });
  // Прокрутка попапа/окна и ресайз уводят триггер — переставляем меню следом
  // (прокрутку самого меню не трогаем).
  const repositionDropdown = (event) => {
    if (!openDropdown || event?.target === openDropdown.listbox) return;
    positionDropdown(openDropdown);
  };
  document.addEventListener("scroll", repositionDropdown, true);
  if (typeof globalThis.addEventListener === "function") {
    globalThis.addEventListener("resize", repositionDropdown);
    // Смена активного профиля меняет каталог/цепочки: подпись композера и
    // открытый попап должны получить свежие resolved-данные, а не протухшие.
    globalThis.addEventListener("grid:profile-ready", () => void load({ force: true }));
  }

  if (container) container.hidden = true;
  button?.setAttribute("aria-expanded", "false");
  store.watch(["contextId", "systemKey", "agentKey", "systems", "defaultSystem"], () => void load());
  paintSummary();
  render();

  return {
    refresh: () => load({ force: true }),
    close: closeMenu,
    open: openMenu,
  };
}
