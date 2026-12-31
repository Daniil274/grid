/**
 * Чистые операции над профилями моделей (контракт GET/PUT /api/model-profiles).
 *
 * Здесь нет DOM и сети: только нормализация ответа, черновики для
 * пользовательской и административной частей, правки упорядоченных цепочек
 * и проверки. Никаких жёстких рангов и эксклюзивности моделей: одна и та же
 * модель свободно входит в несколько типов, tiers и профилей.
 */

export const clone = (value) => (value == null ? value : JSON.parse(JSON.stringify(value)));

const objectOf = (value) => (value && typeof value === "object" && !Array.isArray(value) ? value : {});
const textOf = (value, fallback = "") => (typeof value === "string" ? value : fallback);
const uniqueStrings = (list) => {
  const seen = new Set();
  const out = [];
  for (const item of Array.isArray(list) ? list : []) {
    if (typeof item !== "string") continue;
    const value = item.trim();
    if (!value || seen.has(value)) continue;
    seen.add(value);
    out.push(value);
  }
  return out;
};

/** Нормализованная форма одного профиля: имя, провайдеры, цепочки по типам. */
export function normalizeProfile(raw) {
  const source = objectOf(raw);
  const types = {};
  for (const [typeId, chain] of Object.entries(objectOf(source.types))) {
    if (!typeId) continue;
    types[typeId] = uniqueStrings(chain);
  }
  return {
    name: textOf(source.name),
    providers: uniqueStrings(source.providers),
    types,
  };
}

/** Нормализованная карта профилей (встроенные либо личные). */
export function normalizeProfileMap(raw) {
  const out = {};
  for (const [id, profile] of Object.entries(objectOf(raw))) {
    if (!id) continue;
    out[id] = normalizeProfile(profile);
  }
  return out;
}

/** Нормализованный ответ GET /api/model-profiles. */
export function normalizeModelProfiles(raw) {
  const source = objectOf(raw);

  const types = {};
  for (const [id, label] of Object.entries(objectOf(source.types))) {
    if (!id) continue;
    types[id] = textOf(label, id) || id;
  }

  const models = {};
  for (const [key, model] of Object.entries(objectOf(source.models))) {
    if (!key) continue;
    const entry = objectOf(model);
    models[key] = {
      name: textOf(entry.name, key) || key,
      provider: textOf(entry.provider),
    };
  }

  const providers = {};
  for (const [id, provider] of Object.entries(objectOf(source.providers))) {
    if (!id) continue;
    const entry = objectOf(provider);
    providers[id] = {
      name: textOf(entry.name, id) || id,
      connected: Boolean(entry.connected),
      kind: textOf(entry.kind),
      personal: Boolean(entry.personal),
      personal_key_allowed: Boolean(entry.personal_key_allowed),
      credential_kind: textOf(entry.credential_kind),
      base_url: textOf(entry.base_url),
      personal_models: clone(objectOf(entry.personal_models)),
    };
  }

  const orchestrateRaw = objectOf(source.orchestrate);
  const tiers = {};
  for (const [tierId, typeId] of Object.entries(objectOf(orchestrateRaw.tiers))) {
    if (!tierId) continue;
    tiers[tierId] = textOf(typeId);
  }

  return {
    admin: Boolean(source.admin),
    // Старый сервер (до рестарта) не умеет хранить выбор активного профиля
    // лично у администратора: без флага клиент не рискует менять глобальный выбор.
    personal_active_supported: Boolean(source.personal_active_supported),
    types,
    profiles: normalizeProfileMap(source.profiles),
    personal: normalizeProfileMap(source.personal),
    active: textOf(source.active),
    models,
    providers,
    orchestrate: {
      default: textOf(orchestrateRaw.default),
      tiers,
    },
  };
}

/** Черновик редактирования из снимка сервера. */
export function draftFromSnapshot(snapshot) {
  return {
    active: snapshot.active || "",
    personal: clone(snapshot.personal),
    types: clone(snapshot.types),
    profiles: clone(snapshot.profiles),
    orchestrate: clone(snapshot.orchestrate),
    connectionsChanged: false,
  };
}

/** Тело пользовательского PUT: personal без active (active сохраняется отдельно). */
export function userPayload(draft) {
  const payload = { personal: clone(draft.personal ?? {}) };
  // Персональные провайдеры/модели добавляются, только когда их меняли.
  if (draft.connectionsChanged) {
    payload.providers = clone(draft.providers ?? {});
    payload.models = clone(draft.models ?? {});
  }
  return payload;
}

/** Тело PUT выбора активного профиля: строго {active}. */
export function activePayload(rawId) {
  return { active: String(rawId ?? "").trim() };
}

/** Стабильное сравнение нормализованных данных (порядок ключей не важен). */
export function sameData(left, right) {
  const canonical = (value) => {
    if (Array.isArray(value)) return value.map(canonical);
    if (value && typeof value === "object") {
      const out = {};
      for (const key of Object.keys(value).sort()) out[key] = canonical(value[key]);
      return out;
    }
    return value;
  };
  return JSON.stringify(canonical(left)) === JSON.stringify(canonical(right));
}

