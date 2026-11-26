/**
 * The Voice tab: recognition (STT) and synthesis (TTS), local or via a provider.
 *
 * The config schema can draw every one of the voice settings, but it draws them
 * all at once: the local faster-whisper knobs (device, compute type, beam size)
 * sit next to the remote provider knobs, folded into closed groups. Nobody can
 * tell from that page which fields the chosen engine actually reads.
 *
 * This pane is the same document with the noise taken out. The two sources of
 * each half - a local engine and a provider - are a two-way switch; only the
 * fields of the chosen source are on screen, and switching to it drops the keys
 * of the other one so the file never carries a stale `compute_type` next to a
 * remote provider. Everything writes straight into `config.voice`: the drawer's
 * Save button still PUTs the whole document.
 */

import { h } from "../lib/dom.js";
import { selectedModelKeys } from "./model-selection.js";

/** faster-whisper model sizes, fastest first, with what they cost. */
export const WHISPER_SIZES = [
  { value: "tiny", label: "tiny — fastest" },
  { value: "base", label: "base" },
  { value: "small", label: "small — balanced (default)" },
  { value: "medium", label: "medium" },
  { value: "large-v3", label: "large-v3" },
  { value: "large-v3-turbo", label: "large-v3-turbo — best quality" },
];

const STT_LANGUAGES = [
  { value: "ru", label: "ru — Russian" },
  { value: "en", label: "en — English" },
  { value: "auto", label: "auto — detect the language" },
];

const STT_DEVICES = [
  { value: "cuda", label: "cuda — GPU (falls back to CPU)" },
  { value: "cpu", label: "cpu — CPU only" },
];

const STT_COMPUTE_TYPES = [
  { value: "int8_float16", label: "int8_float16 — default" },
  { value: "int8", label: "int8 — smallest memory" },
  { value: "float16", label: "float16 — GPU" },
  { value: "float32", label: "float32 — most precise" },
];

/** Silero's Russian voices, the model's own ids with a human name. */
export const SILERO_VOICES = [
  { value: "xenia", label: "xenia — Xenia, female (default)" },
  { value: "aidar", label: "aidar — Aidar, male" },
  { value: "kseniya", label: "kseniya — Kseniya, female" },
  { value: "baya", label: "baya — Baya, female" },
  { value: "eugene", label: "eugene — Evgeny, male" },
];

const SAMPLE_RATES = [
  { value: "24000", label: "24000 Hz — default" },
  { value: "48000", label: "48000 Hz" },
  { value: "16000", label: "16000 Hz" },
  { value: "8000", label: "8000 Hz" },
];

const TTS_VOICES = ["eve", "alloy", "ash", "coral", "echo", "fable", "onyx", "nova", "sage", "shimmer"];

const OPENAI_LIKE = new Set(["openai", "chatgpt", "azure", "azure-openai"]);

/** Every provider the file can route voice through: the registry, then config. */
export function providerKeys(config, payload) {
  const catalog = payload?.provider_catalog ?? config?.providers ?? {};
  const keys = Object.keys(catalog ?? {});
  return keys.length ? keys : ["openrouter", "openai"];
}

/** A provider's base URL and key variable, for the "where does this go" hint. */
export function providerInfo(config, payload, key) {
  const catalog = payload?.provider_catalog ?? config?.providers ?? {};
  const entry = catalog?.[key];
  if (!entry || typeof entry !== "object") return { base_url: null, api_key_env: null };
  return { base_url: entry.base_url ?? entry.baseURL ?? null, api_key_env: entry.api_key_env ?? entry.apiKeyEnv ?? null };
}

const isOpenAiLike = (provider) => OPENAI_LIKE.has(String(provider ?? "").toLowerCase());

/** Models an OpenAI-compatible provider is known to transcribe with. */
export function sttModelPresets(provider) {
  return isOpenAiLike(provider)
    ? ["whisper-1", "gpt-4o-mini-transcribe", "gpt-4o-transcribe"]
    : ["openai/whisper-large-v3", "whisper-1", "gpt-4o-mini-transcribe"];
}

