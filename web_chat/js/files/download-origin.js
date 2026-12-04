/**
 * Where a download may be fetched from, when the deployment says so.
 *
 * A deployment may run a second, faster way to the same files (a BBR download
 * origin in front of the existing nginx - `deploy/bbr-ingress`). It says so in
 * exactly one place: a `<meta name="grid-download-origin">` in the page, which
 * only the server writes and only an administrator sets
 * (`GRID_DOWNLOAD_ORIGIN`, see `web_chat/download_origin.py`). With no such
 * tag - which is every deployment that has not opted in - everything below is
 * empty and the ordinary download is the one that runs.
 *
 * What is accepted is deliberately narrow: an `https` bare origin, no path, no
 * query, no credentials, never the page's own origin, and never another host -
 * only another port of the very host the page came from. The session cookie is
 * host-only, so a different host would be a different reader of the same file,
 * not a faster way to it. What is sent through it is narrower still: one route,
 * the file's own bytes, and only when the channel answers - the downloader
 * falls back to the standard origin itself.
 */

/** The `<meta>` the server writes when the mode is configured. */
export const DOWNLOAD_ORIGIN_META = "grid-download-origin";

/** The one route the speed origin carries (`nginx/download-origin.conf.template`). */
export const DOWNLOAD_PATH = "/api/workspace/files/";

/**
 * `https://host[:port]` for an administrator's value, or "" when it is not
 * exactly that: a URL with a path, a query, a fragment or credentials is a
 * sign of something other than a bare origin, and is refused rather than
 * "fixed up" into one.
 */
export function normalizeDownloadOrigin(value) {
  const text = String(value ?? "").trim();
  if (!text) return "";
  let target;
  try {
    target = new URL(text);
  } catch {
    return "";
  }
  if (target.protocol !== "https:") return "";
  if (target.username || target.password) return "";
  if (target.pathname !== "/" || target.search || target.hash) return "";
  return target.origin;
}

/**
 * The administrator's origin for this page, or "" when the mode is off.
 * Read from the document, never from the URL, storage or anything a sender
 * could name.
 */
export function downloadOrigin(doc = globalThis.document) {
  const content = doc?.querySelector?.(`meta[name="${DOWNLOAD_ORIGIN_META}"]`)?.getAttribute?.("content");
  return normalizeDownloadOrigin(content);
}

/** The hostname a URL names, lower-cased, or "" when it is not a URL. */
export function hostnameOf(value) {
  try {
    return new URL(String(value ?? "")).hostname.toLowerCase();
  } catch {
    return "";
  }
}

/**
 * Whether two origins name the same host - the condition under which the
 * speed origin may be used at all. Cookies are host-only, not origin-wide:
 * another port of this host reads the same session, another host does not.
 */
export function sameHost(origin, pageOrigin) {
  const speed = hostnameOf(normalizeDownloadOrigin(origin));
  const page = hostnameOf(pageOrigin);
  return Boolean(speed) && speed === page;
}

/**
 * The same download on the speed origin, or "" when *url* is not one this page
 * may move: the route must be the download route, the URL must live on the
 * page's own origin, and the target must be a different, valid origin on the
 * page's own host.
 *
 * @param {string} url a download URL as the app writes it (`/api/workspace/files/…?context=…`)
 * @param {string} origin the administrator's origin
 * @param {string} [pageOrigin] the page's own origin
 */
export function downloadUrlOnOrigin(url, origin, pageOrigin = globalThis.location?.origin) {
  const base = normalizeDownloadOrigin(origin);
  if (!base) return "";
  let target;
  try {
    target = new URL(String(url), pageOrigin || base);
  } catch {
    return "";
  }
  if (!target.pathname.startsWith(DOWNLOAD_PATH)) return "";
  if (target.pathname.length === DOWNLOAD_PATH.length) return "";
  if (/(^|\/)\.\.(\/|$)/.test(target.pathname)) return "";
  // Only our own download: a URL that already points somewhere else is not
  // ours to redirect, and the page's own origin is not the speed origin.
  if (target.origin !== pageOrigin) return "";
  if (target.origin === base) return "";
  // Same host, another port - nothing else. A tag naming another host is not
  // this deployment's channel and is ignored, not "corrected".
  if (!sameHost(base, pageOrigin)) return "";
  return `${base}${target.pathname}${target.search}`;
}
