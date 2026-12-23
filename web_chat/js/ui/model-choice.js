/**
 * Выбор модели чата и фактическая модель хода: чистые преобразования карты
 * предпочтений (web_chat.model_preference) и снимка хода (model_selection).
 *
 * Здесь нет DOM и сети: области не смешиваются именно на этом уровне.
 * Запись относится ровно к одной паре system/agent (или отдельно к
 * orchestrate); отсутствующая пара — штатный Auto; ручной выбор никогда не
 * переносится на другую пару при смене активной системы.
 */

export const EFFORTS = ["none", "low", "medium", "high", "xhigh"];

const cloneEntry = (entry) => ({
  mode: entry?.mode === "manual" ? "manual" : "auto",
  model_key: entry?.mode === "manual" && entry.model_key ? String(entry.model_key) : null,
  effort: entry?.mode === "manual" && entry.effort ? String(entry.effort) : null,
});

/** Полная карта в канонической форме PUT: чужие пары и orchestrate как есть. */
export function normalizePreferences(raw) {
  const targets = {};
  for (const [systemKey, agents] of Object.entries(raw?.targets ?? {})) {
    if (!agents || typeof agents !== "object") continue;
    const parsed = {};
    for (const [agentKey, entry] of Object.entries(agents)) {
      if (agentKey) parsed[agentKey] = cloneEntry(entry);
    }
    if (Object.keys(parsed).length) targets[systemKey] = parsed;
  }
  return { targets, orchestrate: normalizeOrchestrate(raw?.orchestrate) };
}

/**
 * Orchestrate по системам: каноническая форма {systems, fallback}.
 * Старая запись одним объектом {mode, ...} — легаси-fallback для всех
 * систем без своей записи (совместимость); plain-карта {system: entry}
 * читается как systems без fallback.
 */
export function normalizeOrchestrate(raw) {
  if (!raw || typeof raw !== "object") return { systems: {}, fallback: null };
  if ("mode" in raw) return { systems: {}, fallback: cloneEntry(raw) };
  if ("systems" in raw || "fallback" in raw) {
    const systems = {};
    for (const [systemKey, entry] of Object.entries(raw.systems ?? {})) {
      if (systemKey) systems[systemKey] = cloneEntry(entry);
    }
    return { systems, fallback: raw.fallback ? cloneEntry(raw.fallback) : null };
  }
  const systems = {};
  for (const [systemKey, entry] of Object.entries(raw)) {
    if (systemKey) systems[systemKey] = cloneEntry(entry);
  }
  return { systems, fallback: null };
}

/** Запись одной пары; отсутствующая пара — Auto, а не чужой ручной выбор. */
export function entryFor(preferences, systemKey, agentKey) {
  if (!systemKey || !agentKey) return cloneEntry(null);
  return cloneEntry(preferences?.targets?.[systemKey]?.[agentKey]);
}

/** Запись orchestrate: отдельная область, не пара system/agent. */
export function orchestrateEntry(preferences, systemKey) {
  const orch = normalizeOrchestrate(preferences?.orchestrate);
  if (systemKey) return cloneEntry(orch.systems[systemKey] ?? orch.fallback);
  return cloneEntry(orch.fallback);
}

/**
 * Новая карта с записью одной пары. Auto снимает запись пары (как серверный
 * ``with_target``), пустая система из карты уходит; остальные пары и
 * orchestrate не трогаются.
 */
export function withTarget(preferences, systemKey, agentKey, entry) {
  const next = normalizePreferences(preferences);
  const clean = cloneEntry(entry);
  if (!systemKey || !agentKey) return next;
  if (clean.mode === "auto") {
    delete next.targets[systemKey]?.[agentKey];
    if (next.targets[systemKey] && !Object.keys(next.targets[systemKey]).length) {
      delete next.targets[systemKey];
    }
  } else {
    (next.targets[systemKey] ??= {})[agentKey] = clean;
  }
  return next;
}

/** Новая карта с записью orchestrate; пары и чужие системы не трогаются. */
export function withOrchestrate(preferences, entry, systemKey) {
  const next = normalizePreferences(preferences);
  if (systemKey) {
    next.orchestrate.systems[systemKey] = cloneEntry(entry);
  } else {
    next.orchestrate.fallback = cloneEntry(entry);
  }
  return next;
}

/**
 * Активная система области меню: закреплённая маршрутом система, иначе
 * единственная/default, иначе первая из списка сервера. Это область каталога и
 * записи пары, а не пин маршрута: route-picker store.menu не меняет.
 */
