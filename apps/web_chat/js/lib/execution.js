/**
 * Where a chat's tools act: the server ("cloud") or one of the user's devices,
 * in a folder - and the memory that keeps that folder across switches.
 *
 * A chat keeps its own choice in its metadata (core/factory/execution.py); what
 * is *not* the chat's is the folder it last worked in on each target. That is
 * the same answer for every chat on this machine: a node the user pointed at
 * `/root/GridWorkspace/lightllm` opens there again, a folder chosen on one node
 * never travels to another, and going to the server and back costs nothing.
 *
 * The page mirrors that memory in localStorage, so a reload starts on the
 * device (and the folder) the user left, rather than on the server.
 */

export const CLOUD = "cloud";

/** Where the last chosen target and its folders are kept between page loads. */
export const EXECUTION_MEMORY_KEY = "grid.last-execution";

/** A device's target value (`device:<id>`), as the server spells it. */
export const targetOf = (device) => `device:${device?.device ?? ""}`;

/** The last segment of a path, whatever separators it uses. */
export function folderName(path) {
  const parts = String(path || "").split(/[\\/]+/).filter(Boolean);
  return parts.length ? parts[parts.length - 1] : String(path || "");
}

/**
 * A path as the crumbs of an address bar: `["/", "root", "GridWorkspace"]`.
 *
 * Every crumb carries the full path it stands for, so clicking one asks the
 * device for exactly that folder - the picker never rebuilds a path by joining
 * labels, which is how a Windows node and a POSIX one keep their own rules.
 * The root is its own crumb: `/` on POSIX, `C:\` on a drive, `\\server\share`
 * on a network path. Relative paths work too ("notes", "notes/deep").
 */
export function pathSegments(path) {
  const raw = String(path ?? "").trim();
  if (!raw) return [];
  const sep = raw.includes("\\") && !raw.includes("/") ? "\\" : "/";
  const crumbs = [];
  let base = "";
  let rest = raw;
  const drive = /^([A-Za-z]):/.exec(rest);
  if (drive) {
    base = `${drive[1]}:\\`;
    rest = rest.slice(2).replace(/^[\\/]+/, "");
  } else if (rest.startsWith("\\\\")) {
    const parts = rest.slice(2).split(/[\\/]+/).filter(Boolean);
    const head = parts.slice(0, 2);
    base = `\\\\${head.join("\\")}${head.length ? "\\" : ""}`;
    rest = parts.slice(2).join("\\");
  } else if (rest.startsWith("/")) {
    base = "/";
    rest = rest.replace(/^\/+/, "");
  }
  if (base) crumbs.push({ label: base, path: base, root: true });
  for (const name of rest.split(/[\\/]+/).filter(Boolean)) {
    base = /[\\/]$/.test(base) ? `${base}${name}` : base ? `${base}${sep}${name}` : name;
    crumbs.push({ label: name, path: base, root: false });
  }
  return crumbs;
}

/** The folder remembered for *target*, "" when nothing is. */
export function rememberedWorkdir(state, target) {
  const workdirs = state?.executionWorkdirs ?? {};
  const value = workdirs[target];
  return typeof value === "string" ? value : "";
}

/**
 * The folder *target* would work in, without asking the server.
 *
 * The order is the user's own: the folder this target was left in, then - when
 * the chat is on it already - the folder the chat says, then the folder the
 * node started in. Never another target's folder: a POSIX path on a Windows
 * node is not a folder at all.
 */
export function resolveWorkdir(state, target) {
  const remembered = rememberedWorkdir(state, target);
  if (remembered) return remembered;
  if (target && target === state?.executionTarget && state?.executionWorkdir) return state.executionWorkdir;
  const device = (state?.devices ?? []).find((item) => targetOf(item) === target);
  return device?.default_workdir || "";
}

/** The map with *target* set to *path*; an empty path forgets the entry. */
export function withWorkdir(workdirs, target, path) {
  const next = { ...(workdirs ?? {}) };
  if (!target) return next;
  if (typeof path === "string" && path) next[target] = path;
  else delete next[target];
  return next;
}

/** What the page remembers between loads: the target it was on, its folders. */
export function readExecutionMemory(storage = globalThis.localStorage) {
  try {
    const raw = storage?.getItem(EXECUTION_MEMORY_KEY);
    if (!raw) return null;
    const parsed = JSON.parse(raw);
    if (!parsed || typeof parsed !== "object") return null;
    const workdirs = {};
    for (const [key, value] of Object.entries(parsed.workdirs ?? {})) {
      if (typeof value === "string" && value) workdirs[key] = value;
    }
    return { target: typeof parsed.target === "string" && parsed.target ? parsed.target : CLOUD, workdirs };
  } catch {
    return null;
  }
}

/** Keep the target and its folders for the next load; false when storage refuses. */
export function writeExecutionMemory(state, storage = globalThis.localStorage) {
  try {
    const workdirs = {};
    for (const [key, value] of Object.entries(state?.executionWorkdirs ?? {})) {
      if (typeof value === "string" && value) workdirs[key] = value;
    }
    const target = typeof state?.executionTarget === "string" && state.executionTarget ? state.executionTarget : CLOUD;
    storage?.setItem(EXECUTION_MEMORY_KEY, JSON.stringify({ target, workdirs }));
    return true;
  } catch {
    return false;
  }
}
