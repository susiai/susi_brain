import test from 'node:test';
import assert from 'node:assert/strict';
import {createDashboard} from '../docs/ui/dashboard.js';

function setup(t, respond) {
  const elements = {refresh: {}, status: {setAttribute(name, value) { this[name] = value; }}};
  const previous = globalThis.document;
  globalThis.document = {body: {dataset: {prefix: '/proxy/api/v1/compute'}}, getElementById: id => elements[id]};
  t.after(() => {
    if (previous === undefined) delete globalThis.document;
    else globalThis.document = previous;
  });
  const fetch = t.mock.method(globalThis, 'fetch', respond);
  return {elements, fetch};
}

test('overlapping dashboard reads share a request and filter changes discard the older result', async t => {
  let complete;
  const {fetch, elements} = setup(t, async () => new Promise(resolve => { complete = resolve; }));
  const state = {};
  let filter = 'first';
  const drawn = [];
  const page = createDashboard(state, () => [['entries', '/requests?q=' + filter]], () => drawn.push(state.entries));
  t.after(() => page.pause());

  const initial = page.refresh();
  assert.equal(page.refresh(), initial);
  filter = 'second';
  page.invalidate();
  assert.equal(page.read(), initial);
  complete(Response.json(['obsolete']));
  await initial;
  assert.deepEqual(drawn, []);

  await new Promise(resolve => setTimeout(resolve, 0));
  assert.deepEqual(fetch.mock.calls.map(call => call.arguments[0]), [
    '/proxy/api/v1/compute/requests?q=first', '/proxy/api/v1/compute/requests?q=second',
  ]);
  assert.equal(elements.refresh.disabled, true);
  complete(Response.json(['current']));
  await page.pending;
  assert.deepEqual(drawn, [['current']]);
  assert.equal(elements.refresh.disabled, false);
});

test('pausing during a failed read clears unavailable inventory and suspends the queued refresh', async t => {
  let complete;
  const {fetch, elements} = setup(t, () => new Promise(resolve => { complete = resolve; }));
  const state = {fleet: {endpoints: ['stale']}};
  const page = createDashboard(state, () => [['fleet', '/monitoring/endpoints']], () => {}, {clearOnError: ['fleet']});
  t.after(() => page.pause());

  let read = page.refresh();
  page.pause();
  complete(Response.json({code: 'provider_offline'}, {status: 503}));
  await read;
  assert.equal(state.fleet, null);
  assert.match(elements.status.textContent, /provider_offline/);
  assert.equal(elements.status['data-state'], 'error');
  page.invalidate();
  assert.equal(page.read(), null);
  assert.equal(fetch.mock.callCount(), 1);

  read = page.refresh();
  complete(Response.json({endpoints: []}));
  await read;
  assert.deepEqual(state.fleet, {endpoints: []});
  assert.equal(elements.status.textContent, '');
});
