import {$, node, status} from './common.js';

export function mountTerminalLog({root}) {
  const rows = $('terminal-rows'), summary = $('terminal-summary'), key = $('terminal-key');
  const from = $('terminal-from'), until = $('terminal-until'), severity = $('terminal-severity');
  const older = $('terminal-older'), newer = $('terminal-newer');
  let controller, next, pages = [null], filters = new URLSearchParams();

  function clear() {
    rows.replaceChildren();
    older.disabled = newer.disabled = true;
  }

  async function refresh() {
    controller?.abort();
    const signal = (controller = new AbortController()).signal;
    const params = new URLSearchParams(filters);
    if (pages.at(-1)) params.set('before', pages.at(-1));
    clear();
    summary.textContent = 'Reading terminal output…';
    try {
      const response = await fetch(root + '/monitoring/terminal?' + params, {
        signal, credentials: 'same-origin', cache: 'no-store', redirect: 'error',
        headers: key.value ? {Authorization: 'Bearer ' + key.value} : {},
      });
      const result = await response.json();
      if (signal.aborted) return;
      if (!response.ok) {
        if ([401, 403].includes(response.status)) $('terminal-auth').open = true;
        throw new Error(result.detail || 'HTTP ' + response.status);
      }
      for (const entry of result.entries.reverse()) {
        const tr = node('tr', undefined, {'data-level': entry.level});
        const stamp = new Date(entry.timestamp);
        const time = node('time', stamp.toLocaleString(undefined, {dateStyle: 'short', timeStyle: 'medium'}),
          {datetime: entry.timestamp, title: entry.timestamp});
        const cell = node('td');
        cell.append(time);
        tr.append(cell, node('td', entry.level), node('td', entry.stream), node('td', entry.message.replace(/\x1b\[[0-?]*[ -/]*[@-~]/g, '')));
        rows.append(tr);
      }
      next = result.next_before;
      older.disabled = !next;
      newer.disabled = pages.length === 1;
      summary.textContent = result.entries.length ?
        result.entries.length + ' entries · oldest to newest on this page' : 'No terminal output matches these filters.';
      status('');
    } catch (error) {
      if (!signal.aborted) {
        summary.textContent = 'Terminal log unavailable.';
        status(error.message, 'error');
      }
    }
  }

  function apply() {
    if (!from.reportValidity() || !until.reportValidity()) return;
    if (from.value && until.value && new Date(from.value) >= new Date(until.value)) {
      controller?.abort(); clear();
      summary.textContent = 'Choose an end time after the start time.';
      return;
    }
    filters = new URLSearchParams({severity: severity.value});
    if (from.value) filters.set('since', new Date(from.value).toISOString());
    if (until.value) filters.set('until', new Date(until.value).toISOString());
    pages = [null];
    return refresh();
  }

  for (const [id, hours] of [['terminal-hour', 1], ['terminal-day', 24]]) {
    $(id).addEventListener('click', () => {
      const start = new Date(Date.now() - hours * 3600000);
      from.value = new Date(start.getTime() - start.getTimezoneOffset() * 60000).toISOString().slice(0, 19);
      until.value = '';
      apply();
    });
  }
  $('terminal-filters').addEventListener('submit', event => { event.preventDefault(); apply(); });
  severity.addEventListener('change', apply);
  $('terminal-reset').addEventListener('click', () => { from.value = until.value = ''; apply(); });
  $('terminal-login').addEventListener('submit', event => { event.preventDefault(); apply(); });
  older.addEventListener('click', () => { pages.push(next); refresh(); });
  newer.addEventListener('click', () => { pages.pop(); refresh(); });
  return {refresh, dispose() { controller?.abort(); key.value = ''; clear(); }};
}
