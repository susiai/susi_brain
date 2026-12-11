import test from 'node:test';
import assert from 'node:assert/strict';
import {realtimeAudio} from '../docs/ui/access-log.js';
import {waveHeader} from '../docs/tts.js';

test('archived Realtime frames split across reads reproduce the original 24 kHz audio', async () => {
  const audio = [0, 7, 0, 10, 0, 13];
  const events = [{type: 'websocket.accept'}, ...[audio.slice(0, 4), audio.slice(4)].map(chunk => ({
    type: 'websocket.send', text: JSON.stringify({type: 'response.output_audio.delta',
      delta: btoa(String.fromCharCode(...chunk))}),
  })), {type: 'websocket.close', code: 1000}];
  const data = new TextEncoder().encode(events.map(event => JSON.stringify(event)).join('\n') + '\n');
  const response = new Response(new ReadableStream({start(controller) {
    for (let i = 0; i < data.length; i += 13) controller.enqueue(data.subarray(i, i + 13));
    controller.close();
  }}));
  const wav = new Uint8Array(await (await realtimeAudio(response)).arrayBuffer());
  assert.ok(waveHeader(wav));
  assert.deepEqual([...wav.slice(44)], audio);
  await assert.rejects(realtimeAudio(new Response('{"type":"websocket.close"}\n')), /No audio frames/);
});

test('dashboard navigates by IP, date and cursor and loads bodies only on inspection', async t => {
  const {mountAccessLog} = await import('../docs/ui/access-log.js');
  const elements = new Map(), calls = [], day = '2026-01-02';
  class Element extends EventTarget {
    constructor() { super(); this.children = []; this.textContent = ''; this.value = ''; }
    append(...items) { this.children.push(...items); }
    replaceChildren(...items) { this.children = items; }
    setAttribute(name, value) { this[name] = value; }
    scrollIntoView() {}
    click() { this.dispatchEvent(new Event('click')); }
  }
  const element = id => {
    if (!elements.has(id)) elements.set(id, new Element());
    return elements.get(id);
  };
  const doc = {getElementById: element, createElement: () => new Element()};
  const location = new URL('http://localhost/access-log.html?service=stt');
  for (const [name, value] of Object.entries({document: doc, location})) {
    const saved = Object.getOwnPropertyDescriptor(globalThis, name);
    Object.defineProperty(globalThis, name, {value, configurable: true});
    t.after(() => { if (saved) Object.defineProperty(globalThis, name, saved); else delete globalThis[name]; });
  }
  const recorded = {id: 'abc', started_at: day + 'T09:10:11Z', ip: '192.0.2.1', method: 'POST',
    path: '/v1/audio/transcriptions', status: 400, outcome: 'failed', duration_seconds: .231,
    request: {stored_bytes: 0, bytes: 0, complete: false, content_type: ''},
    response: {stored_bytes: 13, bytes: 13, complete: true, content_type: 'application/json'}};
  t.mock.method(globalThis, 'fetch', async (url, options) => {
    calls.push(url);
    assert.deepEqual(options.headers, {Authorization: 'Bearer test-operator'});
    if (url.includes('/abc/response')) return new Response('{"reason":"<script>"}');
    return Response.json({operations: [recorded], storage: {}, next_before: 7, day, days: [day], service: 'stt'});
  });
  element('archive-key').value = 'test-operator';
  const page = mountAccessLog({root: '/proxy/api/v1/compute'});
  t.after(() => page.dispose());
  await page.refresh();
  assert.equal(calls.length, 1);
  assert.match(calls[0], /access\/stt\?/);
  element('archive-rows').children[0].children[1].children[0].click();
  await new Promise(resolve => setImmediate(resolve));
  assert.equal(element('archive-ip').value, '192.0.2.1');
  element('archive-day').value = day;
  element('archive-day').dispatchEvent(new Event('change'));
  await new Promise(resolve => setImmediate(resolve));
  element('archive-older').click();
  await new Promise(resolve => setImmediate(resolve));
  const query = new URL(calls.at(-1), location).searchParams;
  assert.equal(query.get('ip'), '192.0.2.1');
  assert.equal(query.get('day'), day);
  assert.equal(query.get('before'), '7');
  element('archive-rows').children[0].children.at(-1).children[0].click();
  await new Promise(resolve => setImmediate(resolve));
  assert.match(calls.at(-1), /stt\/2026-01-02\/abc\/response\?limit_bytes=65536$/);
  const preview = element('archive-detail').children.at(-1).children.at(-2);
  assert.match(preview.children.join(''), /<script>/);
});
