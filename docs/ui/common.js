export const $ = id => document.getElementById(id);

const number = new Intl.NumberFormat('en', {maximumFractionDigits: 2});
export const finite = value => typeof value === 'number' && Number.isFinite(value);
export const format = (value, unit = '') => finite(value) ? number.format(value) + unit : '—';
export const date = value => value && Number.isFinite(Date.parse(value)) ? new Date(value).toLocaleString() : '—';
export const folded = value => String(value).toLowerCase();

export function node(tag, text, attrs = {}) {
  const element = document.createElement(tag);
  if (text !== undefined) element.textContent = text;
  for (const [key, value] of Object.entries(attrs)) element.setAttribute(key, value);
  return element;
}

export function button(label, action, parent) {
  const element = node('button', label, {type: 'button'});
  element.addEventListener('click', action);
  parent?.append(element);
  return element;
}

export function status(message, kind = 'success') {
  const output = $('status');
  output.textContent = message;
  output.title = message;
  output.setAttribute('data-state', kind);
}

export function stats(items, label) {
  const list = node('dl', undefined, {'data-ui': 'stats', 'aria-label': label});
  for (const [name, value] of items) {
    const item = node('div');
    item.append(node('dt', name), node('dd', value));
    list.append(item);
  }
  return list;
}

export function table(headings, rows) {
  const wrap = node('div', undefined, {'data-ui': 'table-scroll', tabindex: '0'});
  const table = node('table'), head = node('thead'), line = node('tr'), body = node('tbody');
  for (const heading of headings) line.append(node('th', heading, {scope: 'col'}));
  head.append(line);
  for (const row of rows) {
    const line = node('tr');
    for (const value of row) line.append(node('td', String(value ?? '—')));
    body.append(line);
  }
  table.append(head, body);
  wrap.append(table);
  return wrap;
}

export function readinessTable(report) {
  return table(['Model', 'Readiness', 'Runtime', 'Model files', 'In memory', 'Details', 'Last inference'],
    report.models.map(row => [row.id, row.status, row.runtime, row.files,
      row.loaded == null ? 'Unknown' : row.loaded ? 'Yes' : 'No', row.detail,
      row.last_inference ? date(row.last_inference.checked_at) + ' · ' +
        (row.last_inference.success ? 'Succeeded' : row.last_inference.detail) : 'Untested']));
}

export async function api(path, method = 'GET', body) {
  const inventory = ['/monitoring/endpoints', '/monitoring/stt', '/monitoring/tts'].includes(path);
  const controller = new AbortController();
  const timeout = setTimeout(() => controller.abort(), inventory ? 35000 : 8000);
  try {
    const response = await fetch(document.body.dataset.prefix + path, {
      method, cache: 'no-store', credentials: 'same-origin', signal: controller.signal,
      headers: body === undefined ? {} : {'Content-Type': 'application/json'},
      body: body === undefined ? undefined : JSON.stringify(body),
    });
    const value = await response.json();
    if (!response.ok) throw new Error(value.code || value.error?.code || 'HTTP ' + response.status);
    return value;
  } finally { clearTimeout(timeout); }
}

export function select(label, values, selected, change, parent) {
  const wrapper = node('label', label), input = node('select');
  for (const [value, text] of values) input.append(node('option', text, {value}));
  input.value = selected;
  input.addEventListener('change', () => change(input.value));
  wrapper.append(input);
  parent.append(wrapper);
  return input;
}

export const ollamaModelKey = name => name.toLowerCase() + (name.split('/').at(-1).includes(':') ? '' : ':latest');