/** Тело административного PUT: только types, profiles, orchestrate. */
export function adminPayload(draft) {
  return {
    types: clone(draft.types),
    profiles: clone(draft.profiles),
    orchestrate: clone(draft.orchestrate),
  };
}

/** Слаг идентификатора из произвольной подписи. */
export function slugify(value, fallback = "profile") {
  const slug = String(value ?? "")
    .trim()
    .toLowerCase()
    .replace(/[^\p{L}\p{N}]+/gu, "-")
    .replace(/^-+|-+$/g, "");
  return slug || fallback;
}

/** Уникальный идентификатор рядом с существующими ключами карты. */
export function uniqueId(base, existing, fallback = "item") {
  const root = slugify(base, fallback);
  if (!Object.prototype.hasOwnProperty.call(existing, root)) return root;
  let index = 2;
  while (Object.prototype.hasOwnProperty.call(existing, `${root}-${index}`)) index += 1;
  return `${root}-${index}`;
}

/** Видимое имя профиля (никогда не пустая строка). */
export function profileName(id, profile) {
  return textOf(profile?.name).trim() || id;
}

/** Название типа; если тип удалён, показываем id как есть. */
export function typeLabel(types, typeId) {
  return types?.[typeId] ?? typeId;
}

/** Название модели по каталогу. */
export function modelName(models, key) {
  return models?.[key]?.name || key;
}

/** Подпись модели с провайдером: «name · provider name». */
export function modelLabel(models, providers, key) {
  const model = models?.[key];
  if (!model) return key;
  const provider = model.provider ? providers?.[model.provider]?.name || model.provider : "";
  return provider ? `${model.name || key} · ${provider}` : model.name || key;
}

/** Модели, подходящие профилю: выбранные провайдеры (или весь каталог). */
export function modelsForProfile(models, providers, profile) {
  const allowed = new Set(profile?.providers ?? []);
  return Object.keys(models ?? {})
    .filter((key) => !allowed.size || allowed.has(models[key].provider) || !models[key].provider)
    .sort((left, right) => modelLabel(models, providers, left).localeCompare(modelLabel(models, providers, right)));
}

/** Цепочка типа в профиле (пустой массив, если её ещё нет). */
export function chainOf(profile, typeId) {
  return Array.isArray(profile?.types?.[typeId]) ? profile.types[typeId] : [];
}

/** Добавить модель в конец цепочки типа; дубликат внутри одной цепочки не нужен. */
export function addModel(profile, typeId, modelKey) {
  if (!profile || !typeId || !modelKey) return false;
  profile.types ??= {};
  const chain = chainOf(profile, typeId);
  if (chain.includes(modelKey)) return false;
  profile.types[typeId] = [...chain, modelKey];
  return true;
}

/** Переставить модель в цепочке на один шаг (delta = -1 вверх, +1 вниз). */
export function moveModel(profile, typeId, index, delta) {
  const chain = chainOf(profile, typeId);
  const target = index + delta;
  if (index < 0 || index >= chain.length || target < 0 || target >= chain.length) return false;
  const next = [...chain];
  [next[index], next[target]] = [next[target], next[index]];
  profile.types[typeId] = next;
  return true;
}

/** Убрать модель из цепочки типа. */
export function removeModel(profile, typeId, index) {
  const chain = chainOf(profile, typeId);
  if (index < 0 || index >= chain.length) return false;
  const next = chain.filter((_, position) => position !== index);
  if (next.length) profile.types[typeId] = next;
  else delete profile.types[typeId];
  return true;
}

/** Добавить тип; id и подпись обязательны и не должны повторяться. */
export function addType(types, rawId, rawLabel) {
  const id = String(rawId ?? "").trim();
  const label = String(rawLabel ?? "").trim() || id;
  if (!id) return { ok: false, error: "Enter a type id." };
  if (Object.prototype.hasOwnProperty.call(types, id)) return { ok: false, error: `Type "${id}" already exists.` };
  types[id] = label;
  return { ok: true, id };
}

/** Удалить тип и вычистить ссылки на него из профилей и Orchestrate. */
export function removeType(draft, typeId) {
  delete draft.types[typeId];
  for (const map of [draft.profiles, draft.personal]) {
    for (const profile of Object.values(map ?? {})) {
      if (profile?.types && Object.prototype.hasOwnProperty.call(profile.types, typeId)) {
        delete profile.types[typeId];
      }
    }
  }
  if (draft.orchestrate?.tiers) {
    for (const [tierId, mapped] of Object.entries(draft.orchestrate.tiers)) {
      if (mapped === typeId) delete draft.orchestrate.tiers[tierId];
    }
  }
  if (draft.orchestrate?.default === typeId) {
    draft.orchestrate.default = Object.keys(draft.types)[0] ?? "";
  }
}

