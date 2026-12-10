/**
 * Who a replica is from, as a coloured badge.
 *
 * The colour is hashed from the executor's stable identity (`author_key`:
 * a `system/agent` pair, a sub-agent's configured key, or an orchestrator
 * handle that is reused when the same executor is contacted again) - never
 * from the display name, the model, or the run, so a rename, a model switch
 * or a new turn keeps the same executor the same colour, and two executors
 * sharing a name do not share one.
 *
 * No identity is shown as an unknown author, never as "Grid": "Grid" was
 * the fallback label for a replica nobody had named, which credited the
 * platform with words an executor (or nobody recorded) actually wrote. A
 * genuine system bubble still says "System" - that is a role, set by the
 * caller, not a guess at an author.
 */

export const UNKNOWN_AUTHOR = "Unknown author";

/** Role words the server once used as author fallbacks: not a person's name. */
const ROLE_WORDS = new Set(["assistant", "grid", "user"]);

/** Trimmed text of a wire value, or "" when it carries nothing. */
function text(value) {
  if (value == null) return "";
  return String(value).trim();
}

/** The last segment of an identity, for display when no name was stored. */
function keyLabel(key) {
  return key.split("/").pop() || key;
}

/**
 * Resolve a display name and an identity into the badge's {name, key}.
 * A keyed name is trusted even when it coincides with a role word (an agent
 * really may be called Grid); an unkeyed role word names nobody, so it
 * resolves to the unknown author rather than to that word.
 */
export function resolveAuthor(name, key = "") {
  const display = text(name);
  const identity = text(key);
  if (identity) return { name: display || keyLabel(identity), key: identity };
  if (display && !ROLE_WORDS.has(display.toLowerCase())) return { name: display, key: "" };
  return { name: "", key: "" };
}

/**
 * The author an event carries itself, or null when it carries none. A
 * message event whose author is a role word (`system`, `assistant`, …) and
 * which has no identity is unattributed - older builds wrote `system`
 * there by fallback, and repeating it would name the unknown author.
 */
export function knownEventAuthor(event) {
  const display = text(event?.author);
  const identity = text(event?.author_key);
  if (identity) return { name: display || keyLabel(identity), key: identity };
  if (!display || ROLE_WORDS.has(display.toLowerCase()) || display.toLowerCase() === "system") return null;
  return { name: display, key: "" };
}

/** Pastel badge colours for an identity; null without one (neutral badge). */
export function authorColors(key) {
  const identity = text(key);
  if (!identity) return null;
  let hash = 2166136261;
  for (const char of identity) {
    hash ^= char.codePointAt(0);
    hash = Math.imul(hash, 16777619);
  }
  const mixed = Math.imul(hash >>> 0, 2654435761) >>> 0;
  const hue = Math.floor((mixed / 4294967296) * 360);
  return { background: "hsl(" + hue + " 65% 84%)", color: "hsl(" + hue + " 65% 24%)" };
}

/**
 * Paint a badge node for a name/identity pair and return the resolved pair.
 * A keyed badge carries its pastel colours inline; without a key the CSS
 * neutral chip shows, and without a name the badge says it is unknown.
 */
export function paintAuthorBadge(node, name, key = "") {
  const resolved = name && typeof name === "object" ? resolveAuthor(name.name, name.key) : resolveAuthor(name, key);
  node.textContent = resolved.name || UNKNOWN_AUTHOR;
  const colors = authorColors(resolved.key);
  node.style.backgroundColor = colors ? colors.background : "";
  node.style.color = colors ? colors.color : "";
  node.dataset.authorKey = resolved.key;
  node.dataset.authorState = resolved.name ? (resolved.key ? "known" : "unkeyed") : "unknown";
  node.classList?.toggle?.("is-colored", Boolean(resolved.key));
  node.classList?.toggle?.("is-unknown", !resolved.name);
  return resolved;
}