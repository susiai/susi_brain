import test from 'node:test';
import assert from 'node:assert/strict';
import {mountWhisper} from '../docs/ui/whisper.js';

class Element extends EventTarget {
  children = [];
  dataset = {};
  textContent = '';
  append(...children) { this.children.push(...children); }
  replaceChildren(...children) { this.children = children; }
  setAttribute(name, value) { this[name] = value; }
  querySelector(name) { return this[name]; }
}

test('model buttons act immediately and stay locked during restores, loads and unloads', async t => {
  t.mock.timers.enable({apis: ['setTimeout']});
  const ids = new Map(), element = id => {
    if (!ids.has(id)) ids.set(id, new Element());
    return ids.get(id);
  };
  t.mock.method(globalThis, 'fetch', fetchSnapshot);
  const oldDoc = globalThis.document, oldLocation = globalThis.location;
  globalThis.document = {getElementById: element, createElement: () => new Element(), createTextNode: text => text};
  globalThis.location = {href: 'http://brain.test/stt-configuration.html'};
  t.after(() => { globalThis.document = oldDoc; globalThis.location = oldLocation; });
  const form = element('whisper-selection'), options = element('stt-options');
  form.fieldset = new Element();
  element('whisper-install').fieldset = new Element();
  const base = {revision: 'r1', models: ['tiny'], presets: ['small', 'tiny', 'base'], checkpoints: ['meeting.pt'],
    vosk_models: ['vosk/de', 'vosk/vosk-model-small-en-us-0.15'], engine_models: {acme: ['acme/en']}, loaded: [], progress: {tiny: 'loading'}, errors: {}};
  let saved = base, live = base, writes = [], finish, stalePoll, delayNext = false;
  async function fetchSnapshot(url, init) {
    if (init.method === 'PATCH') {
      writes.push(JSON.parse(init.body));
      return new Promise(resolve => { finish = (code = 200) => resolve(Response.json(code === 200 ? saved : {detail: 'Load failed.'}, {status: code})); });
    }
    if (!url.endsWith('/monitoring/stt')) return Response.json(saved);
    if (delayNext) {
      delayNext = false;
      return new Promise(resolve => { stalePoll = () => resolve(Response.json(base)); });
    }
    return Response.json(live);
  }
  const page = mountWhisper({root: '/api/v1/compute'});
  t.after(() => page.pause());
  const row = id => options.children[0].children[2].children.find(row => row.children[0].textContent === 'Whisper · ' + id);
  const button = (id, label) => row(id).children[2].children.find(b => b.textContent === label);
  const state = id => row(id).children[1].textContent;
  const tick = async ms => { t.mock.timers.tick(ms); await new Promise(setImmediate); };
  function locked(expected) {
    for (const id of base.presets) {
      for (const b of row(id).children[2].children) assert.equal(b.disabled, expected);
    }
    assert.equal(form.fieldset.disabled, expected);
    assert.equal(element('whisper-install').fieldset.disabled, expected);
    assert.equal(element('refresh').disabled, expected);
  }
  await page.refresh();
  assert.deepEqual(options.children.map(table => table.children[2].children.map(row => row.children[0].textContent)),
    [['Whisper · tiny', 'Whisper · base', 'vosk/vosk-model-small-en-us-0.15', 'Whisper · small'],
      ['acme/en', 'Whisper · meeting.pt', 'vosk/de']]);
  assert.equal(state('tiny'), 'Loading');
  locked(true);
  button('base', 'Load').dispatchEvent(new Event('click'));
  assert.equal(writes.length, 0);
  saved = live = {...saved, progress: {}, loaded: ['tiny']};
  await tick(0);
  locked(false);
  assert.equal(button('tiny', 'Load').hidden, true);
  assert.equal(button('tiny', 'Unload').hidden, false);
  assert.equal(button('base', 'Load').hidden, false);
  assert.equal(button('base', 'Unload').hidden, true);
  button('base', 'Load').dispatchEvent(new Event('click'));
  button('small', 'Load').dispatchEvent(new Event('click'));
  button('base', 'Load').dispatchEvent(new Event('click'));
  assert.deepEqual(writes, [{revision: 'r1', model: 'base', action: 'load'}]);
  locked(true);
  assert.equal(state('base'), 'Loading');
  live = {...saved, progress: {base: 'staged'}};
  await tick(0);
  assert.equal(state('base'), 'Ready to publish');
  delayNext = true;
  await tick(500);
  saved = live = {...saved, revision: 'r2', models: ['tiny', 'base'], loaded: ['tiny', 'base']};
  finish();
  await new Promise(setImmediate);
  stalePoll();
  await new Promise(setImmediate);
  locked(false);
  assert.equal(state('base'), 'Loaded');
  assert.equal(button('base', 'Unload').hidden, false);

  button('tiny', 'Unload').dispatchEvent(new Event('click'));
  assert.deepEqual(writes[1], {revision: 'r2', model: 'tiny', action: 'unload'});
  assert.equal(state('tiny'), 'Unloading');
  locked(true);
  saved = live = {...saved, revision: 'r3', models: ['base'], loaded: ['base']};
  finish(); await new Promise(setImmediate);
  locked(false);
  assert.equal(state('tiny'), 'Not loaded');
  assert.equal(button('tiny', 'Load').hidden, false);

  button('small', 'Load').dispatchEvent(new Event('click'));
  saved = live = {...saved, errors: {small: 'Invalid weights'}};
  finish(503); await new Promise(setImmediate);
  locked(false);
  assert.equal(state('small'), 'Load failed');
  assert.equal(element('status').textContent, 'Load failed.');
  button('small', 'Load').dispatchEvent(new Event('click'));
  assert.deepEqual(writes[3], {revision: 'r3', model: 'small', action: 'load'});
  saved = live = {...saved, models: ['base', 'small'], loaded: ['base', 'small'], errors: {}, revision: 'r4'};
  finish(); await new Promise(setImmediate);
  assert.equal(state('small'), 'Loaded');
});
