import {$, finite, format, node} from './common.js';
import {createDashboard} from './dashboard.js';

const chatRequestTime = new Intl.DateTimeFormat(undefined, {year: 'numeric', month: '2-digit', day: '2-digit',
  hour: '2-digit', minute: '2-digit', second: '2-digit', fractionalSecondDigits: 3});
const logTime = new Intl.DateTimeFormat(undefined, {hour: '2-digit', minute: '2-digit', second: '2-digit',
  fractionalSecondDigits: 3, hourCycle: 'h23'});
const logDate = new Intl.DateTimeFormat(undefined, {dateStyle: 'short'});

export function mountChatLog() {
  const state = {};
  let logRows = new Map();
  const logOutcomes = {in_progress: 'In progress', ok: 'OK', http_error: 'HTTP error', error: 'Error',
    aborted: 'Aborted', client_closed: 'Client closed', server_closed: 'Server closed'};

  const outcome = $('log-outcome');
  for (const [value, label] of Object.entries(logOutcomes)) outcome.append(node('option', label, {value}));
  $('log-search').addEventListener('input', drawChatRequests);
  outcome.addEventListener('change', drawChatRequests);
  $('log-mode').addEventListener('change', drawChatRequests);
  $('log-columns').addEventListener('change', event => {
    $('chat-log-table').toggleAttribute('data-expanded', event.target.checked);
  });

  function drawChatRequests() {
    const snapshot = state.chatRequests;
    const summary = $('log-count'), updated = $('log-updated');
    if (!snapshot) {
      summary.textContent = state.errors.length ? 'Request log unavailable.' : 'Reading request log…';
      return;
    }
    const query = $('log-search').value.trim().toLowerCase(), mode = $('log-mode').value, outcome = $('log-outcome').value;
    const matches = snapshot.requests.filter(row =>
      (!mode || (row.mode ?? 'unknown') === mode) && (!outcome || row.outcome === outcome) && (!query ||
        [row.id, row.request_id, row.client_ip, row.user_agent, row.method, row.requested_model,
          row.target_model, row.target_endpoint, row.status_code].some(value => String(value ?? '').toLowerCase().includes(query))));
    updated.dateTime = snapshot.generated_at;
    updated.textContent = 'Updated ' + chatRequestTime.format(new Date(snapshot.generated_at));
    const count = format(snapshot.requests.length) + ' / ' + format(snapshot.capacity) + ' requests';
    const summaryText = !snapshot.requests.length ? 'No chat requests yet. ' + count
      : query || mode || outcome ? matches.length + ' matching · ' + count : count;
    if (summary.textContent !== summaryText) summary.textContent = summaryText;
    const body = $('log-rows'), cache = new Map();
    const lines = matches.map(row => {
      const old = logRows.get(row.id);
      // A finished entry is immutable. Keep its DOM across polling snapshots.
      const line = old && old.started === row.started_at ? old.line : chatLogRow(row);
      if (row.outcome !== 'in_progress') cache.set(row.id, {started: row.started_at, line});
      return line;
    });
    logRows = cache;
    if (body.rows.length !== lines.length || lines.some((line, i) => body.rows[i] !== line)) body.replaceChildren(...lines);
  }

  function chatLogRow(row) {
    const seconds = value => finite(value) ? value.toFixed(3) : '—';
    const cell = value => node('td', value ?? '—');
    const line = node('tr');
    const result = cell([row.status_code, logOutcomes[row.outcome]].filter(value => value != null).join(' '));
    result.setAttribute('data-state', row.outcome === 'ok' ? 'success' : row.outcome === 'in_progress' ? 'busy' : 'error');
    const start = new Date(row.started_at);
    const started = cell(logTime.format(start));
    started.append(node('small', logDate.format(start)));
    const responseMode = cell(row.mode === 'stream' ? 'Stream' : row.mode === 'json' ? 'JSON' : '—');
    responseMode.append(node('small', row.method));
    line.append(started, result, cell(seconds(row.duration_seconds)), responseMode, cell(row.client_ip),
      cell(row.requested_model), cell(row.target_model), cell(seconds(row.ttft_seconds)), cell(format(row.tokens_per_second)),
      cell(row.target_endpoint));
    const id = cell(row.request_id);
    id.append(node('small', '#' + row.id));
    for (const detail of [id, cell(row.user_agent), cell(seconds(row.time_to_target_seconds)),
      cell(format(row.request_bytes / 1024)), cell(row.prompt_tokens), cell(row.completion_tokens)]) {
      detail.setAttribute('data-detail', '');
      line.append(detail);
    }
    return line;
  }
  const poll = createDashboard(state, () => [['chatRequests', '/monitoring/chat-requests']], drawChatRequests);
  drawChatRequests();
  return poll;
}
