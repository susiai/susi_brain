/* Run with node --test test/test_tts.mjs; no speech model or audio device is used. */
import test from 'node:test';
import assert from 'node:assert/strict';
import {readSpeech, waveHeader, mountTTS} from '../docs/tts.js';

function wav(unknown = false) {
  const bytes = new Uint8Array(96044), view = new DataView(bytes.buffer);
  for (const [offset, text] of [[0, 'RIFF'], [8, 'WAVE'], [12, 'fmt '], [36, 'data']]) {
    for (let index = 0; index < text.length; index++) bytes[offset + index] = text.charCodeAt(index);
  }
  for (const [offset, value] of [[4, unknown ? 0xffffffff : bytes.length - 8], [16, 16], [24, 24000], [28, 48000],
    [40, unknown ? 0xffffffff : 96000]]) view.setUint32(offset, value, true);
  for (const [offset, value] of [[20, 1], [22, 1], [32, 2], [34, 16]]) view.setUint16(offset, value, true);
  return bytes;
}

test('first PCM timing excludes headers and unknown WAV lengths are fixed for playback', async () => {
  const bytes = wav(true), parts = [bytes.subarray(0, 18), bytes.subarray(18, 44), bytes.subarray(44, 46), bytes.subarray(46)];
  let index = 0, time = 0, released = false;
  const response = {headers: new Headers({'Content-Type': 'audio/wav'}), body: {getReader: () => ({
    async read() { time = [100, 200, 400, 1000, 1000][index]; return index < parts.length ? {value: parts[index++]} : {done: true}; },
    releaseLock() { released = true; },
  })}};
  const result = await readSpeech(response, {started: 0, now: () => time});
  assert.deepEqual(result.metrics, {duration_seconds: 1, ttfa_seconds: .4, audio_duration_seconds: 2, real_time_factor: .5});
  const completed = new Uint8Array(await result.blob.arrayBuffer()), data = new DataView(completed.buffer);
  assert.equal(data.getUint32(4, true), completed.length - 8);
  assert.equal(data.getUint32(40, true), 96000);
  assert.deepEqual(completed.subarray(44), bytes.subarray(44));
  assert.ok(released);
});

test('truncated, empty and non-PCM WAV responses cannot become successful audio', async () => {
  for (const bytes of [wav().subarray(0, 50), new Uint8Array(), new TextEncoder().encode('not valid audio')]) {
    await assert.rejects(readSpeech(new Response(bytes, {headers: {'Content-Type': 'audio/wav'}}), {started: 0}));
  }
  const wrongRate = wav(); new DataView(wrongRate.buffer).setUint32(24, 16000, true);
  assert.throws(() => waveHeader(wrongRate), /24 kHz/);
});

test('a stream failure cancels and releases its reader', async () => {
  let cancelled = false, released = false;
  const response = {headers: new Headers({'Content-Type': 'audio/wav'}), body: {getReader: () => ({
    async read() { throw new TypeError('stream failed'); },
    async cancel() { cancelled = true; }, releaseLock() { released = true; },
  })}};
  await assert.rejects(readSpeech(response, {started: 0}), /stream failed/);
  assert.ok(cancelled && released);
});

const pocket = {id: 'pocket-tts', default_voice: 'juergen', voices: {juergen: 'juergen'},
  languages: {de: 'German'}, voice_languages: {juergen: 'de'}, language_mode: 'voice',
  max_input_characters: 4096, endpoints: {speech: '/proxy/api/v1/compute/tts/audio/speech'}};

async function fixture(t, fetch, models = [pocket]) {
  const nodes = [], revoked = [];
  class Element extends EventTarget {
    constructor(tag, text = '', attributes = {}) {
      super(); Object.assign(this, {tag, textContent: text, attributes, children: [], value: ''}); nodes.push(this);
    }
    append(...items) { this.children.push(...items); }
    replaceChildren(...items) { this.children = items; }
    removeAttribute(name) { delete this.attributes[name]; }
    setAttribute(name, value) { this.attributes[name] = value; }
    pause() { this.paused = true; }
    load() {}
  }
  t.mock.method(globalThis, 'fetch', fetch);
  t.mock.method(URL, 'createObjectURL', () => 'blob:test-audio');
  t.mock.method(URL, 'revokeObjectURL', value => revoked.push(value));
  const view = mountTTS({panel: new Element('panel'), root: '/proxy/api/v1/compute',
    api: async path => { assert.equal(path, '/tts/models'); return {data: models}; },
    node: (...args) => new Element(...args), table: () => new Element('table')});
  await view.refresh();
  t.after(() => view.dispose());
  const find = label => nodes.find(node => node.attributes['aria-label'] === label || node.attributes.id === label)
    || nodes.find(node => node.textContent === label);
  return {view, find, revoked, submit(text = 'Grüße.') {
    find('Text to speak').value = text;
    nodes.find(node => node.tag === 'form').dispatchEvent(new Event('submit', {cancelable: true}));
  }};
}

async function until(check) {
  for (let count = 0; count < 40 && !check(); count++) await new Promise(resolve => setImmediate(resolve));
  assert.ok(check(), 'Expected the synthesis state to settle.');
}