export function activeSystemKey(state) {
  if (state?.systemKey) return state.systemKey;
  const systems = state?.systems ?? [];
  if (systems.length === 1) return systems[0].key;
  if (state?.defaultSystem && systems.some((system) => system.key === state.defaultSystem)) {
    return state.defaultSystem;
  }
  return systems[0]?.key ?? null;
}

/** Система из списка маршрутов по ключу (или null, когда её больше нет). */
export function systemByKey(state, systemKey) {
  return (state?.systems ?? []).find((system) => system.key === systemKey) ?? null;
}

/**
 * Агент области, когда маршрут агента не закрепляет: сначала агент с уже
 * сохранённым ручным выбором именно этой системы, затем default агента
 * системы, затем первый. Чужой manual сюда не подтягивается.
 */
export function defaultAgentKey(state, systemKey, preferences) {
  const system = systemByKey(state, systemKey);
  const agents = system?.agents ?? [];
  if (!agents.length) return null;
  const manual = agents.find(
    (agent) => entryFor(preferences, systemKey, agent.key).mode === "manual",
  );
  if (manual) return manual.key;
  if (system.default_agent && agents.some((agent) => agent.key === system.default_agent)) {
    return system.default_agent;
  }
  return agents[0].key;
}

/** Пара области: закреплённый маршрут целиком, иначе default-агент системы. */
export function scopeFor(state, preferences) {
  const systemKey = activeSystemKey(state);
  const system = systemByKey(state, systemKey);
  const agentKey = state?.agentKey ?? defaultAgentKey(state, systemKey, preferences);
  return {
    systemKey,
    agentKey: agentKey && system?.agents?.some((agent) => agent.key === agentKey) ? agentKey : null,
    systemName: system?.name ?? systemKey,
    agentName:
      system?.agents?.find((agent) => agent.key === (agentKey ?? state?.agentKey))?.name ??
      agentKey ??
      state?.agentKey ??
      null,
    routePinned: Boolean(state?.systemKey && state?.agentKey),
  };
}

/** Человеческое имя модели из спецификации каталога; ключ — запасной вариант. */
export function modelLabel(catalog, key) {
  if (!key) return "";
  const spec = catalog?.[key];
  if (!spec || typeof spec !== "object") return String(key);
  const name = spec.name || spec.label || "";
  const provider = spec.provider || "";
  return [name && name !== key ? name : key, provider && provider !== name ? provider : ""]
    .filter(Boolean)
    .join(" · ");
}

/**
 * Усилия одной модели из серверного ``model_efforts``: пустой список значит
 * «reasoning выключен, усилия нет», отсутствие карты — канонический список.
 */
export function effortsFor(modelEfforts, key) {
  if (!key) return [...EFFORTS];
  const known = modelEfforts?.[key];
  if (!Array.isArray(known)) return [...EFFORTS];
  return known.filter((effort) => EFFORTS.includes(effort));
}

/** Запись, которую каталог области реально примет: чужой ключ/effort не едут. */
export function sanitizeEntry(entry, catalog, modelEfforts) {
  const clean = cloneEntry(entry);
  if (clean.mode !== "manual") return { mode: "auto", model_key: null, effort: null };
  if (!clean.model_key || !catalog || !(clean.model_key in catalog)) {
    return { mode: "auto", model_key: null, effort: null };
  }
  if (clean.effort && !effortsFor(modelEfforts, clean.model_key).includes(clean.effort)) {
    clean.effort = null;
  }
  if (!effortsFor(modelEfforts, clean.model_key).length) clean.effort = null;
  return clean;
}

/**
 * Обобщённые настройки инструментов {system:{tool:{field:value}}} — карта
 * PUT полностью: чужие системы и инструменты сохраняются как пришли с
 * сервера, null-значения не едут (сервер их трактует как «не задано»),
 * пустая запись инструмента сохраняется — для легаси-инструмента это явный
 * сброс в Auto на серверной сшивке.
 */
export function normalizeToolSettings(raw) {
  const out = {};
  for (const [systemKey, tools] of Object.entries(raw ?? {})) {
    if (!systemKey || !tools || typeof tools !== "object") continue;
    const parsedTools = {};
    for (const [toolKey, values] of Object.entries(tools)) {
      if (!toolKey || !values || typeof values !== "object") continue;
      const parsed = {};
      for (const [field, value] of Object.entries(values)) {
        if (field && value !== null && value !== undefined) parsed[field] = value;
      }
      parsedTools[toolKey] = parsed;
    }
    if (Object.keys(parsedTools).length) out[systemKey] = parsedTools;
  }
  return out;
}

