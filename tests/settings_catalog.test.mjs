import test from 'node:test';
import assert from 'node:assert/strict';
import { readFile } from 'node:fs/promises';
import { installFakeDom } from './fake_dom.mjs';
import { invalidUse, modelOptionKeys, modelSources, selectedModelKeys, setModelSelected, wildcardKind } from '../apps/web_chat/js/settings/model-selection.js';
const drawer = await readFile(new URL('../apps/web_chat/js/settings/drawer.js', import.meta.url), 'utf8');
const schemaForm = await readFile(new URL('../apps/web_chat/js/settings/schema-form.js', import.meta.url), 'utf8');
const settingsCss = await readFile(new URL('../apps/web_chat/styles/settings.css', import.meta.url), 'utf8');
const modelPaneStart = drawer.indexOf('\n  _modelSelectionPane()');
const modelPane = drawer.slice(modelPaneStart, drawer.indexOf('\n  _sectionsPane(', modelPaneStart));

test('directives are not model records; selected and refined entries are offered', () => {
  assert.deepEqual(selectedModelKeys({models: {use: ['m'], refine: {r: {temperature: 0.2}}}}), ['m', 'r']);
});
test('wildcard selection can be narrowed', () => {
  const config = {models: {use: '*'}};
  setModelSelected(config, {a: {}, b: {}, c: {}}, 'b', false);
  assert.deepEqual(config.models.use, ['a', 'c']);
});
test('selection preserves legacy records and refinements', () => {
  const config = {models: {legacy: {name: 'old', provider: 'p'}, refine: {a: {temperature: 0.2}}}};
  const before = structuredClone(config);
  setModelSelected(config, {a: {}, b: {}}, 'b', true);
  assert.deepEqual(config.models.legacy, before.models.legacy);
  assert.deepEqual(config.models.refine, before.models.refine);
  assert.deepEqual(selectedModelKeys(config), ['legacy', 'b', 'a']);
});
test('sources name where each selected key comes from, unknown included', () => {
  const catalog = {a: {}, b: {}, c: {}};
  const config = {models: {use: ['a', 'ghost'], refine: {b: {temperature: 0.2}}, old: {name: 'x', provider: 'p'}}};
  assert.deepEqual(modelSources(config, catalog), {a: 'use', ghost: 'unknown', b: 'refine', old: 'inline'});
  assert.deepEqual(modelOptionKeys(config, catalog), ['a', 'b', 'c', 'old', 'ghost']);
});
test('an unknown selected key can be removed from the pane', () => {
  const config = {models: {use: ['ghost', 'a']}};
  setModelSelected(config, {a: {}}, 'ghost', false);
  assert.deepEqual(config.models.use, ['a']);
  assert.equal(modelSources(config, {a: {}}).ghost, undefined);
});
test('wildcard kinds and a malformed use are named, not silent', () => {
  assert.equal(wildcardKind({models: {use: '*'}}), '*');
  assert.equal(wildcardKind({models: {use: 'all'}}), 'all');
  assert.equal(wildcardKind({models_file: 'catalog/models.yaml', models: {}}), 'models_file');
  assert.equal(wildcardKind({models: {use: ['a']}}), null);
  assert.match(invalidUse({models: {use: 'glm-latest'}}), /models\.use/);
  assert.equal(invalidUse({models: {use: ['a']}}), null);
  assert.equal(invalidUse({models: {use: '*'}}), null);
});
test('a new agent starts from a real selected model, never a directive', () => {
  assert.match(drawer, /model: selectedModelKeys\(this\.config, this\.payload\?\.model_catalog\)\[0\]/);
  assert.doesNotMatch(drawer, /Object\.keys\(this\.config\.models/);
});
test('the models pane shows catalog plus selected, with badges, search and count', () => {
  const pane = modelPane;
  assert.match(pane, /modelOptionKeys\(this\.config, catalog\)/);
  assert.match(pane, /modelRow__badge/);
  assert.match(pane, /Search models/);
  assert.match(pane, /selected`/);
  assert.match(pane, /No models in the catalog yet\./);
  assert.match(pane, /models_file/);
  assert.match(pane, /invalidUse\(this\.config\)/);
  assert.doesNotMatch(pane, /label\.field/);
});
test('unticking a wildcard selection asks before freezing the list', () => {
  const pane = modelPane;
  assert.match(pane, /wildcardKind\(this\.config\)/);
  assert.match(pane, /window\.confirm/);
  assert.match(pane, /will not be included automatically/);
});
test('broken JSON is marked in its field and blocks the save', () => {
  assert.match(schemaForm, /Invalid JSON:/);
  assert.match(schemaForm, /field__error/);
  assert.match(drawer, /_invalidJsonControl\(\)/);
  assert.match(drawer, /Cannot save: a field contains invalid JSON/);
});
test('empty pickers say so instead of claiming everything was added', () => {
  assert.match(schemaForm, /options\.length \? "All added" : "Nothing to choose from yet\."/);
  assert.match(schemaForm, /\$\{item\} \(not defined\)/);
  assert.match(settingsCss, /\.ordered__name \{[^}]*white-space: nowrap;/s);
});
test('only global targets expose definition editors', () => {
  assert.match(drawer, /\["models", "providers"\]\.includes\(this\.payload\.kind\)/);
  const systemTabs = drawer.slice(drawer.indexOf('const tabs = [\n      ["general"'), drawer.indexOf('\n  _renderTabs()'));
  assert.doesNotMatch(systemTabs, /_collectionPane\("models"|_collectionPane\("providers"/);
  assert.match(systemTabs, /_modelSelectionPane/);
});
test('both saves propagate revision', () => {
  assert.match(drawer, /api\.saveYaml\(this\.yamlArea\.value, this\.target, this\.payload\.revision\)/);
  assert.match(drawer, /api\.saveSettings\(this\.config, this\.target, this\.payload\.revision\)/);
});

test('voice STT and TTS providers are chosen from the provider catalog', () => {
  assert.match(drawer, /"voice\.stt\.provider":\s*\{\s*kind:\s*"select",\s*options:\s*providers\s*\}/);
  assert.match(drawer, /"voice\.tts\.provider":\s*\{\s*kind:\s*"select",\s*options:\s*providers\s*\}/);
  assert.match(drawer, /provider_catalog\s*\?\?\s*this\.config\?\.providers/);
});

// -- the Voice pane ---------------------------------------------------------
// The drawer used to draw 26 raw voice fields, local and remote together, in
// closed groups. The pane below is judged here the only way an agent without
// ears can judge a voice UI: by the document it builds and the fields it shows.

installFakeDom();
const {
  renderVoiceSettings,
  providerKeys,
  providerInfo,
  sttModelPresets,
  defaultSttModel,
  ttsModelPresets,
  defaultTtsModel,
  defaultTtsVoice,
  parsePronunciations,
  formatPronunciations,
} = await import('../apps/web_chat/js/settings/voice.js');

const PAYLOAD = {
  provider_catalog: {
    openrouter: { base_url: 'https://openrouter.ai/api/v1', api_key_env: 'OPENROUTER_API_KEY' },
    openai: { base_url: 'https://api.openai.com/v1', api_key_env: 'OPENAI_API_KEY' },
  },
  model_catalog: { 'gpt-4o': {}, claude: {} },
};

const labels = (node) => node.findAll('field').map((f) => f.querySelector('.field__label')?.textContent);
const fieldByLabel = (node, label) => node.findAll('field').find((f) => f.querySelector('.field__label')?.textContent === label);
const controlIn = (node, label, tag) => fieldByLabel(node, label)?.querySelector(tag);
const segment = (node, value) => node.findAll('voiceSegment').find((b) => b.getAttribute('data-value') === value);
const chip = (node, value) => node.findAll('voiceChip').find((b) => b.getAttribute('data-value') === value);
// The STT and TTS cards both offer a "Provider" segment, so every query below
// names the card it means: the pane is judged per half, as a person reads it.
const cardBy = (pane, prefix) => pane.findAll('voiceCard').find((c) => c.querySelector('h3').textContent.startsWith(prefix));
const STT = (pane) => cardBy(pane, 'Speech recognition');
const TTS = (pane) => cardBy(pane, 'Speech synthesis');
const fireChange = (el) => { for (const fn of el.listeners.change ?? []) fn({ target: el }); };
const fireInput = (el) => { for (const fn of el.listeners.input ?? []) fn({ target: el }); };

test('the voice pane is three cards and does not dirty an untouched config', () => {
  const config = { voice: {} };
  const pane = renderVoiceSettings({ config, payload: PAYLOAD });
  assert.equal(pane.findAll('voiceCard').length, 3);
  assert.deepEqual(config.voice, {}, 'opening the tab must not add stt/tts sections');
});

test('local STT shows the whisper knobs and writes them into the file', () => {
  const config = { voice: {} };
  const pane = renderVoiceSettings({ config, payload: PAYLOAD });
  for (const label of ['Whisper model', 'Device', 'Compute type', 'Language', 'Prompt hint']) {
    assert.ok(labels(STT(pane)).includes(label), `local STT is missing ${label}`);
  }
  assert.ok(!labels(STT(pane)).includes('Provider'), 'local STT must not show provider fields');

  const device = controlIn(STT(pane), 'Device', 'select');
  device.value = 'cpu';
  fireChange(device);
  assert.equal(config.voice.stt.device, 'cpu');

  const language = controlIn(STT(pane), 'Language', 'select');
  language.value = 'en';
  fireChange(language);
  assert.equal(config.voice.stt.language, 'en');
});

test('switching STT to a provider drops every local key and defaults the model', () => {
  const config = { voice: { stt: { model_size: 'small', compute_type: 'int8', device: 'cuda', beam_size: 4 } } };
  const pane = renderVoiceSettings({ config, payload: PAYLOAD });
  segment(STT(pane), 'provider').click();

  const stt = config.voice.stt;
  assert.equal(stt.provider, 'openrouter');
  assert.equal(stt.backend, 'openrouter');
  assert.equal(stt.model, 'openai/whisper-large-v3');
  for (const key of ['model_size', 'compute_type', 'device', 'beam_size']) {
    assert.ok(!(key in stt), `${key} is a local knob and must not survive the switch`);
  }
  assert.ok(labels(STT(pane)).includes('Provider'));
  assert.ok(labels(STT(pane)).includes('Model'));
  assert.ok(!labels(STT(pane)).includes('Compute type'), 'provider mode still shows local fields');
  assert.ok(!labels(STT(pane)).includes('Whisper model'));

  const hint = fieldByLabel(STT(pane), 'Provider').querySelector('.field__hint').textContent;
  assert.match(hint, /openrouter\.ai/);
  assert.match(hint, /OPENROUTER_API_KEY/);
});

test('a provider STT preset fills the model field', () => {
  const config = { voice: {} };
  const pane = renderVoiceSettings({ config, payload: PAYLOAD });
  segment(STT(pane), 'provider').click();
  chip(STT(pane), 'gpt-4o-mini-transcribe').click();
  assert.equal(config.voice.stt.model, 'gpt-4o-mini-transcribe');
  assert.ok(chip(STT(pane), 'gpt-4o-mini-transcribe').classList.contains('is-active'));
});

test('choosing another STT provider re-defaults its model', () => {
  const config = { voice: {} };
  const pane = renderVoiceSettings({ config, payload: PAYLOAD });
  segment(STT(pane), 'provider').click();
  const provider = controlIn(STT(pane), 'Provider', 'select');
  provider.value = 'openai';
  fireChange(provider);
  assert.equal(config.voice.stt.provider, 'openai');
  assert.equal(config.voice.stt.model, 'whisper-1');
  assert.match(fieldByLabel(STT(pane), 'Provider').querySelector('.field__hint').textContent, /OPENAI_API_KEY/);
});

test('switching STT back to local removes the provider and its overrides', () => {
  const config = {
    voice: { stt: { provider: 'openrouter', backend: 'openrouter', model: 'openai/whisper-large-v3', base_url: 'https://x/v1', api_key_env: 'X_KEY' } },
  };
  const pane = renderVoiceSettings({ config, payload: PAYLOAD });
  segment(STT(pane), 'local').click();
  const stt = config.voice.stt;
  assert.ok(!('provider' in stt));
  assert.ok(!('model' in stt));
  assert.ok(!('base_url' in stt));
  assert.ok(!('api_key_env' in stt));
  assert.equal(stt.backend, 'faster-whisper');
  assert.equal(stt.model_size, 'small');
});

test('local Silero TTS shows Russian voices and nothing remote', () => {
  const config = { voice: {} };
  const pane = renderVoiceSettings({ config, payload: PAYLOAD });
  for (const label of ['Local engine', 'Voice', 'Device', 'Model file', 'Sample rate', 'Pronunciation dictionary']) {
    assert.ok(labels(TTS(pane)).includes(label), `local TTS is missing ${label}`);
  }
  assert.ok(!labels(TTS(pane)).includes('Quick voices'), 'a local voice has no provider voice presets');
  assert.equal(controlIn(TTS(pane), 'Voice', 'select').value, 'xenia');
});

test('Windows SAPI keeps only the settings it reads', () => {
  const config = { voice: { tts: { backend: 'windows' } } };
  const pane = renderVoiceSettings({ config, payload: PAYLOAD });
  assert.ok(labels(TTS(pane)).includes('Local engine'));
  assert.ok(labels(TTS(pane)).includes('Sample rate'));
  assert.ok(labels(TTS(pane)).includes('Pronunciation dictionary'));
  for (const label of ['Voice', 'Model file', 'Device']) {
    assert.ok(!labels(TTS(pane)).includes(label), `Windows TTS should not show ${label}`);
  }
});

test('TTS via a provider shows model and voice presets, not local hardware', () => {
  const config = { voice: { tts: { speaker: 'xenia', model_path: 'speech-text/model.pt', device: 'cpu' } } };
  const pane = renderVoiceSettings({ config, payload: PAYLOAD });
  segment(TTS(pane), 'provider').click();

  const tts = config.voice.tts;
  assert.equal(tts.provider, 'openrouter');
  assert.equal(tts.backend, 'openrouter');
  assert.equal(tts.model, 'x-ai/grok-voice-tts-1.0');
  assert.equal(tts.voice, 'eve');
  for (const key of ['speaker', 'model_path', 'device']) {
    assert.ok(!(key in tts), `${key} is a Silero setting and must not survive the switch`);
  }
  assert.ok(!labels(TTS(pane)).includes('Model file'));
  assert.ok(!labels(TTS(pane)).includes('Speaker'));

  const models = TTS(pane).findAll('voiceChip').map((b) => b.getAttribute('data-value'));
  assert.ok(models.includes('x-ai/grok-voice-tts-1.0'));
  assert.ok(models.includes('openai/tts-1'));
  const voices = TTS(pane).findAll('voiceChip').map((b) => b.getAttribute('data-value'));
  for (const voice of ['eve', 'alloy', 'nova', 'ash', 'coral', 'echo', 'fable', 'onyx', 'sage', 'shimmer']) {
    assert.ok(voices.includes(voice), `voice preset ${voice} is missing`);
  }
  assert.match(fieldByLabel(TTS(pane), 'Provider').querySelector('.field__hint').textContent, /openrouter\.ai/);
});

test('a voice chip and a model chip both land in the config', () => {
  const config = { voice: {} };
  const pane = renderVoiceSettings({ config, payload: PAYLOAD });
  segment(TTS(pane), 'provider').click();
  chip(TTS(pane), 'nova').click();
  chip(TTS(pane), 'openai/tts-1').click();
  assert.equal(config.voice.tts.voice, 'nova');
  assert.equal(config.voice.tts.model, 'openai/tts-1');
  assert.ok(chip(TTS(pane), 'nova').classList.contains('is-active'));
});

test('a TTS provider switch re-defaults the model and the voice', () => {
  const config = { voice: {} };
  const pane = renderVoiceSettings({ config, payload: PAYLOAD });
  segment(TTS(pane), 'provider').click();
  const provider = controlIn(TTS(pane), 'Provider', 'select');
  provider.value = 'openai';
  fireChange(provider);
  assert.equal(config.voice.tts.provider, 'openai');
  assert.equal(config.voice.tts.model, 'gpt-4o-mini-tts');
  assert.equal(config.voice.tts.voice, 'alloy');
});

test('the pronunciation dictionary round-trips through one pair per line', () => {
  const config = { voice: {} };
  const pane = renderVoiceSettings({ config, payload: PAYLOAD });
  const area = fieldByLabel(TTS(pane), 'Pronunciation dictionary').querySelector('textarea');
  area.value = 'OpenRouter=Open Router\nSTT=es tee tee\nbad line';
  fireInput(area);
  assert.deepEqual(config.voice.tts.pronunciations, { OpenRouter: 'Open Router', STT: 'es tee tee' });
  assert.equal(formatPronunciations(config.voice.tts.pronunciations), 'OpenRouter=Open Router\nSTT=es tee tee');

  area.value = '';
  fireInput(area);
  assert.ok(!('pronunciations' in config.voice.tts), 'clearing the box must remove an empty dictionary');
  assert.deepEqual(parsePronunciations('# comment\nA=B=C'), { A: 'B=C' });
});

test('local and remote defaults differ per provider', () => {
  assert.deepEqual(providerKeys({}, {}), ['openrouter', 'openai']);
  assert.deepEqual(providerKeys({ providers: { localish: {} } }, {}), ['localish']);
  assert.deepEqual(providerInfo({ providers: { p: { base_url: 'u', api_key_env: 'K' } } }, {}, 'p'), { base_url: 'u', api_key_env: 'K' });
  assert.deepEqual(providerInfo({}, {}, 'missing'), { base_url: null, api_key_env: null });
  assert.equal(defaultSttModel('openai'), 'whisper-1');
  assert.equal(defaultSttModel('openrouter'), 'openai/whisper-large-v3');
  assert.ok(sttModelPresets('openai').includes('gpt-4o-transcribe'));
  assert.equal(defaultTtsModel('openrouter'), 'x-ai/grok-voice-tts-1.0');
  assert.equal(defaultTtsModel('openai'), 'gpt-4o-mini-tts');
  assert.equal(defaultTtsVoice('openrouter'), 'eve');
  assert.equal(defaultTtsVoice('openai'), 'alloy');
  assert.ok(ttsModelPresets('openrouter').includes('openai/gpt-4o-mini-tts'));
});

test('the drawer draws the voice pane on both the catalog and the system tab', () => {
  const source = drawer;
  assert.match(source, /import \{ renderVoiceSettings \} from "\.\/voice\.js"/);
  assert.match(source, /_voicePane\(\) \{\s*return renderVoiceSettings\(\{ config: this\.config, payload: this\.payload \}\)/);
  assert.match(source, /\["voice", "Voice", \(\) => this\._voicePane\(\)\]/);
  assert.match(source, /\["voice", "Voice", \(\) => this\._voicePane\(\)\],/);
  assert.doesNotMatch(source, /\[\["voice", "Voice"\]\]/);
  assert.match(source, /if \(typeof options === "function"\) return options\(\)/);

test('a half-typed number never writes NaN into the file', () => {
  // The timeout is a number field and the browser happily reports "1e" while a
  // person is still typing: the key must then be absent, not NaN, or the saved
  // document no longer validates.
  const config = { voice: {} };
  const pane = renderVoiceSettings({ config, payload: PAYLOAD });
  segment(TTS(pane), 'provider').click();
  const timeout = fieldByLabel(TTS(pane), 'Timeout, s').querySelector('input');
  timeout.value = '1e';
  fireInput(timeout);
  assert.ok(!('timeout' in config.voice.tts), `unparsable number leaked: ${config.voice.tts.timeout}`);
  timeout.value = '30';
  fireInput(timeout);
  assert.equal(config.voice.tts.timeout, 30);
  timeout.value = '';
  fireInput(timeout);
  assert.ok(!('timeout' in config.voice.tts));
});
});
