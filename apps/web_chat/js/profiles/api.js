/**
 * HTTP-клиент /api/model-profiles.
 *
 * Отдельный маленький запрос, чтобы модуль профилей не требовал правки
 * общего js/net/api.js: GET читает снимок, PUT присылает либо пользовательскую
 * часть {active, personal}, либо административную {types, profiles, orchestrate}.
 * Сервер возвращает тот же снимок, что и GET.
 */

async function request(fetchImpl, url, options = {}) {
  const response = await fetchImpl(url, options);
  const payload = await response.json().catch(() => null);
  if (response.status === 401) {
    globalThis.location?.assign?.("/login");
    throw new Error("Signed out");
  }
  if (!response.ok) {
    const detail = payload?.detail || payload?.reason || `Request failed (${response.status})`;
    const error = new Error(typeof detail === "string" ? detail : JSON.stringify(detail));
    error.status = response.status;
    error.payload = payload;
    throw error;
  }
  return payload;
}

/** API профилей поверх переданного fetch (по умолчанию глобального). */
export function createProfilesApi(fetchImpl = (...args) => globalThis.fetch(...args)) {
  const json = (method, body) => ({
    method,
    headers: { "Content-Type": "application/json", Accept: "application/json" },
    body: JSON.stringify(body),
  });
  return {
    get: () => request(fetchImpl, "/api/model-profiles", { cache: "no-store", headers: { Accept: "application/json" } }),
    put: (body) => request(fetchImpl, "/api/model-profiles", json("PUT", body)),
  };
}

export const profilesApi = createProfilesApi();