export function defaultSttModel(provider) {
  return isOpenAiLike(provider) ? "whisper-1" : "openai/whisper-large-v3";
}

/** Models an OpenAI-compatible provider is known to speak with. */
export function ttsModelPresets(provider) {
  if (String(provider ?? "").toLowerCase() === "openrouter") {
    return ["x-ai/grok-voice-tts-1.0", "openai/tts-1", "openai/tts-1-hd", "openai/gpt-4o-mini-tts"];
  }
  if (isOpenAiLike(provider)) return ["gpt-4o-mini-tts", "tts-1", "tts-1-hd"];
  return ["x-ai/grok-voice-tts-1.0", "gpt-4o-mini-tts", "tts-1", "tts-1-hd"];
}

export function defaultTtsModel(provider) {
  return String(provider ?? "").toLowerCase() === "openrouter" ? "x-ai/grok-voice-tts-1.0" : "gpt-4o-mini-tts";
}

export function defaultTtsVoice(provider) {
  return String(provider ?? "").toLowerCase() === "openrouter" ? "eve" : "alloy";
}

/** `Word=Pronunciation`, one pair per line: the one shape a person can type. */
export function parsePronunciations(text) {
  const dictionary = {};
  for (const line of String(text ?? "").split(/\r?\n/)) {
    const pair = line.trim();
    if (!pair || pair.startsWith("#")) continue;
    const at = pair.indexOf("=");
    if (at <= 0) continue;
    const word = pair.slice(0, at).trim();
    const spoken = pair.slice(at + 1).trim();
    if (word) dictionary[word] = spoken;
  }
  return dictionary;
}

export function formatPronunciations(dictionary) {
  return Object.entries(dictionary ?? {})
    .map(([word, spoken]) => `${word}=${spoken}`)
    .join("\n");
}

// -- small controls ---------------------------------------------------------

const card = (title, description, ...body) =>
  h("div.card.voiceCard", {}, h("h3", { text: title }), description ? h("p.card__hint", { text: description }) : null, ...body);

const field = (label, control, hint) =>
  h("label.field", {}, h("span.field__label", { text: label }), control, hint ? h("span.field__hint", { text: hint }) : null);

function textControl(target, key, { placeholder = "", type = "text" } = {}) {
  const input = h("input.control", { type, placeholder, value: target[key] ?? "" });
  input.addEventListener("input", () => {
    const raw = input.value;
    if (raw === "") {
      delete target[key];
      return;
    }
    if (type === "number") {
      // A half-typed "1e" must not put NaN into the file: an empty or
      // unparsable number simply drops the key, as an empty field does.
      const value = Number(raw);
      if (Number.isFinite(value)) target[key] = value;
      else delete target[key];
      return;
    }
    target[key] = raw;
  });
  return input;
}

function textRow(label, target, key, options = {}) {
  return field(label, textControl(target, key, options), options.hint);
}

function selectControl(target, key, options, { fallback = "", onChange, numeric = false } = {}) {
  const current = target[key] ?? fallback;
  const listed = options.some((option) => option.value === String(current));
  const all = listed
    ? options
    : [...options, { value: String(current), label: current === "" ? "— choose —" : `${current} (current)` }];
  const node = h(
    "select.control",
    {},
    all.map((option) => h("option", { value: option.value, selected: option.value === String(current) }, option.label)),
  );
  node.value = String(current);
  node.addEventListener("change", () => {
    const value = node.value;
    if (value === "") delete target[key];
    else target[key] = numeric ? Number(value) : value;
    onChange?.(value);
  });
  return node;
}

function selectRow(label, target, key, options, extra = {}) {
  return field(label, selectControl(target, key, options, extra), extra.hint);
}