test('only explicit generation calls the prefixed API; playback URLs are released on navigation', async t => {
  let calls = 0;
  const f = await fixture(t, async (url, options) => {
    calls++;
    assert.equal(url, '/proxy/api/v1/compute/tts/audio/speech');
    assert.deepEqual(JSON.parse(options.body), {model: 'pocket-tts', input: 'Grüße.', response_format: 'wav'});
    return new Response(wav(true), {headers: {'Content-Type': 'audio/wav'}});
  });
  assert.equal(calls, 0);
  f.submit();
  await until(() => f.find('tts-status').textContent.startsWith('Speech complete'));
  assert.equal(f.find('Speech playback').src, 'blob:test-audio');
  assert.equal(calls, 1);
  f.view.dispose();
  assert.deepEqual(f.revoked, ['blob:test-audio']);
  assert.equal(f.find('Speech playback').paused, true);
});

test('the playground lists the discovered synthesizer and rejects oversized input locally', async t => {
  const f = await fixture(t, () => assert.fail('No generation expected.'));
  assert.deepEqual(f.find('Speech model').children.map(option => option.textContent), ['pocket-tts']);
  f.submit('😀'.repeat(4097));
  assert.match(f.find('tts-status').textContent, /1–4096/);
});

test('upstream errors and cancellation leave no downloadable audio', async t => {
  const f = await fixture(t, async () => new Response(JSON.stringify({error: {message: 'No model available.'}}), {status: 503}));
  f.submit();
  await until(() => f.find('tts-status').textContent.startsWith('Speech failed'));
  assert.match(f.find('tts-status').textContent, /No model available/);
  assert.equal(f.find('Generated speech').hidden, true);
});

test('cancelling a pending request aborts its fetch and restores the form', async t => {
  let aborted = false;
  const f = await fixture(t, (url, options) => new Promise((resolve, reject) => {
    options.signal.addEventListener('abort', () => { aborted = true; reject(new DOMException('Cancelled', 'AbortError')); });
  }));
  f.submit(); f.find('Cancel').dispatchEvent(new Event('click'));
  await until(() => f.find('tts-status').textContent === 'Speech generation cancelled.');
  assert.ok(aborted);
  assert.equal(f.find('Generate speech →').disabled, false);
  assert.equal(f.find('Generated speech').hidden, true);
});

test('the playground starts on the saved Piper model and switches its voice options with the model', async t => {
  const name = 'de_DE-test-medium', id = 'piper/' + name;
  const piper = {...pocket, id, is_default: true, default_voice: '1', voices: {'0': 'Erste', '1': 'Zweite'},
    language_mode: 'fixed', languages: {de_DE: 'de_DE'}, voice_languages: {}};
  const f = await fixture(t, async (url, options) => {
    assert.equal(url, '/proxy/api/v1/compute/tts/audio/speech');
    assert.deepEqual(JSON.parse(options.body), {model: id, voice: '0', input: 'Grüße.', response_format: 'wav'});
    return new Response(wav(true), {headers: {'Content-Type': 'audio/wav'}});
  }, [pocket, piper]);
  const model = f.find('Speech model'), voice = f.find('Voice');
  assert.equal(model.value, id);
  assert.deepEqual(voice.children.map(option => option.textContent), ['Configured default (Zweite)', 'Erste', 'Zweite']);
  voice.value = '0';
  f.submit();
  await until(() => f.find('tts-status').textContent.startsWith('Speech complete'));
  model.value = 'pocket-tts';
  model.dispatchEvent(new Event('change'));
  assert.equal(voice.value, '');
  assert.deepEqual(voice.children.map(option => option.textContent), ['Configured default (juergen · German)', 'juergen · German']);
});

test('Chatterbox offers languages separately from its reference voices', async t => {
  const name = 'chatterbox-multilingual', card = {...pocket, id: name, is_default: true, language_mode: 'request',
    languages: {de: 'German', en: 'English'}, default_language: 'de', voice_languages: {},
    default_voice: 'builtin', voices: {builtin: 'Built-in voice', reader: 'reader'}};
  const f = await fixture(t, async (_, options) => {
    assert.deepEqual(JSON.parse(options.body), {model: name, input: 'Hello.', voice: 'reader', language: 'en', response_format: 'wav'});
    return new Response(wav(), {headers: {'Content-Type': 'audio/wav'}});
  }, [pocket, card]);
  const lang = f.find('Output language');
  assert.deepEqual(lang.children.map(option => option.textContent), ['Configured default (German)', 'German', 'English']);
  lang.value = 'en';
  f.find('Voice').value = 'reader';
  f.submit('Hello.');
  await until(() => f.find('tts-status').textContent.startsWith('Speech complete'));
  const model = f.find('Speech model');
  model.value = 'pocket-tts'; model.dispatchEvent(new Event('change'));
  assert.equal(f.find('Language').hidden, true);
});

