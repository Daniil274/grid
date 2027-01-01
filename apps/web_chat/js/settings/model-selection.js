// Pure selection logic: YAML directives are never model records.

/** How the whole catalog is inherited at once, or null for an explicit list. */
export function wildcardKind(config) {
  const section = config.models ?? {};
  const use = section.use;
  if (use === "*" || use === "all") return use;
  if (use == null && config.models_file && !Object.keys(section).length) return "models_file";
  return null;
}

/** Why `models.use` would be refused by the server, or null when it is sound. */
export function invalidUse(config) {
  const use = config.models?.use;
  if (use == null || use === "*" || use === "all") return null;
  if (!Array.isArray(use) || !use.every((item) => typeof item === "string" && item.trim())) {
    return `'models.use' must be a list of model keys or '*', got ${JSON.stringify(use)}. Fix it here or in the YAML tab.`;
  }
  return null;
}

export function selectedModelKeys(config, catalog = {}) {
  const section = config.models ?? {};
  const inline = Object.keys(section).filter(key => !["use", "refine"].includes(key));
  const use = section.use;
  const inherited = wildcardKind(config) !== null;
  return [...new Set([
    ...inline,
    ...(inherited ? Object.keys(catalog) : Array.isArray(use) ? use : []),
    ...Object.keys(section.refine ?? {}),
  ])];
}

/** Every key the pane can show: the catalog first, then selected extras. */
export function modelOptionKeys(config, catalog = {}) {
  return [...new Set([...Object.keys(catalog), ...selectedModelKeys(config, catalog)])];
}

/**
 * Where each selected key comes from: defined inline in this file, refined
 * here, pulled in by a wildcard, listed under `use`, or not in the catalog
 * at all (the server will refuse it until the entry is removed).
 */
export function modelSources(config, catalog = {}) {
  const section = config.models ?? {};
  const refine = section.refine ?? {};
  const inline = new Set(Object.keys(section).filter(key => !["use", "refine"].includes(key)));
  const inherited = wildcardKind(config) !== null;
  const sources = {};
  for (const key of selectedModelKeys(config, catalog)) {
    if (inline.has(key)) sources[key] = "inline";
    else if (key in refine) sources[key] = "refine";
    else if (inherited) sources[key] = "wildcard";
    else if (key in catalog) sources[key] = "use";
    else sources[key] = "unknown";
  }
  return sources;
}

export function setModelSelected(config, catalog, key, selected) {
  const section = config.models ??= {};
  const use = new Set(selectedModelKeys(config, catalog).filter(name => !(name in section) && !(name in (section.refine ?? {}))));
  selected ? use.add(key) : use.delete(key);
  section.use = [...use];
}