function switchRow(target, key, label, hint) {
  const input = h("input", { type: "checkbox", checked: Boolean(target[key]) });
  input.addEventListener("change", () => {
    target[key] = input.checked;
  });
  const line = h("label.switch", {}, input, h("span.switch__track", {}, h("span.switch__thumb")), h("span", { text: label }));
  return field("", line, hint);
}

/** Local engine / provider, as one segmented control. */
function segmented(options, current, onPick) {
  return h(
    "div.segmented.voiceSegmented",
    {},
    options.map((option) =>
      h(
        "button.segment.voiceSegment",
        {
          type: "button",
          class: option.value === current ? "is-active" : "",
          "data-value": option.value,
          on: { click: () => onPick(option.value) },
        },
        h("span.segment__title", { text: option.label }),
        option.hint ? h("span.segment__hint", { text: option.hint }) : null,
      ),
    ),
  );
}

/** A clickable preset: model ids and voice names people copy from docs. */
function chips(options, current, onPick) {
  return h(
    "div.chipGrid.voiceChips",
    {},
    options.map((option) =>
      h(
        "button.chipToggle.voiceChip",
        {
          type: "button",
          class: String(option.value) === String(current) ? "is-active" : "",
          "data-value": option.value,
          on: { click: () => onPick(option.value) },
        },
        option.label ?? option.value,
      ),
    ),
  );
}

function advanced(...body) {
  return h(
    "details.group.voiceAdvanced",
    {},
    h("summary.group__head", {}, h("span.group__title", { text: "Override connection (optional)" })),
    h("div.group__body.formGrid", {}, ...body),
  );
}

function pronunciationRow(target) {
  const area = h("textarea.control.control--area", { rows: 3, placeholder: "OpenRouter=Open Router\nSTT=es tee tee" });
  area.value = formatPronunciations(target.pronunciations);
  area.addEventListener("input", () => {
    const dictionary = parsePronunciations(area.value);
    if (Object.keys(dictionary).length) target.pronunciations = dictionary;
    else delete target.pronunciations;
  });
  return field(
    "Pronunciation dictionary",
    area,
    "One Word=Pronunciation pair per line; terms here are spoken as written, not spelled out.",
  );
}

/** A section read through its live object: writing creates it, reading does not. */
function liveSection(read, ensure) {
  return new Proxy(
    {},
    {
      get: (_target, key) => (typeof key === "string" ? read()[key] : undefined),
      set: (_target, key, value) => {
        ensure()[key] = value;
        return true;
      },
      deleteProperty: (_target, key) => {
        delete ensure()[key];
        return true;
      },
    },
  );
}

function languageOptions(current) {
  const value = current ?? "ru";
  if (STT_LANGUAGES.some((option) => option.value === value)) return STT_LANGUAGES;
  return [...STT_LANGUAGES, { value: String(value), label: `${value} (current)` }];
}

// -- the pane --------------------------------------------------------------

/**
 * Draw the Voice pane for the settings drawer.
 *
 * @param {{config: object, payload?: object}} options - the drawer's clone of
 *   the config (edited in place) and the settings payload (provider catalog,
 *   model catalog).
 * @returns {HTMLElement} the pane: three cards, re-drawn on structural changes.
 */