test('model options rank Piper first while honoring the saved default and current choice', async t => {
  const thorsten = 'piper/de_DE-thorsten-high', custom = 'piper/a-voice', chatterbox = 'chatterbox-multilingual';
  const f = await fixture(t, () => assert.fail('Unexpected synthesis'), [
    {...pocket, id: chatterbox}, {...pocket, id: custom}, {...pocket, is_default: true}, {...pocket, id: thorsten}]);
  const model = f.find('Speech model');
  assert.deepEqual(model.children.map(option => option.attributes.value), [thorsten, custom, 'pocket-tts', chatterbox]);
  assert.equal(model.value, 'pocket-tts');
  model.value = chatterbox;
  await f.view.refresh();
  assert.equal(model.value, chatterbox);
});

test('a saved Chatterbox with missing runtime is selectable and explains how to restore synthesis', async t => {
  const name = 'chatterbox-multilingual';
  const card = {...pocket, id: name, name: 'Chatterbox Multilingual', is_default: true,
    readiness: {status: 'unavailable', runtime: 'missing', detail: 'Install the Chatterbox runtime.'}};
  const f = await fixture(t, () => assert.fail('Unexpected inference'), [card, pocket]);
  const model = f.find('Speech model'), generate = f.find('Generate speech →'), notice = f.find('tts-runtime-notice');
  assert.equal(model.value, name);
  assert.match(model.children.at(-1).textContent, /runtime missing/);
  assert.equal(model.disabled, false);
  assert.equal(generate.disabled, true);
  assert.equal(notice.textContent, card.readiness.detail);
  f.submit();
  model.value = pocket.id;
  model.dispatchEvent(new Event('change'));
  assert.equal(generate.disabled, false);
  assert.equal(notice.hidden, true);
  model.value = name;
  card.readiness = {status: 'unverified', runtime: 'detected'};
  await f.view.refresh();
  assert.equal(model.value, name);
  assert.equal(generate.disabled, false);
  assert.equal(notice.hidden, true);
});

test('a missing default voice selects an advertised voice explicitly', async t => {
  const f = await fixture(t, async (_, options) => {
    assert.equal(JSON.parse(options.body).voice, 'juergen');
    return new Response(wav(), {headers: {'Content-Type': 'audio/wav'}});
  }, [{...pocket, default_voice: null}]);
  assert.equal(f.find('Voice').value, 'juergen');
  f.submit();
  await until(() => f.find('tts-status').textContent.startsWith('Speech complete'));
});

test('an empty synthesis catalogue disables generation', async t => {
  const f = await fixture(t, () => assert.fail('No generation expected.'), []);
  assert.equal(f.find('Generate speech →').disabled, true);
  assert.equal(f.find('tts-status').textContent, 'No synthesis models are available.');
});

test('configuration preview keeps the saved Chatterbox default when its runtime is missing', async t => {
  const {mountSynthesisConfiguration} = await import('../docs/ui/synthesis.js');
  const elements = new Map();
  class Element extends EventTarget {
    children = [];
    value = '';
    append(...items) { this.children.push(...items); }
    replaceChildren(...items) { this.children = items; }
    setAttribute(name, value) { this[name] = value; }
    get options() { return this.children; }
    pause() {}
  }
  function field(id) {
    if (!elements.has(id)) elements.set(id, new Element());
    return elements.get(id);
  }
  const doc = Object.getOwnPropertyDescriptor(globalThis, 'document');
  Object.defineProperty(globalThis, 'document', {configurable: true, value: {
    getElementById: field, createElement: () => new Element(), createTextNode: text => text,
  }});
  t.after(() => { if (doc) Object.defineProperty(globalThis, 'document', doc); else delete globalThis.document; });
  const id = 'chatterbox-multilingual', detail = 'Install the Chatterbox runtime.';
  const snapshot = {synthesis: {enabled: true, default_model: id, chatterbox_enabled: true, chatterbox_voice: 'builtin',
    chatterbox_language: 'de', voices: ['juergen'], default_voice: 'juergen', piper_models: {}, pocket_enabled: false},
    readiness: {default_model: id, selectors: {'tts-1': 'unavailable'}, models: [{id, status: 'unavailable', runtime: 'missing', detail}]},
    catalogue: {juergen: 'german'}, installed: {}, piper_catalogue: {}, chatterbox_installed: false,
    chatterbox_voices: ['builtin'], chatterbox_languages: {de: 'German'}};
  const page = mountSynthesisConfiguration({root: '/api/v1/compute', api: async () => snapshot});
  t.after(() => page.dispose());
  await page.refresh();
  assert.equal(field('synthesis-default').value, id);
  assert.equal(field('preview-model').value, id);
  assert.match(field('preview-model').options[0].textContent, /runtime missing/);
  assert.equal(field('preview-voice').value, 'builtin');
  assert.equal(field('preview-runtime').textContent, detail);
  assert.equal(field('preview-submit').disabled, true);
  snapshot.chatterbox_installed = true;
  snapshot.readiness.models[0] = {id, status: 'unverified', runtime: 'detected'};
  await page.refresh(true);
  assert.equal(field('preview-model').value, id);
  assert.equal(field('preview-runtime').hidden, true);
  assert.equal(field('preview-submit').disabled, false);
});
