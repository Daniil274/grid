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
 * No identity at all hides the badge, never as "Grid" and never as an
 * "unknown author" label: "Grid" was the fallback label for a replica
 * nobody had named, which credited the platform with words an executor
 * (or nobody recorded) actually wrote. A genuine system bubble still
 * says "System" - that is a role, set by the caller, not a guess at an
 * author. A real name without a key still paints, unkeyed and neutral:
 * hiding is only for the truly unattributed case.
 */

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
 * neutral chip shows. Without a name (and therefore without a key) there
 * is no identity behind the badge, so it hides instead of labelling the
 * replica with a guessed or placeholder author.
 *
 * The message badges (`.msg__author`: the header plate and the final
 * signature) carry the turn's own - main - agent. A keyed one is marked
 * `data-main-agent="true"` so CSS can pin it to the project blue
 * (`--author-main-*` tokens) in both themes, whatever the agent is named;
 * unkeyed role plates ("You"/"System") and absent ones stay unmarked.
 * Activity badges (`.msg__activityAuthor`) are not managed here: the
 * activity view marks only its top-level ones, and their inline identity
 * colours are left untouched by this function.
 */
export function paintAuthorBadge(node, name, key = "") {
  const resolved = name && typeof name === "object" ? resolveAuthor(name.name, name.key) : resolveAuthor(name, key);
  const isMessageBadge = node.classList?.contains?.("msg__author");
  if (!resolved.name) {
    node.textContent = "";
    node.hidden = true;
    node.style.backgroundColor = "";
    node.style.color = "";
    delete node.dataset.authorKey;
    if (isMessageBadge) delete node.dataset.mainAgent;
    node.dataset.authorState = "absent";
    node.classList?.remove?.("is-colored", "is-unknown");
    return resolved;
  }
  node.hidden = false;
  node.textContent = resolved.name;
  const colors = authorColors(resolved.key);
  node.style.backgroundColor = colors ? colors.background : "";
  node.style.color = colors ? colors.color : "";
  node.dataset.authorKey = resolved.key;
  if (isMessageBadge && resolved.key) node.dataset.mainAgent = "true";
  else if (isMessageBadge) delete node.dataset.mainAgent;
  node.dataset.authorState = resolved.key ? "known" : "unkeyed";
  node.classList?.toggle?.("is-colored", Boolean(resolved.key));
  node.classList?.remove?.("is-unknown");
  return resolved;
}