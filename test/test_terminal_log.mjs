import assert from 'node:assert/strict';
import test from 'node:test';
import {mountTerminalLog} from '../docs/ui/terminal-log.js';

test('terminal dashboard applies time bounds and error filters and maintains page order', async t => {
  class Element extends EventTarget {
    value = '';
    children = [];
    setAttribute(name, value) { this[name] = value; }
    append(...items) { this.children.push(...items); }
    replaceChildren(...items) { this.children = items; }
    reportValidity() { return true; }
  }
  const elements = new Map(), requests = [];
  function element(id) {
    if (!elements.has(id)) elements.set(id, new Element());
    return elements.get(id);
  }
  const original = Object.getOwnPropertyDescriptor(globalThis, 'document');
  Object.defineProperty(globalThis, 'document', {value: {getElementById: element, createElement: () => new Element()},
    configurable: true});
  t.after(() => original ? Object.defineProperty(globalThis, 'document', original) : delete globalThis.document);
  element('terminal-severity').value = 'errors';
  element('terminal-from').value = '2026-03-01T10:00';
  element('terminal-until').value = '2026-03-04T10:00';
  const base = {level: 'ERROR', stream: 'stderr', timestamp: '2026-03-02T10:00:00Z', continuation: false};
  t.mock.method(globalThis, 'fetch', async (path, options) => {
    requests.push(new URL(path, 'http://localhost'));
    if (!options.headers.Authorization) return Response.json({detail: 'Enter the configured SUSI bearer key.'}, {status: 401});
    assert.equal(options.headers.Authorization, 'Bearer operator');
    return Response.json({entries: [{...base, message: 'last <script>'}, {...base, message: 'first'}],
      next_before: '2026-03-02/7'});
  });
  const page = mountTerminalLog({root: '/proxy/api/v1/compute'});
  await page.refresh();
  assert.ok(element('terminal-auth').open);
  element('terminal-key').value = 'operator';
  element('terminal-login').dispatchEvent(new Event('submit', {cancelable: true}));
  await new Promise(resolve => setImmediate(resolve));
  let query = requests.at(-1).searchParams;
  assert.equal(query.get('severity'), 'errors');
  assert.equal(query.get('since'), new Date(element('terminal-from').value).toISOString());
  assert.equal(query.get('until'), new Date(element('terminal-until').value).toISOString());
  assert.deepEqual(element('terminal-rows').children.map(tr => tr.children[3].textContent), ['first', 'last <script>']);
  element('terminal-older').dispatchEvent(new Event('click'));
  await new Promise(resolve => setImmediate(resolve));
  assert.equal(requests.at(-1).searchParams.get('before'), '2026-03-02/7');
  element('terminal-day').dispatchEvent(new Event('click'));
  await new Promise(resolve => setImmediate(resolve));
  query = requests.at(-1).searchParams;
  assert.match(query.get('since'), /Z$/);
  assert.ok(!query.has('before') && !query.has('until'));
  element('terminal-reset').dispatchEvent(new Event('click'));
  await new Promise(resolve => setImmediate(resolve));
  assert.equal(requests.at(-1).search, '?severity=errors');
  page.dispose();
  assert.equal(element('terminal-key').value, '');
});
