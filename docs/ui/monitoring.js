import {trafficChart, trafficLegend} from './traffic-chart.js';
import {$, button, date, format, node, select, stats, status, table} from './common.js';
import {createDashboard, serviceReads, showServiceSummary} from './dashboard.js';

export function mountMonitoring() {
  const state = {
    interval: 'minute', excludeMonitoring: false, logBefore: null, logCursors: [], logMethod: '', logStatus: '',
    histogramExpanded: false, activeLimit: 100, logQuery: '', logSince: '', logUntil: '',
  };
  const parts = {content: node('div')};
  $('panel').append(parts.content);
  const poll = createDashboard(state, requests, drawMonitoring, {receive});
  function requests() {
    const reads = [...serviceReads];
    const exclude = String(state.excludeMonitoring), log = new URLSearchParams({limit: '50', exclude_monitoring: exclude});
    if (state.logBefore !== null) log.set('before', state.logBefore);
    if (state.logMethod) log.set('method', state.logMethod);
    if (state.logStatus) log.set('status_code', state.logStatus);
    if (state.logQuery) log.set('q', state.logQuery);
    if (state.logSince) log.set('since', new Date(state.logSince + 'Z').toISOString());
    if (state.logUntil) log.set('until', new Date(state.logUntil + 'Z').toISOString());
    reads.push(['activity', '/monitoring/active?limit=' + state.activeLimit + '&exclude_monitoring=' + exclude],
      ['requestLog', '/monitoring/requests?' + log],
      ['histogram', '/monitoring/histogram?interval=' + state.interval + '&exclude_monitoring=' + exclude]);
    return reads;
  }
  function receive(key, value) {
    if (value.instance_id) {
      if (state.monitorInstance && state.monitorInstance !== value.instance_id && value.storage !== 'daily-jsonl') {
        state.logBefore = null;
        state.logCursors = [];
        state.requestLog = null;
        poll.invalidate();
      }
      state.monitorInstance = value.instance_id;
    }
    state[key] = value;
  }

  function drawService() {
    const service = state.service, run = state.calibration?.run;
    parts.service.replaceChildren(stats([
      ['Service', service ? service.ready ? 'ready' : 'not ready' : 'unknown'],
      ['Endpoints', state.calibration ? String(state.calibration.endpoints.length) : '—'],
      ['Active requests', format(state.connections?.active_connections)],
      ['Calibration', run?.state || 'not started'],
    ], 'Compute summary'));
    if (!service) { parts.service.append(node('p', 'Service status unavailable.')); return; }
    parts.service.append(table(['Service', 'Value'], [
      ['Name', service.service], ['Stage', service.stage], ['Authentication', service.authentication],
      ['Protocol', service.protocol_version], ['Implemented', service.implemented.join(', ')], ['Pending', service.pending.join(', ')],
    ]));
    parts.service.append(node('h3', 'Dependencies'));
    parts.service.append(service.dependencies.length ? table(['Name', 'Required', 'Ready'], service.dependencies.map(value => [value.name, value.required, value.ready]))
      : node('p', 'No managed dependencies. Service readiness does not imply model availability.'));
  }
  function requestTarget(record) {
    if (!record.model) return '—';
    const endpoint = state.connections?.endpoints.find(value => value.id === record.endpoint_id);
    return record.model_group + ' / ' + record.model + (endpoint ? ' @ ' + endpoint.url : '');
  }
  function drawHistogram() {
    const result = state.histogram;
    parts.histogram.replaceChildren();
    if (!result) { parts.histogram.append(node('p', 'Waiting for histogram data.')); return; }
    const total = result.totals;
    parts.histogram.append(node('p', format(total.requests) + ' finished · ' + format(total.errors) + ' failed · '
      + format(total.cancelled) + ' cancelled / disconnected'));
    parts.histogram.append(trafficChart(result, parts.histogram.clientWidth), node('p', 'UTC buckets · completion time · last bucket is partial. No observations before '
      + date(result.observed_since) + '. Hover a bar for counts.'));
    const details = node('details');
    details.open = state.histogramExpanded;
    details.append(node('summary', 'Histogram values'));
    details.addEventListener('toggle', () => { state.histogramExpanded = details.open; });
    details.append(table(['Start (UTC)', 'Requests', 'Failed', 'Cancelled', 'Coverage'], result.buckets.map(bucket => [
      bucket.start, bucket.requests, bucket.errors, bucket.cancelled, !bucket.observed ? 'not observed' : bucket.partial ? 'partial' : 'full',
    ])));
    parts.histogram.append(trafficLegend(), details);
  }
  function drawMonitoring() {
    showServiceSummary(state);
    const scroll = $('panel').scrollTop, positions = {};
    for (const key of ['active', 'log', 'histogram', 'service']) {
      positions[key] = [...parts[key].querySelectorAll('[data-ui~="table-scroll"]')].map(element => ({
        left: element.scrollLeft, focused: element === document.activeElement,
      }));
    }
    drawService();
    const activity = state.activity, log = state.requestLog;
    parts.requestSummary.replaceChildren();
    if (activity) parts.requestSummary.append(stats([
      ['Received / process', format(activity.totals.received)], ['Finished / process', format(activity.totals.finished)],
      ['Active / process', format(activity.totals.active)], ['Failed / process', format(activity.totals.errors)],
      ['Cancelled / process', format(activity.totals.cancelled)],
    ], 'Server request totals'));
    parts.active.replaceChildren();
    if (!activity) parts.active.append(node('p', 'Waiting for active request data.'));
    else {
      parts.active.append(node('p', activity.active_count + ' active in this view'
        + (activity.truncated ? ' · showing first ' + activity.requests.length : '')));
      parts.active.append(activity.requests.length ? table(['ID', 'Method / route', 'Phase / HTTP', 'Elapsed', 'Bytes in / out', 'Proxy target'], activity.requests.map(record => [
        '#' + record.id, record.method + ' ' + record.path, record.phase + ' / ' + (record.status_code ?? 'pending'),
        format(record.duration_seconds * 1000, ' ms'), record.request_bytes + ' / ' + record.response_bytes, requestTarget(record),
      ])) : node('p', 'No ongoing API requests in this view.'));
    }
    parts.moreActive.hidden = !activity?.truncated || state.activeLimit >= 1000;
    drawHistogram();
    parts.log.replaceChildren();
    if (!log) parts.log.append(node('p', 'Waiting for request history.'));
    else {
      parts.log.append(node('p', 'Retained ' + log.retained_requests + ' · cached ' + log.cached_requests + ' / ' + log.log_capacity
        + ' · ' + (state.logBefore === null ? 'latest completions' : 'older page') + ' · since ' + date(log.observed_since)));
      if (log.log_status) parts.log.append(node('p', 'Daily log · buffered ' + log.log_status.buffered_entries + ' / ' + log.log_status.buffer_capacity
        + ' · flush every ' + log.log_status.flush_interval_seconds + ' s · last flush ' + date(log.log_status.last_flush_at)
        + (log.log_status.error === 'archive_unavailable' ? ' · archive unavailable, recording in memory' : '')
        + (log.log_status.error === 'append_failed' ? ' · write failed, buffered rows await retry' : '')
        + (log.log_status.dropped_entries ? ' · archive writes dropped since startup: ' + log.log_status.dropped_entries : '')
        + (log.log_status.ignored_lines ? ' · skipped archive lines: ' + log.log_status.ignored_lines : '')));
      if (log.partial) parts.log.append(node('p', 'History is incomplete because the archive could not be read.'));
      parts.log.append(log.requests.length ? table(['Completion', 'Finished', 'Method / route', 'HTTP / state', 'Duration', 'Proxy target', 'Request ID'], log.requests.map(record => [
        '#' + record.completion_id, date(record.finished_at), record.method + ' ' + record.path,
        (record.status_code ?? '—') + ' / ' + record.state, format(record.duration_seconds * 1000, ' ms'), requestTarget(record), record.request_id,
      ])) : node('p', 'No matching requests in the available history.'));
    }
    parts.older.disabled = !log?.next_before;
    parts.newer.disabled = !state.logCursors.length;
    parts.newest.disabled = state.logBefore === null;
    for (const [key, tables] of Object.entries(positions)) {
      parts[key].querySelectorAll('[data-ui~="table-scroll"]').forEach((element, index) => {
        if (!tables[index]) return;
        element.scrollLeft = tables[index].left;
        if (tables[index].focused) element.focus({preventScroll: true});
      });
    }
    $('panel').scrollTop = scroll;
  }
  function monitoringChanged({resetLog = false} = {}) {
    if (resetLog) { state.logBefore = null; state.logCursors = []; state.requestLog = null; }
    poll.invalidate();
    drawMonitoring();
    poll.read();
  }

  const parent = parts.content;
  parent.setAttribute('data-ui', 'request-monitoring');
  parent.append(node('p', 'Server-side API traffic, including streams, errors and dashboard reads. Daily logs and historical histograms survive restarts; active requests and process totals reset. No prompts, query strings or credentials are recorded.'));
  const label = node('label', undefined, {'data-ui': 'monitor-toggle'}), exclude = node('input', undefined, {type: 'checkbox'});
  exclude.checked = state.excludeMonitoring;
  exclude.addEventListener('change', () => {
    state.excludeMonitoring = exclude.checked; state.activity = null; state.histogram = null;
    monitoringChanged({resetLog: true});
  });
  label.append(exclude, node('span', 'Hide monitoring traffic in tables and histogram'));
  parts.requestSummary = node('div');
  $('context-panel').append(label);
  parent.append(parts.requestSummary, node('h3', 'Active API requests'));
  parts.active = node('div');
  parent.append(parts.active);
  parts.moreActive = button('show more active requests', () => {
    state.activeLimit = Math.min(1000, state.activeLimit + 100); monitoringChanged();
  }, parent);
  const section = node('section', undefined, {'data-ui': 'monitor-section', 'aria-label': 'Request histogram'});
  section.append(node('h3', 'Request histogram'));
  select('Bucket size / history window', [['minute', 'Minute / last hour'], ['ten_minutes', '10 min / last day'],
    ['hour', 'Hour / last week'], ['day', 'Day / last 30 days']], state.interval, value => {
    state.interval = value; state.histogram = null; monitoringChanged();
  }, $('context-panel'));
  parts.histogram = node('div');
  section.append(parts.histogram);
  parent.append(section, node('h3', 'API request log'));
  const filters = node('div', undefined, {'data-ui': 'model-filters'});
  select('Method', [['', 'All methods'], ...['GET', 'POST', 'PUT', 'PATCH', 'DELETE', 'HEAD', 'OPTIONS'].map(value => [value, value])], state.logMethod,
    value => { state.logMethod = value; monitoringChanged({resetLog: true}); }, filters);
  select('HTTP status', [['', 'All statuses'], ...[200, 202, 204, 400, 401, 403, 404, 409, 422, 429, 500, 502, 503, 504].map(value => [String(value), String(value)])], state.logStatus,
    value => { state.logStatus = value; monitoringChanged({resetLog: true}); }, filters);
  const search = node('form', undefined, {'data-ui': 'model-filters', 'aria-label': 'Search request archive'});
  const queryLabel = node('label', 'Find in request metadata'), query = node('input', undefined, {type: 'search', maxlength: '256'});
  query.value = state.logQuery;
  queryLabel.append(query);
  const sinceLabel = node('label', 'From (UTC)'), since = node('input', undefined, {type: 'datetime-local'});
  since.value = state.logSince; sinceLabel.append(since);
  const untilLabel = node('label', 'Until (UTC, exclusive)'), until = node('input', undefined, {type: 'datetime-local'});
  until.value = state.logUntil; untilLabel.append(until);
  const submit = node('button', 'Search', {type: 'submit'});
  search.append(queryLabel, sinceLabel, untilLabel, submit);
  search.addEventListener('submit', event => {
    event.preventDefault();
    if (since.value && until.value && since.value > until.value) {
      status('The end of the search range must not precede its start.', 'error'); return;
    }
    state.logQuery = query.value.trim(); state.logSince = since.value; state.logUntil = until.value;
    monitoringChanged({resetLog: true});
  });
  button('clear search', () => {
    state.logQuery = query.value = ''; state.logSince = since.value = ''; state.logUntil = until.value = '';
    monitoringChanged({resetLog: true});
  }, search);
  parts.log = node('div');
  $('context-panel').append(filters);
  parent.append(search, parts.log);
  const paging = node('div', undefined, {'data-ui': 'log-paging'});
  parts.newest = button('newest', () => { state.logBefore = null; state.logCursors = []; state.requestLog = null; monitoringChanged(); }, paging);
  parts.newer = button('newer', () => { state.logBefore = state.logCursors.pop() ?? null; state.requestLog = null; monitoringChanged(); }, paging);
  parts.older = button('older', () => {
    if (!state.requestLog?.next_before) return;
    state.logCursors.push(state.logBefore); state.logBefore = state.requestLog.next_before; state.requestLog = null; monitoringChanged();
  }, paging);
  const service = node('details');
  parts.service = node('div');
  service.append(node('summary', 'Service details'), parts.service);
  parent.append(paging, service);
  drawMonitoring();
  return poll;
}