/** Добавить динамический tier Orchestrate → тип. */
export function addTier(orchestrate, rawId, typeId) {
  const id = String(rawId ?? "").trim();
  if (!id) return { ok: false, error: "Enter a tier id." };
  orchestrate.tiers ??= {};
  if (Object.prototype.hasOwnProperty.call(orchestrate.tiers, id)) {
    return { ok: false, error: `Tier "${id}" already exists.` };
  }
  orchestrate.tiers[id] = textOf(typeId);
  return { ok: true, id };
}

/** Удалить tier Orchestrate. */
export function removeTier(orchestrate, tierId) {
  if (!orchestrate?.tiers) return false;
  if (!Object.prototype.hasOwnProperty.call(orchestrate.tiers, tierId)) return false;
  delete orchestrate.tiers[tierId];
  return true;
}

/** Новый личный профиль (Custom или именованный смешанный). */
export function createPersonalProfile(personal, rawId, rawName, providers = []) {
  const id = String(rawId ?? "").trim() || slugify(rawName, "profile");
  if (Object.prototype.hasOwnProperty.call(personal, id)) {
    return { ok: false, error: `Profile "${id}" already exists.` };
  }
  personal[id] = {
    name: String(rawName ?? "").trim() || id,
    providers: uniqueStrings(providers),
    types: {},
  };
  return { ok: true, id };
}

/** Первый доступный профиль после удаления активного. */
export function firstProfileId(snapshot, draft = draftFromSnapshot(snapshot)) {
  return Object.keys(draft.personal ?? {})[0] ?? Object.keys(draft.profiles ?? {})[0] ?? "";
}

/**
 * Есть ли в профиле хотя бы одна заполненная цепочка типа.
 */
export function profileHasChain(profile) {
  return Object.values(profile?.types ?? {}).some(
    (chain) => Array.isArray(chain) && chain.some((item) => typeof item === "string" && item.trim()),
  );
}

/**
 * Профиль действительно рабочий: в цепочке есть модель подключённого
 * провайдера. Встроенный custom без своих цепочек наследует текущий конфиг
 * и рабочий, если подключён хотя бы один провайдер сервера.
 */
export function profileIsWorking(snapshot, id, profile) {
  if (!snapshot || !profile) return false;
  const providers = snapshot.providers ?? {};
  if (!profileHasChain(profile)) {
    const builtinCustom = id === "custom" && !Object.prototype.hasOwnProperty.call(snapshot.personal ?? {}, "custom");
    return builtinCustom && Object.values(providers).some((provider) => Boolean(provider?.connected));
  }
  for (const chain of Object.values(profile.types ?? {})) {
    for (const modelKey of Array.isArray(chain) ? chain : []) {
      const providerId = snapshot.models?.[modelKey]?.provider;
      if (providerId && providers?.[providerId]?.connected) return true;
    }
  }
  return false;
}

/** Есть ли в снимке хоть один рабочий выбор (личный или встроенный). */
export function hasWorkingProfile(snapshot) {
  if (!snapshot) return false;
  const personal = snapshot.personal ?? {};
  const profiles = snapshot.profiles ?? {};
  const active = snapshot.active || "";
  const activeProfile = personal[active] ?? profiles[active];
  if (activeProfile && profileIsWorking(snapshot, active, activeProfile)) return true;
  for (const [id, profile] of Object.entries(personal)) {
    if (profileIsWorking(snapshot, id, profile)) return true;
  }
  for (const [id, profile] of Object.entries(profiles)) {
    if (profileIsWorking(snapshot, id, profile)) return true;
  }
  return false;
}

/**
 * Проверить административный черновик перед PUT.
 * Возвращает список понятных ошибок; пустой список — можно сохранять.
 */
export function validateAdminDraft(draft) {
  const errors = [];
  const typeIds = Object.keys(draft.types ?? {});
  if (!typeIds.length) errors.push("Add at least one model type.");
  for (const [id, label] of Object.entries(draft.types ?? {})) {
    if (!String(id).trim()) errors.push("A type id cannot be empty.");
    if (!String(label ?? "").trim()) errors.push(`Type "${id}" has an empty label.`);
  }
  const orchestrate = draft.orchestrate ?? {};
  if (typeIds.length && orchestrate.default && !typeIds.includes(orchestrate.default)) {
    errors.push(`Orchestrate default points at unknown type "${orchestrate.default}".`);
  }
  for (const [tierId, typeId] of Object.entries(orchestrate.tiers ?? {})) {
    if (!String(tierId).trim()) errors.push("A tier id cannot be empty.");
    if (!typeIds.includes(typeId)) {
      errors.push(`Tier "${tierId}" points at unknown type "${typeId || "—"}".`);
    }
  }
  for (const [id, profile] of Object.entries(draft.profiles ?? {})) {
    if (!String(profile?.name ?? "").trim()) errors.push(`Built-in profile "${id}" has an empty name.`);
  }
  return errors;
}