/** Новая карта tool_settings с одним полем одного инструмента (null — снять). */
export function withToolSetting(toolSettings, systemKey, toolKey, field, value) {
  const next = normalizeToolSettings(toolSettings);
  if (!systemKey || !toolKey || !field) return next;
  const values = { ...(next[systemKey]?.[toolKey] ?? {}) };
  if (value === null || value === undefined) delete values[field];
  else values[field] = value;
  (next[systemKey] ??= {})[toolKey] = values;
  return next;
}

/** Инструменты агента из серверных capabilities; нет схемы — пустой список. */
export function toolsForAgent(capabilities, agentKey) {
  const tools = capabilities?.agents?.[agentKey]?.tools;
  return Array.isArray(tools) ? tools.filter((tool) => tool && tool.tool_key) : [];
}

/**
 * Значения одного инструмента попапа: сохранённая запись карты побеждает
 * снимок capabilities (после правки поле снято — пустой объект, а не
 * значение из снимка), до первой записи снимок даёт дефолты сервера.
 */
export function toolSettingValues(toolSettings, systemKey, tool) {
  const saved = toolSettings?.[systemKey]?.[tool?.tool_key];
  if (saved && typeof saved === "object") return saved;
  return tool?.values && typeof tool.values === "object" ? tool.values : {};
}

const text = (value) => (typeof value === "string" && value.trim() ? value.trim() : "");

/**
 * Фактическая модель хода из живого кадра, ``answer_model`` и снимка
 * ``model_selection`` одним объектом: chosen/ключ, переключатель ``from``,
 * провайдер/метка/усилие — только когда их назвал сервер.
 */
export function actualModel(answerModel, selection) {
  const chosen = text(selection?.chosen) || text(answerModel?.key) || text(selection?.resolved_key);
  if (!chosen) return null;
  const chain = Array.isArray(selection?.chain)
    ? selection.chain.filter((key) => typeof key === "string" && key)
    : [];
  const from =
    text(answerModel?.from) && answerModel.from !== chosen
      ? answerModel.from
      : chain.length && chain[0] !== chosen
        ? chain[0]
        : null;
  return {
    key: chosen,
    from,
    provider: text(selection?.provider) || text(answerModel?.provider),
    label: text(selection?.label) || text(answerModel?.label),
    effort: text(selection?.effort) || text(answerModel?.effort),
    mode: selection?.mode === "manual" ? "manual" : selection?.mode === "auto" ? "auto" : null,
    requestedKey: text(selection?.requested_key) || null,
    resolvedKey: text(selection?.resolved_key) || null,
    chain,
    skipped: Array.isArray(selection?.skipped)
      ? selection.skipped.filter((item) => item && typeof item?.key === "string" && item.key)
      : [],
  };
}

/** Подпись финала: фактическая модель и усилие коротко, без деталей цепочки. */
export function finalModelText(model) {
  if (!model?.key) return "";
  return [model.key, model.effort].filter(Boolean).join(" · ");
}

/** Заголовок чипа модели: что выбрано, кто ответил, цепочка и пропуски. */
export function modelChipTitle(model) {
  if (!model?.key) return "";
  const lines = [];
  if (model.mode === "manual") {
    lines.push(
      model.requestedKey && model.requestedKey !== model.key
        ? `Manual choice for this chat: ${model.requestedKey} (resolved to ${model.resolvedKey || model.key}); answered by ${model.key}`
        : `Manual choice for this chat: ${model.key}; answered by ${model.key}`,
    );
  } else if (model.from) {
    lines.push(`Answered by ${model.key} after ${model.from} could not take this request`);
  } else {
    lines.push(`The model that answered this turn: ${model.key}`);
  }
  const named = [
    model.label && model.label !== model.key ? `label: ${model.label}` : "",
    model.provider ? `provider: ${model.provider}` : "",
    model.effort ? `effort: ${model.effort}` : "",
  ].filter(Boolean);
  if (named.length) lines.push(named.join(" · "));
  if (model.chain.length > 1) lines.push(`Chain: ${model.chain.join(" → ")}`);
  for (const skip of model.skipped) {
    if (skip.key !== model.key) lines.push(`Skipped ${skip.key}${skip.reason ? `: ${skip.reason}` : ""}`);
  }
  return lines.join("\n");
}
