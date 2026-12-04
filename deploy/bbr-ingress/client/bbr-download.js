/**
 * STAGING OPT-IN ONLY - not imported by any page.
 *
 * SUPERSEDED (bead prj-85e49ca5-12): the app now integrates the channel itself
 * - `web_chat/js/files/download-origin.js` (the administrator's tag) and
 * `downloadFileResumable({ origin })` in `web_chat/js/files/transfer.js` -
 * which does not wrap the global `fetch`. Kept as the bead-11 artifact and its
 * test; do not ship it.
 *
 * Sends the files page's ordinary download requests to the read-only BBR
 * origin (`https://<same host>:<port>/api/workspace/files/...`) and falls back
 * to the usual origin when that channel cannot answer.
 *
 * Nothing here is active until someone calls `enable()` on purpose (a staging
 * build, or a devtools snippet on a machine being measured). The shipped app
 * does not load this file, so the default download is byte-for-byte the one it
 * was before.
 *
 * Why a `fetch` wrapper and not a page edit: the resumable downloader asks for
 * 32 MiB ranges with `Range`/`If-Range` and `credentials: "same-origin"`. The
 * BBR origin is the same name on another port, i.e. another origin, so the
 * wrapper has to do exactly two things per range: point it at that origin and
 * ask for credentials ("include"), then hand every header and the response
 * back untouched. If the channel is down, the same request goes to the
 * original URL, so a resume continues where it was.
 *
 * The wrapper only ever touches GET/HEAD of `/api/workspace/files/...` on the
 * page's own host. Other paths, methods and hosts pass through untouched.
 */

/** The one route the BBR origin carries (see nginx/download-origin.conf.template). */
export const DOWNLOAD_PATH = "/api/workspace/files/";

/** Upstream statuses that mean "this hop could not deliver it", not "refused". */
export const FALLBACK_STATUSES = [421, 502, 503, 504];

function isDownloadPath(pathname) {
  if (!String(pathname).startsWith(DOWNLOAD_PATH)) return false;
  if (String(pathname).slice(DOWNLOAD_PATH.length).length === 0) return false;
  return !/(^|\/)\.\.(\/|$)/.test(pathname);
}

/**
 * The URL of the same download on the BBR origin, or null when `input` is not
 * a request this wrapper should touch.
 *
 * @param {string|URL} input a relative download URL (the app's form)
 * @param {string} origin e.g. "https://geocrs.ru:18443"
 * @param {string} [pageOrigin] the page's origin, to refuse other hosts
 */
export function toBbrUrl(input, origin, pageOrigin) {
  let url;
  try {
    url = new URL(String(input), pageOrigin || "https://page.invalid");
  } catch {
    return null;
  }
  if (!isDownloadPath(url.pathname)) return null;
  if (pageOrigin && url.origin !== pageOrigin) return null;
  let target;
  try {
    target = new URL(origin);
  } catch {
    return null;
  }
  if (target.protocol !== "https:") return null;
  const out = new URL(url.pathname + url.search, target.origin + "/");
  return out.href;
}

function methodOf(input, init) {
  if (init?.method) return String(init.method).toUpperCase();
  if (input && typeof input === "object" && input.method) return String(input.method).toUpperCase();
  return "GET";
}

function urlOf(input) {
  if (typeof input === "string") return input;
  if (input instanceof URL) return input.href;
  if (typeof input === "object" && input && "url" in input) return input.url;
  return String(input);
}

/**
 * A `fetch` that routes downloads through the BBR origin.
 *
 * @param {object} options
 * @param {string} options.origin the BBR origin, e.g. "https://geocrs.ru:18443"
 * @param {Function} [options.fetchImpl] the fetch to wrap (tests inject one)
 * @param {string} [options.pageOrigin] defaults to `location.origin`
 * @param {number[]} [options.fallbackStatuses]
 * @param {(reason: string, url: string) => void} [options.onFallback]
 * @returns {Function} a fetch-compatible function
 */
export function createBbrFetch({
  origin,
  fetchImpl = globalThis.fetch,
  pageOrigin = globalThis.location?.origin,
  fallbackStatuses = FALLBACK_STATUSES,
  onFallback = null,
} = {}) {
  if (typeof fetchImpl !== "function") throw new TypeError("A fetch implementation is required.");
  const bbrOrigin = String(origin || "").replace(/\/+$/, "");
  if (!bbrOrigin) throw new TypeError("A BBR origin is required.");

  const fallback = (input, init, reason) => {
    try {
      onFallback?.(reason, urlOf(input));
    } catch {
      /* a view that throws must not stop the download */
    }
    return fetchImpl(input, init);
  };

  return async function bbrFetch(input, init = {}) {
    const method = methodOf(input, init);
    if (method !== "GET" && method !== "HEAD") return fetchImpl(input, init);
    const target = toBbrUrl(urlOf(input), bbrOrigin, pageOrigin);
    if (!target) return fetchImpl(input, init);

    const routed = {
      ...init,
      // the app asks for "same-origin", which would carry no cookie to the
      // other port; the BBR origin is the same site, so credentials travel.
      credentials: init.credentials === "omit" ? "omit" : "include",
      mode: "cors",
    };
    let response;
    try {
      response = await fetchImpl(target, routed);
    } catch (error) {
      if (error?.name === "AbortError") throw error;
      return fallback(input, init, `network: ${error?.message ?? error}`);
    }
    if (fallbackStatuses.includes(response.status)) {
      try {
        await response.body?.cancel?.();
      } catch {
        /* the body may already be gone */
      }
      return fallback(input, init, `status ${response.status}`);
    }
    return response;
  };
}

/**
 * Install the wrapper over `globalThis.fetch`. Returns `disable()`.
 * Refuses a second install of its own wrapper (the state is module-level).
 */
let installed = null;
export function enable(options = {}) {
  if (installed) return installed.disable;
  const base = options.fetchImpl ?? globalThis.fetch;
  const wrapped = createBbrFetch({ ...options, fetchImpl: base });
  globalThis.fetch = wrapped;
  const disable = () => {
    if (globalThis.fetch === wrapped) globalThis.fetch = base;
    installed = null;
  };
  installed = { wrapped, disable };
  return disable;
}

export function enabled() {
  return installed !== null;
}