export function renderVoiceSettings({ config, payload } = {}) {
  const document_ = config ?? {};
  const root = h("div.voicePane.voiceDeck");

  // The sections exist only once something is written: opening the tab must not
  // dirty a file that never had a voice section.
  const voice = () => (document_.voice ??= {});
  const stt = () => (voice().stt ??= {});
  const tts = () => (voice().tts ??= {});
  // Reading never creates a section: the pane is opened on files that have
  // never heard of voice, and opening it must not make the file dirty.
  const readStt = () => document_.voice?.stt ?? {};
  const readTts = () => document_.voice?.tts ?? {};
  // Controls edit through live sections: a write creates `voice.stt`/`voice.tts`
  // on first use, so merely drawing the pane never dirties the file.
  const voiceLive = liveSection(() => document_.voice ?? {}, voice);
  const sttLive = liveSection(readStt, stt);
  const ttsLive = liveSection(readTts, tts);

  const refresh = () => root.replaceChildren(generalCard(), sttCard(), ttsCard());

  function generalCard() {
    const current = voiceLive;
    const models = selectedModelKeys(document_, payload?.model_catalog).map((key) => ({ value: key, label: key }));
    return card(
      "Voice",
      "Spoken turns in this system: what listens, what answers out loud, and which model decides when you are done talking.",
      switchRow(current, "enabled", "Enable voice (STT and TTS)"),
      models.length
        ? selectRow("Decision model", current, "decision_model", models, {
            fallback: "",
            hint: "The model that spots the end of a spoken turn and recognises voice commands.",
          })
        : textRow("Decision model", current, "decision_model", {
            placeholder: "model key",
            hint: "The model that spots the end of a spoken turn and recognises voice commands.",
          }),
      switchRow(
        current,
        "auto_route",
        "Auto-route spoken turns",
        "Send what you said as a normal turn without pressing Send.",
      ),
    );
  }

  function sttCard() {
    const section = document_.voice?.stt ?? {};
    const mode = section.provider ? "provider" : "local";
    const body = mode === "provider" ? sttProviderFields() : sttLocalFields();
    return card(
      "Speech recognition — voice input (STT)",
      "Where your speech is transcribed: a local faster-whisper model, or an OpenAI-compatible provider.",
      segmented(
        [
          { value: "local", label: "Local model", hint: "faster-whisper, runs here" },
          { value: "provider", label: "Via provider", hint: "OpenAI-compatible API" },
        ],
        mode,
        (value) => (value === "provider" ? sttToProvider(providerKeys(document_, payload)[0]) : sttToLocal()),
      ),
      ...body,
    );
  }

  function sttLocalFields() {
    const section = sttLive;
    // Choosing a size is the local model id; "Custom model…" leaves the field
    // alone so the text input beside it takes any HuggingFace checkpoint.
    const model = selectControl(section, "model_size", [...WHISPER_SIZES, { value: "", label: "Custom model…" }], {
      fallback: "small",
      onChange: (value) => {
        if (value) delete section.model;
      },
    });
    return [
      h(
        "div.voiceGrid",
        {},
        field("Whisper model", model, "A local faster-whisper size; pick “Custom model…” to name any HuggingFace checkpoint."),
        textRow("Or a custom model", section, "model_size", { placeholder: "small", hint: "Any faster-whisper size or HuggingFace id." }),
        selectRow("Device", section, "device", STT_DEVICES, { fallback: "cuda", hint: "Compute type is ignored by CPU." }),
        selectRow("Compute type", section, "compute_type", STT_COMPUTE_TYPES, { fallback: "int8_float16" }),
        selectRow("Language", section, "language", languageOptions(section.language), { fallback: "ru", hint: "`auto` costs a little accuracy." }),
        textRow("Prompt hint", section, "initial_prompt", {
          placeholder: "Mercury, OpenRouter, Grid, pytest…",
          hint: "Names, products and terms recognition should expect.",
        }),
      ),
      h(
        "details.group.voiceAdvanced",
        {},
        h("summary.group__head", {}, h("span.group__title", { text: "Advanced (beam size, device index)" })),
        h(
          "div.group__body.formGrid",
          {},
          textRow("Beam size", section, "beam_size", { type: "number", placeholder: "1", hint: "Higher is slower and a bit more exact." }),
          textRow("Device index", section, "device_index", { type: "number", placeholder: "0", hint: "Which GPU to use, for a multi-GPU box." }),
        ),
      ),
    ];
  }

  function sttProviderFields() {
    const section = sttLive;
    const keys = providerKeys(document_, payload);
    const provider = keys.includes(section.provider) ? section.provider : keys[0];
    const info = providerInfo(document_, payload, provider);
    const hint = [
      info.base_url ? `Endpoint: ${info.base_url}` : null,
      info.api_key_env ? `Key variable: ${info.api_key_env}` : null,
      info.base_url || info.api_key_env ? null : "This provider is not in the catalog: fill in the endpoint below.",
    ]
      .filter(Boolean)
      .join(" · ");
    return [
      h(
        "div.voiceGrid",
        {},
        selectRow("Provider", section, "provider", keys.map((key) => ({ value: key, label: key })), {
          fallback: provider,
          hint,
          onChange: (key) => sttToProvider(key),
        }),
        textRow("Model", section, "model", {
          placeholder: defaultSttModel(provider),
          hint: "The provider's transcription model id.",
        }),
        selectRow("Language", section, "language", languageOptions(section.language), { fallback: "ru" }),
        textRow("Prompt hint", section, "initial_prompt", {
          placeholder: "Mercury, OpenRouter, Grid, pytest…",
          hint: "Names, products and terms recognition should expect.",
        }),
      ),
      h("div.voicePresets", {}, h("span.voicePresets__label", { text: "Quick models" }), chips(
        sttModelPresets(provider).map((value) => ({ value })),
        section.model,
        (value) => {
          section.model = value;
          refresh();
        },
      )),
      advanced(
        textRow("Base URL", section, "base_url", { placeholder: info.base_url ?? "https://…/v1" }),
        textRow("Key variable", section, "api_key_env", { placeholder: info.api_key_env ?? "PROVIDER_API_KEY" }),
        textRow("Timeout, s", section, "timeout", { type: "number", placeholder: "60" }),
      ),
    ];
  }

  function ttsCard() {
    const section = document_.voice?.tts ?? {};
    const mode = section.provider ? "provider" : "local";
    return card(
      "Speech synthesis — spoken answers (TTS)",
      "Where the answer is voiced: a local Silero or Windows voice, or an OpenAI-compatible provider.",
      segmented(
        [
          { value: "local", label: "Local model", hint: "Silero or Windows SAPI" },
          { value: "provider", label: "Via provider", hint: "OpenAI-compatible API" },
        ],
        mode,
        (value) => (value === "provider" ? ttsToProvider(providerKeys(document_, payload)[0]) : ttsToLocal()),
      ),
      ...(mode === "provider" ? ttsProviderFields() : ttsLocalFields()),
    );
  }

  function ttsLocalFields() {
    const section = ttsLive;
    const engine = ["silero", "windows", "auto"].includes(section.backend) ? section.backend : "silero";
    const fields = [
      selectRow(
        "Local engine",
        section,
        "backend",
        [
          { value: "silero", label: "silero — Silero, Russian voices, offline" },
          { value: "windows", label: "windows — the system voice (SAPI)" },
          { value: "auto", label: "auto — pick Silero or Windows" },
        ],
        { fallback: "silero", onChange: () => refresh() },
      ),
    ];
    if (engine !== "windows") {
      fields.push(
        selectRow("Voice", section, "speaker", SILERO_VOICES, { fallback: "xenia" }),
        selectRow("Device", section, "device", [{ value: "cpu", label: "cpu" }, { value: "cuda", label: "cuda — GPU" }], {
          fallback: "cpu",
        }),
        textRow("Model file", section, "model_path", { placeholder: "speech-text/model.pt" }),
      );
    }
    fields.push(selectRow("Sample rate", section, "sample_rate", SAMPLE_RATES, { fallback: "24000", numeric: true }));
    return [
      h("div.voiceGrid", {}, ...fields),
      h("div.voiceGrid", {}, pronunciationRow(section)),
    ];
  }

  function ttsProviderFields() {
    const section = ttsLive;
    const keys = providerKeys(document_, payload);
    const provider = keys.includes(section.provider) ? section.provider : keys[0];
    const info = providerInfo(document_, payload, provider);
    const hint = [
      info.base_url ? `Endpoint: ${info.base_url}` : null,
      info.api_key_env ? `Key variable: ${info.api_key_env}` : null,
      info.base_url || info.api_key_env ? null : "This provider is not in the catalog: fill in the endpoint below.",
    ]
      .filter(Boolean)
      .join(" · ");
    return [
      h(
        "div.voiceGrid",
        {},
        selectRow("Provider", section, "provider", keys.map((key) => ({ value: key, label: key })), {
          fallback: provider,
          hint,
          onChange: (key) => ttsToProvider(key),
        }),
        textRow("Model", section, "model", {
          placeholder: defaultTtsModel(provider),
          hint: "The provider's speech model id.",
        }),
        textRow("Voice", section, "voice", {
          placeholder: defaultTtsVoice(provider),
          hint: "The provider's voice name.",
        }),
      ),
      h("div.voicePresets", {}, h("span.voicePresets__label", { text: "Quick models" }), chips(
        ttsModelPresets(provider).map((value) => ({ value })),
        section.model,
        (value) => {
          section.model = value;
          refresh();
        },
      )),
      h("div.voicePresets", {}, h("span.voicePresets__label", { text: "Quick voices" }), chips(
        TTS_VOICES.map((value) => ({ value })),
        section.voice,
        (value) => {
          section.voice = value;
          refresh();
        },
      )),
      h("div.voiceGrid", {}, pronunciationRow(section)),
      advanced(
        textRow("Base URL", section, "base_url", { placeholder: info.base_url ?? "https://…/v1" }),
        textRow("Key variable", section, "api_key_env", { placeholder: info.api_key_env ?? "PROVIDER_API_KEY" }),
        textRow("Timeout, s", section, "timeout", { type: "number", placeholder: "60" }),
        selectRow("Sample rate", section, "sample_rate", SAMPLE_RATES, { fallback: "24000", numeric: true }),
      ),
    ];
  }

  function sttToLocal() {
    const section = stt();
    delete section.provider;
    section.backend = "faster-whisper";
    for (const key of ["base_url", "api_key_env", "api_key", "timeout"]) delete section[key];
    if (section.model && !WHISPER_SIZES.some((option) => option.value === section.model)) delete section.model;
    if (!section.model_size) section.model_size = "small";
    refresh();
  }

  function sttToProvider(key) {
    const section = stt();
    section.provider = key;
    section.backend = key;
    for (const name of ["model_size", "device", "device_index", "compute_type", "beam_size", "base_url", "api_key_env", "api_key", "timeout"]) {
      delete section[name];
    }
    // A local size or another provider's preset is not an id this provider
    // answers to: start from its own default. A hand-typed id is kept.
    const known = new Set([
      ...WHISPER_SIZES.map((option) => option.value),
      ...sttModelPresets("openai"),
      ...sttModelPresets("openrouter"),
    ]);
    if (!section.model || known.has(section.model)) section.model = defaultSttModel(key);
    refresh();
  }

  function ttsToLocal() {
    const section = tts();
    delete section.provider;
    for (const key of ["model", "voice", "base_url", "api_key_env", "api_key", "timeout"]) delete section[key];
    if (!["silero", "windows", "auto"].includes(section.backend)) section.backend = "silero";
    refresh();
  }

  function ttsToProvider(key) {
    const section = tts();
    section.provider = key;
    section.backend = key;
    for (const name of ["speaker", "model_path", "device", "base_url", "api_key_env", "api_key", "timeout"]) delete section[name];
    // Another provider's default (or a preset) is not an id this one speaks:
    // start from its own defaults. A hand-typed model or voice is kept.
    const knownModels = new Set([...ttsModelPresets("openrouter"), ...ttsModelPresets("openai")]);
    if (!section.model || knownModels.has(section.model)) section.model = defaultTtsModel(key);
    if (!section.voice || section.voice === "eve" || section.voice === "alloy") section.voice = defaultTtsVoice(key);
    refresh();
  }

  refresh();
  return root;
}
