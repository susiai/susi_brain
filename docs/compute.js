/* Compute service views render dynamic values as plain text. */
'use strict';
import {mountChat} from './chat.js';
import {mountSpeech} from './audio.js';
import {mountTTS, speechModelKey} from './tts.js';
import {mountConfiguration} from './configuration.js';
(() => {
  const $ = id => document.getElementById(id);
  const root = document.body.dataset.prefix;
  const audioMonitors = {'stt-monitoring': 'stt', 'tts-monitoring': 'tts'};
  const navigation = $('site-nav');
  // Old bookmarks arrive at the home document because fragments never reach the server.
  if (location.pathname.endsWith('/') || location.pathname.endsWith('/index.html')) {
    function redirectBookmark() {
      const view = ['#configuration', '#model-routes'].includes(location.hash)
        ? 'chat-configuration' : location.hash.slice(1);
      const legacyPage = [...navigation.querySelectorAll('a[data-view]')]
        .find(link => link.dataset.view === view);
      if (!legacyPage) return false;
      const url = new URL(legacyPage.href);
      url.search = location.search;
      location.replace(url);
      return true;
    }
    if (redirectBookmark()) return;
    window.addEventListener('hashchange', redirectBookmark);
  }
  const menuGroups = [...navigation.querySelectorAll('[data-navigation-group]')];
  const pageChooser = $('site-page-chooser'), pageSelect = $('site-page-select');
  const compactNavigation = window.matchMedia('(max-width: 719px)');
  const state = {
    view: document.body.dataset.view, calibration: null, connections: null, service: null, fleet: null,
    fetching: null, mutating: false, timer: null, errors: [],
    scope: 'configured', controlsOpen: false, expanded: new Set(), limits: new Map(),
    activity: null, requestLog: null, chatRequests: null, histogram: null, monitorInstance: null, readVersion: 0,
    interval: 'minute', excludeMonitoring: false, logBefore: null, logCursors: [], logMethod: '', logStatus: '',
    histogramExpanded: false, activeLimit: 100,
    logQuery: '', logSince: '', logUntil: '',
  };
  const parts = {};
  let chatView = null;
  let speechView = null;
  let ttsView = null;
  const number = new Intl.NumberFormat('en', {maximumFractionDigits: 2});
  const chatRequestTime = new Intl.DateTimeFormat(undefined, {year: 'numeric', month: '2-digit', day: '2-digit',
    hour: '2-digit', minute: '2-digit', second: '2-digit', fractionalSecondDigits: 3});
  const logTime = new Intl.DateTimeFormat(undefined, {hour: '2-digit', minute: '2-digit', second: '2-digit',
    fractionalSecondDigits: 3, hourCycle: 'h23'});
  const logDate = new Intl.DateTimeFormat(undefined, {dateStyle: 'short'});
  const finite = value => typeof value === 'number' && Number.isFinite(value);
  const format = (value, unit = '') => finite(value) ? number.format(value) + unit : '—';
  const date = value => value && Number.isFinite(Date.parse(value)) ? new Date(value).toLocaleString() : '—';
  const folded = value => String(value).toLowerCase();

  function node(tag, text, attrs = {}) {
    const element = document.createElement(tag);
    if (text !== undefined) element.textContent = text;
    for (const [key, value] of Object.entries(attrs)) element.setAttribute(key, value);
    return element;
  }
  function button(label, action, parent) {
    const element = node('button', label, {type: 'button'});
    element.addEventListener('click', action);
    parent.append(element);
    return element;
  }
  function status(message, kind = state.errors.length ? 'error' : 'success') {
    $('status').textContent = message;
    $('status').title = message;
    $('status').setAttribute('data-state', kind);
  }
  function stats(items, label) {
    const list = node('dl', undefined, {'data-ui': 'stats', 'aria-label': label});
    for (const [name, value] of items) {
      const item = node('div');
      item.append(node('dt', name), node('dd', value));
      list.append(item);
    }
    return list;
  }
  function table(headings, rows) {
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
  async function api(path, method = 'GET', body) {
    const controller = new AbortController(), timeout = setTimeout(() => controller.abort(), ['/monitoring/endpoints', '/monitoring/stt', '/monitoring/tts'].includes(path) ? 35000 : 8000);
    try {
      const response = await fetch(root + path, {
        method, cache: 'no-store', credentials: 'same-origin', signal: controller.signal,
        headers: body === undefined ? {} : {'Content-Type': 'application/json'},
        body: body === undefined ? undefined : JSON.stringify(body),
      });
      const value = await response.json();
      if (!response.ok) throw new Error(value.code || value.error?.code || 'HTTP ' + response.status);
      return value;
    } finally { clearTimeout(timeout); }
  }
  function schedule(delay = 5000) {
    clearTimeout(state.timer);
    if (!document.hidden && !state.mutating && state.view !== 'swagger') state.timer = setTimeout(refresh, delay);
  }
  function refresh(forceInventory = false) {
    if ($('refresh').hidden || state.view === 'swagger') return;
    if (state.view === 'model-overview') return parts.refreshOverview(forceInventory === true);
    if (state.fetching) return state.fetching;
    clearTimeout(state.timer);
    $('refresh').disabled = true;
    const version = state.readVersion;
    const service = audioMonitors[state.view];
    const reads = service ? [[state.view, '/monitoring/' + service]]
      : state.view === 'chat-requests' ? [['chatRequests', '/monitoring/chat-requests']]
      : state.view === 'connections' ? [['connections', '/chat/connections']]
      : [['calibration', '/calibration'], ['connections', '/chat/connections'], ['service', '/status']];
    if (state.view === 'models') reads.push(['fleet', '/monitoring/endpoints']);
    if (state.view === 'monitoring') {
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
    }
    state.fetching = Promise.allSettled(reads.map(([, path]) => api(path))).then(results => {
      if (version !== state.readVersion) return;
      state.errors = [];
      results.forEach((result, index) => {
        if (result.status === 'fulfilled') {
          const value = result.value;
          if (value.instance_id) {
            if (state.monitorInstance && state.monitorInstance !== value.instance_id && value.storage !== 'daily-jsonl') {
              state.logBefore = null; state.logCursors = []; state.requestLog = null; state.readVersion += 1;
            }
            state.monitorInstance = value.instance_id;
          }
          state[reads[index][0]] = value;
        }
        else {
          if (reads[index][0] === 'fleet' || reads[index][0] in audioMonitors) state[reads[index][0]] = null;
          state.errors.push(reads[index][0] + ': ' + (result.reason.name === 'AbortError' ? 'request timed out' : result.reason.message));
        }
      });
      draw();
      status(state.errors.length ? 'Could not refresh Compute data. ' + state.errors.join('; ') : '');
    }).catch(() => status('Could not display Compute data. Use Refresh to try again.', 'error')).finally(() => {
      state.fetching = null;
      $('refresh').disabled = false;
      schedule(version === state.readVersion ? 5000 : 0);
    });
    return state.fetching;
  }
  async function mutate(method, body) {
    if (state.mutating) return;
    state.mutating = true;
    clearTimeout(state.timer);
    drawRun();
    let message, kind = 'success';
    try {
      // Finish older reads before applying a mutation's newer snapshot.
      if (state.fetching) await state.fetching;
      state.calibration = await api('/calibration', method, body);
      message = method === 'POST' ? 'Calibration started.' : 'Calibration cancelled; partial results retained.';
    } catch (error) {
      kind = 'error';
      message = error.name === 'AbortError' || error instanceof TypeError
        ? 'Request outcome uncertain. Check the refreshed run before starting again; the request was not retried.'
        : 'Calibration request failed: ' + error.message;
    } finally {
      await refresh();
      state.mutating = false;
      drawRun();
      schedule();
      status(message + (state.errors.length ? ' Refresh failed; displayed data may be stale.' : ''), kind);
    }
  }

  function endpointConnections(endpoint) {
    return state.connections?.endpoints.find(value => value.id === endpoint.id);
  }
  function endpointModels(endpoint, live) {
    const items = new Map();
    function item(name) {
      const speech = (state.calibration.speech_models || []).some(value => speechModelKey(value.name) === speechModelKey(name));
      const key = speech || live?.provider === 'ollama' ? speechModelKey(name) : folded(name);
      if (!items.has(key)) items.set(key, {name, groups: [], record: null, active: null});
      return items.get(key);
    }
    for (const [group, models] of Object.entries(state.calibration.model_groups)) {
      for (const model of models) {
        if (model.endpoints == null || model.endpoints.includes(endpoint.url)) item(model.name).groups.push({group, ranking: model.ranking});
      }
    }
    for (const model of state.calibration.speech_models || []) {
      if (!model.endpoints || model.endpoints.includes(endpoint.url)) item(model.name).groups.push({group: 'speech'});
    }
    for (const name of live?.inventory || []) Object.assign(item(name), {name, listed: true});
    for (const resident of live?.resident || []) item(resident.name).resident = resident;
    for (const [name, record] of Object.entries(state.calibration.results[endpoint.id] || {})) {
      Object.assign(item(name), {name, record});
      if (record.task === 'speech' && !item(name).groups.some(value => value.group === 'speech')) item(name).groups.push({group: 'speech'});
    }
    const active = endpointConnections(endpoint);
    if (active) {
      for (const model of items.values()) model.active = 0;
      for (const [name, count] of Object.entries(active.models)) {
        Object.assign(item(name), {name, active: count});
      }
    }
    return [...items.values()];
  }
  function matches(model, query, group) {
    return folded(model.name).includes(query)
      && (group === 'all' || model.groups.some(value => value.group === group));
  }
  function compare(left, right, sort) {
    if (sort === 'speed') {
      const speech = model => model.groups.some(value => value.group === 'speech');
      if (speech(left) !== speech(right)) return speech(left) ? 1 : -1;
      const name = speech(left) ? 'real_time_factor' : 'tokens_per_second';
      const a = left.record?.metrics?.[name], b = right.record?.metrics?.[name];
      if (finite(a) !== finite(b)) return finite(a) ? -1 : 1;
      if (finite(a) && a !== b) return speech(left) ? a - b : b - a;
      const first = speech(left) ? 'ttfa_seconds' : 'ttft_seconds';
      const aFirst = left.record?.metrics?.[first], bFirst = right.record?.metrics?.[first];
      if (finite(aFirst) !== finite(bFirst)) return finite(aFirst) ? -1 : 1;
      if (finite(aFirst) && aFirst !== bFirst) return aFirst - bFirst;
    }
    return left.name.localeCompare(right.name);
  }
  function modelRow(endpoint, model, live) {
    const row = node('li', undefined, {'data-ui': 'model-row'}), record = model.record;
    const heading = node('div', undefined, {'data-ui': 'model-heading'});
    heading.append(node('h3', model.name));
    const speech = model.groups.some(value => value.group === 'speech');
    for (const {group, ranking} of model.groups) heading.append(node('span', group === 'speech' ? 'speech' : group + ' / ' + format(ranking), {'data-ui': 'badge'}));
    const availability = model.listed ? 'Advertised' : live?.inventory ? 'Missing from inventory' : 'Inventory unknown';
    heading.append(node('span', availability, {'data-ui': 'badge', 'data-state': model.listed ? 'success' : live?.inventory ? 'error' : 'neutral'}));
    if (live?.provider === 'ollama') heading.append(node('span', model.resident ? 'Loaded' : live.resident ? 'Unloaded' : 'Residency unknown',
      {'data-ui': 'badge', 'data-state': model.resident ? 'success' : 'neutral'}));
    if (model.active > 0) heading.append(node('span', model.active + ' active', {'data-ui': 'badge active'}));
    row.append(heading);
    if (model.resident) {
      const facts = [];
      if (finite(model.resident.size)) facts.push('Loaded size ' + format(model.resident.size / 2 ** 30, ' GiB'));
      if (finite(model.resident.size_vram)) facts.push('VRAM ' + format(model.resident.size_vram / 2 ** 30, ' GiB'));
      if (model.resident.expires_at) facts.push('Expires ' + date(model.resident.expires_at));
      if (facts.length) row.append(node('p', facts.join(' · ')));
    }
    if (!model.groups.length && !record) return row;
    const capabilities = node('div', undefined, {'data-ui': 'capabilities'});
    for (const name of speech ? ['speech'] : ['forms', 'vision', 'thinking']) {
      const supported = record?.capabilities?.[name];
      const meaning = supported === true ? 'demonstrated' : supported === false ? 'not demonstrated' : 'unknown';
      capabilities.append(node('span', name + ': ' + meaning, {title: name + ' fixed probe: ' + meaning,
        'data-state': supported === true ? 'success' : supported === false ? 'error' : 'neutral'}));
    }
    row.append(capabilities, stats([...(speech ? [
      ['Real-time factor', format(record?.metrics?.real_time_factor)],
      ['First audio', finite(record?.metrics?.ttfa_seconds) ? format(record.metrics.ttfa_seconds * 1000, ' ms') : '—'],
      ['Voice', record?.voice || '—'],
    ] : [
      ['Tokens / second', format(record?.metrics?.tokens_per_second, ' tok/s')],
      ['First token', finite(record?.metrics?.ttft_seconds) ? format(record.metrics.ttft_seconds * 1000, ' ms') : '—'],
    ]),
      ['Active requests', format(model.active)],
      ['Last measured', date(record?.finished_at)],
    ], model.name + ' measurements'));
    if (record) {
      const key = endpoint.id + '/' + folded(model.name), detail = node('details');
      detail.open = state.expanded.has(key);
      detail.addEventListener('toggle', () => detail.open ? state.expanded.add(key) : state.expanded.delete(key));
      detail.append(node('summary', 'Checks · ' + record.state));
      detail.append(table(['Probe', 'State', 'Duration', 'Error / HTTP'], Object.entries(record.checks).map(([name, check]) => [
        name, check.state, format(check.duration_seconds, ' s'), [check.error_code, check.http_status].filter(value => value != null).join(' / ') || '—',
      ])));
      if (record.task === 'speech') detail.append(node('p', 'WAV / 24 kHz mono · voices: ' + (record.speech?.voices.join(', ') || 'not measured')
        + ' · audio duration: ' + format(record.metrics?.audio_duration_seconds, ' s')));
      else if (record.metrics) detail.append(node('p', 'Generation rate: ' + format(record.metrics.generation_tokens_per_second, ' tok/s')
        + ' · completion tokens: ' + format(record.metrics.completion_tokens) + ' · token source: ' + record.metrics.token_count_source));
      row.append(detail);
    }
    return row;
  }
  function endpointCard(endpoint, models, live) {
    const card = node('section', undefined, {'data-ui': 'endpoint', 'aria-label': endpoint.url});
    const header = node('header'), heading = node('h3', endpoint.url);
    header.append(heading, node('span', live?.status || 'Status unknown', {'data-ui': 'badge',
      'data-state': live?.status === 'online' ? 'success' : live ? 'error' : 'neutral'}));
    const records = Object.values(state.calibration.results[endpoint.id] || {}), active = endpointConnections(endpoint);
    card.append(header, stats([
      ['Provider', live?.provider === 'ollama' ? 'Ollama' + (live.version ? ' ' + live.version : '') : live ? 'OpenAI-compatible' : '—'],
      ['Advertised models', format(live?.inventory?.length)],
      ...(live?.provider === 'ollama' ? [['Loaded models', format(live.resident?.length)]] : []),
      ['Passed calibration', records.length ? records.filter(record => record.available === true).length + ' / ' + records.length : '—'],
      ['Active requests', format(active?.active_connections)],
      ['Active models', active ? String(Object.keys(active.models).length) : '—'],
    ], endpoint.url + ' summary'));
    if (live && Object.keys(live.errors).length) card.append(node('p',
      Object.entries(live.errors).map(([probe, code]) => probe + ': ' + code).join(' · '), {'data-state': 'error'}));
    const list = node('ul', undefined, {'data-ui': 'model-list'}), limit = state.limits.get(endpoint.id) || 25;
    for (const model of models.slice(0, limit)) list.append(modelRow(endpoint, model, live));
    if (!models.length) list.append(node('li', 'No models match this filter.'));
    card.append(list);
    if (models.length > limit) button('show next 25 · ' + limit + ' / ' + models.length, () => {
      state.limits.set(endpoint.id, limit + 25);
      drawModels();
    }, card);
    return card;
  }
  function drawModels() {
    if (!parts.models) return;
    const filters = $('model-filters').elements;
    const query = folded(filters.query.value), group = filters.group.value, sort = filters.sort.value;
    const signature = JSON.stringify([state.calibration, state.connections, state.fleet?.endpoints, query, group, sort, [...state.limits]]);
    if (parts.modelsSignature === signature) return;
    parts.modelsSignature = signature;
    const scroll = $('panel').scrollTop;
    parts.models.replaceChildren();
    if (!state.calibration) return;
    if (!state.calibration.endpoints.length) {
      parts.models.append(node('p', 'No inference endpoints configured.'), node('a', 'Add an inference endpoint', {href: 'chat-configuration.html'}));
    }
    for (const endpoint of state.calibration.endpoints) {
      const live = state.fleet?.endpoints.find(value => value.id === endpoint.id);
      const models = endpointModels(endpoint, live).filter(model => matches(model, query, group));
      parts.models.append(endpointCard(endpoint, models.sort((a, b) => compare(a, b, sort)), live));
    }
    $('panel').scrollTop = scroll;
  }
  function drawRun() {
    if (!parts.run) return;
    const run = state.calibration?.run, running = run?.state === 'running';
    parts.start.disabled = state.mutating || !state.calibration?.endpoints.length || running;
    parts.stop.disabled = state.mutating || !running;
    parts.scope.disabled = state.mutating || running;
    if (!state.calibration) return;
    const signature = JSON.stringify(run);
    if (parts.runSignature === signature) return;
    parts.runSignature = signature;
    parts.run.replaceChildren();
    if (!run) {
      parts.run.append(node('p', 'Start a calibration to measure model capabilities and speed.'));
      return;
    }
    parts.run.append(node('p', 'Run: ' + run.state + ' · phase: ' + run.phase
      + ' · features: ' + run.features_completed + '/' + run.total_models
      + ' · finished: ' + run.completed_models + '/' + run.total_models));
    if (running) {
      const progress = node('progress', undefined, {'aria-label': 'Calibration progress'});
      if (run.total_models) { progress.max = run.total_models * 2; progress.value = run.features_completed + run.completed_models; }
      parts.run.append(progress);
    }
    if (run.current) parts.run.append(node('p', run.current.model + ' · ' + run.current.step));
    if (run.error_code) parts.run.append(node('p', 'Run error: ' + run.error_code));
    if (run.finished_at) parts.run.append(node('p', 'Finished ' + date(run.finished_at)));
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
  function svgNode(tag, text, attributes = {}) {
    const element = document.createElementNS('http://www.w3.org/2000/svg', tag);
    if (text !== undefined) element.textContent = text;
    for (const [key, value] of Object.entries(attributes)) element.setAttribute(key, value);
    return element;
  }
  function drawHistogram() {
    const result = state.histogram;
    parts.histogram.replaceChildren();
    if (!result) { parts.histogram.append(node('p', 'Waiting for histogram data.')); return; }
    const total = result.totals;
    parts.histogram.append(node('p', format(total.requests) + ' finished · ' + format(total.errors) + ' failed · '
      + format(total.cancelled) + ' cancelled / disconnected'));
    const chartWidth = Math.max(320, Math.round(parts.histogram.clientWidth)), right = chartWidth - 20;
    const svg = svgNode('svg', undefined, {viewBox: '0 0 ' + chartWidth + ' 230', role: 'img', 'data-ui': 'request-histogram',
      'aria-label': total.requests + ' finished requests grouped by ' + result.interval + '; ' + total.errors + ' failed and ' + total.cancelled + ' cancelled.'});
    const maximum = Math.max(4, Math.ceil(Math.max(...result.buckets.map(bucket => bucket.requests)) / 4) * 4);
    const width = (right - 50) / result.buckets.length;
    for (let tick = 0; tick <= 4; tick++) {
      const y = 190 - tick * 40;
      svg.append(svgNode('line', undefined, {x1: 50, x2: right, y1: y, y2: y, 'data-ui': 'histogram-grid'}),
        svgNode('text', format(maximum * tick / 4), {x: 42, y: y + 4, 'text-anchor': 'end', 'data-ui': 'histogram-label'}));
    }
    result.buckets.forEach((bucket, index) => {
      const x = 50 + index * width, group = svgNode('g');
      group.append(svgNode('title', bucket.start + ' – ' + bucket.end + ': ' + bucket.requests + ' requests, '
        + bucket.errors + ' failed, ' + bucket.cancelled + ' cancelled' + (!bucket.observed ? ' (before observation)' : bucket.partial ? ' (partial bucket)' : '')));
      let y = 190;
      for (const [kind, count] of [['completed', bucket.requests - bucket.errors - bucket.cancelled], ['failed', bucket.errors], ['cancelled', bucket.cancelled]]) {
        const height = count / maximum * 160;
        y -= height;
        if (count) group.append(svgNode('rect', undefined, {x, y, width: Math.max(.5, width - .5), height,
          'data-ui': 'histogram-' + kind + (bucket.partial ? ' histogram-partial' : '')}));
      }
      group.append(svgNode('rect', undefined, {x, y: 30, width, height: 160, 'data-ui': 'histogram-hit'}));
      svg.append(group);
      if (index === 0 || index === Math.floor(result.buckets.length / 2) || index === result.buckets.length - 1) {
        const label = result.interval === 'day' ? bucket.start.slice(0, 10)
          : result.interval === 'hour' ? bucket.start.slice(5, 16).replace('T', ' ') : bucket.start.slice(11, 16);
        svg.append(svgNode('text', label, {x: index === result.buckets.length - 1 ? right : x, y: 216,
          'text-anchor': index === 0 ? 'start' : index === result.buckets.length - 1 ? 'end' : 'middle', 'data-ui': 'histogram-label'}));
      }
    });
    parts.histogram.append(svg, node('p', 'UTC buckets · completion time · last bucket is partial. No observations before '
      + date(result.observed_since) + '. Hover a bar for counts.'));
    const legend = node('p', undefined, {'data-ui': 'histogram-legend'});
    for (const [kind, label] of [['completed', 'completed'], ['failed', 'failed'], ['cancelled', 'cancelled / disconnected']]) {
      legend.append(node('span', label, {'data-ui': 'legend-' + kind}));
    }
    const details = node('details');
    details.open = state.histogramExpanded;
    details.append(node('summary', 'Histogram values'));
    details.addEventListener('toggle', () => { state.histogramExpanded = details.open; });
    details.append(table(['Start (UTC)', 'Requests', 'Failed', 'Cancelled', 'Coverage'], result.buckets.map(bucket => [
      bucket.start, bucket.requests, bucket.errors, bucket.cancelled, !bucket.observed ? 'not observed' : bucket.partial ? 'partial' : 'full',
    ])));
    parts.histogram.append(legend, details);
  }
  function drawMonitoring() {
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
      if (log.log_status) parts.log.append(node('p', 'Daily log · buffered ' + log.log_status.buffered_entries
        + ' · flush every ' + log.log_status.flush_interval_seconds + ' s · last flush ' + date(log.log_status.last_flush_at)
        + (log.log_status.error ? ' · WRITE FAILED: buffered rows retained' : '')
        + (log.log_status.ignored_lines ? ' · skipped archive lines: ' + log.log_status.ignored_lines : '')));
      parts.log.append(log.requests.length ? table(['Completion', 'Finished', 'Method / route', 'HTTP / state', 'Duration', 'Proxy target', 'Request ID'], log.requests.map(record => [
        '#' + record.completion_id, date(record.finished_at), record.method + ' ' + record.path,
        (record.status_code ?? '—') + ' / ' + record.state, format(record.duration_seconds * 1000, ' ms'), requestTarget(record), record.request_id,
      ])) : node('p', 'No retained requests match the current filters.'));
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
    state.readVersion += 1;
    drawMonitoring();
    refresh();
  }
  const logOutcomes = {in_progress: 'In progress', ok: 'OK', http_error: 'HTTP error', error: 'Error',
    aborted: 'Aborted', client_closed: 'Client closed', server_closed: 'Server closed'};

  function mountChatLog() {
    const outcome = $('log-outcome');
    for (const [value, label] of Object.entries(logOutcomes)) outcome.append(node('option', label, {value}));
    $('log-search').addEventListener('input', drawChatRequests);
    outcome.addEventListener('change', drawChatRequests);
    $('log-mode').addEventListener('change', drawChatRequests);
    $('log-columns').addEventListener('change', event => {
      $('chat-log-table').toggleAttribute('data-expanded', event.target.checked);
    });
    drawChatRequests();
  }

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
    const count = number.format(snapshot.requests.length) + ' / ' + number.format(snapshot.capacity) + ' requests';
    const summaryText = !snapshot.requests.length ? 'No chat requests yet. ' + count
      : query || mode || outcome ? matches.length + ' matching · ' + count : count;
    if (summary.textContent !== summaryText) summary.textContent = summaryText;
    const body = $('log-rows'), cache = new Map();
    const lines = matches.map(row => {
      const old = parts.logRows?.get(row.id);
      // A finished entry is immutable. Keep its DOM across polling snapshots.
      const line = old && old.started === row.started_at ? old.line : chatLogRow(row);
      if (row.outcome !== 'in_progress') cache.set(row.id, {started: row.started_at, line});
      return line;
    });
    parts.logRows = cache;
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
  function mountMonitoring() {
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
  }
  function drawConnections() {
    parts.content.replaceChildren(node('p', 'Shared chat, transcription, synthesis and calibration reservations, including requests waiting for headers. Counts are local to this process; idle sockets and discovery are excluded.'));
    if (!state.connections) { parts.content.append(node('p', 'Connection data unavailable.')); return; }
    parts.content.append(stats([['Total active requests', format(state.connections.active_connections)]], 'Connection summary'));
    if (!state.connections.endpoints.length) parts.content.append(node('p', 'No endpoints configured.'));
    for (const endpoint of state.connections.endpoints) {
      const section = node('section', undefined, {'data-ui': 'endpoint'}), header = node('header');
      header.append(node('h3', endpoint.url), node('span', endpoint.active_connections + ' active', {'data-ui': 'badge'}));
      section.append(header, Object.keys(endpoint.models).length ? table(['Model', 'Active requests'], Object.entries(endpoint.models))
        : node('p', 'No active requests.'));
      parts.content.append(section);
    }
  }
  function drawAudioMonitor(service) {
    const snapshot = state[state.view];
    parts.content.replaceChildren();
    $('endpoint-count').textContent = snapshot ? snapshot.endpoints.length + (snapshot.endpoints.length === 1 ? ' service endpoint' : ' service endpoints') : '';
    if (!snapshot) return;
    parts.content.append(node('p', 'Last checked ' + date(snapshot.checked_at)));
    if (!snapshot.endpoints.length) parts.content.append(node('p', service === 'stt'
      ? (snapshot.legacy ? 'Using built-in transcription for small and smart.' : 'No remote transcription endpoints configured.')
      : 'No synthesis endpoints configured.'));
    for (const endpoint of snapshot.endpoints) {
      const card = node('section', undefined, {'data-ui': 'endpoint'}), header = node('header');
      header.append(node('h3', endpoint.url), node('span', endpoint.status, {'data-ui': 'badge',
        'data-state': endpoint.status === 'online' ? 'success' : 'error'}));
      card.append(header, stats([['Provider', endpoint.provider === 'ollama' ? 'Ollama' : 'OpenAI-compatible'],
        ['Active requests', endpoint.active_requests], ['Model routes', endpoint.models.length]], 'Service endpoint'));
      if (endpoint.models.length) card.append(table(['Provider model', 'Inventory',
        ...(endpoint.provider === 'ollama' ? ['Residency'] : []), 'Active requests', 'Ranking', ...(service === 'tts' ? ['Default voice'] : [])],
        endpoint.models.map(m => [m.name, m.advertised === null ? 'Unknown' : m.advertised ? 'Advertised' : 'Missing',
          ...(endpoint.provider === 'ollama' ? [m.loaded === null ? 'Unknown' : m.loaded ? 'Loaded' : 'Unloaded'] : []),
          m.active_requests, m.ranking, ...(service === 'tts' ? [m.default_voice] : [])])));
      else card.append(node('p', 'No model routes assigned to this endpoint.'));
      for (const [probe, error] of Object.entries(endpoint.errors)) card.append(node('p', probe + ': ' + error, {'data-state': 'error'}));
      parts.content.append(card);
    }
  }
  function mountOverview() {
    const search = $('overview-search'), category = $('overview-category'), order = $('overview-order');
    const activity = $('overview-activity'), feed = $('balance-feed');
    const services = [
      {id: 'chat', label: 'Chat', path: '/monitoring/endpoints'},
      {id: 'stt', label: 'Speech to text', path: '/monitoring/stt'},
      {id: 'tts', label: 'Text to speech', path: '/monitoring/tts'},
    ];
    const pageSize = 100;
    let rows = [], page = 0, lastRead = -Infinity, readingInventory = false, retryInventory = false, optionsKey;
    let totalCalls = 0, events = null, live = false, lastFrame = 0, nextConnect = 0, streamUpdates = 0, readingCounts = false;

    function showFeed(text, kind) {
      if (feed.textContent !== text) feed.textContent = text;
      feed.dataset.state = kind;
    }

    function showLoad(targets) {
      const known = Boolean(state.overview);
      const active = targets.reduce((n, row) => n + row.active_requests - (row.calibration_requests || 0), 0);
      const busy = targets.filter(row => row.active_requests > 0).length;
      const calibrating = targets.reduce((n, row) => n + (row.calibration_requests || 0), 0);
      totalCalls = targets.reduce((n, row) => n + row.routed_requests, 0);
      const last = targets.reduce((latest, row) => row.last_routed_at && (!latest ||
        Date.parse(row.last_routed_at) > Date.parse(latest.last_routed_at)) ? row : latest, null);
      $('balance-active-label').textContent = known && !state.overview.other_activity ? 'Occupied slots' : 'In-flight calls';
      $('balance-active').textContent = known ? format(active) : '—';
      $('balance-busy').textContent = known ? format(busy) : '—';
      $('balance-calibration').hidden = !calibrating;
      $('balance-calibration').textContent = calibrating ? '+ ' + format(calibrating) + ' calibrating' : '';
      $('balance-total').textContent = known ? format(totalCalls) : '—';
      $('balance-latest').textContent = last ? last.model : known && !totalCalls ? 'No calls yet' : '—';
      $('balance-last-endpoint').textContent = last ? last.endpoint + ' · ' + date(last.last_routed_at) : '';
    }

    function update() {
      const byEndpoint = new Map();
      rows = [];
      function add(model, endpoint, counters) {
        const row = {model, endpoint, counters, services: new Map(), labels: []};
        rows.push(row);
        if (endpoint) {
          if (!byEndpoint.has(endpoint)) byEndpoint.set(endpoint, []);
          byEndpoint.get(endpoint).push(row);
        }
        return row;
      }
      const targets = [...(state.overview?.models || []), ...(state.overview?.other_activity || [])];
      showLoad(targets);
      for (const model of targets) {
        const row = add(model.model, model.endpoint, model);
        for (const route of model.categories) {
          if (!row.services.has(route.service)) row.services.set(route.service, {routes: []});
          row.services.get(route.service).routes.push(route);
        }
      }
      for (const service of services) {
        const endpoints = service.snapshot?.endpoints || [];
        let listings = 0, lastSeen = 0;
        const issues = [];
        for (const endpoint of endpoints) {
          const modelKey = endpoint.provider === 'ollama' ? speechModelKey : folded;
          const endpointRows = byEndpoint.get(endpoint.url) || [];
          const known = new Map(endpointRows.map(row => [modelKey(row.model), row]));
          const available = Array.isArray(endpoint.inventory);
          const advertised = new Map((endpoint.inventory ?? endpoint.lastInventory ?? []).map(name => [modelKey(name), name]));
          const inventoryLabel = available && !service.failed ? 'Listed' : 'Last seen';
          for (const row of endpointRows) {
            const entry = row.services.get(service.id);
            if (!entry) continue;
            if (advertised.has(modelKey(row.model))) entry.inventory = inventoryLabel;
            else entry.inventory = service.failed ? 'Last check failed' : available ? 'Missing' : 'Unavailable';
          }
          if (available && !service.failed) listings += advertised.size;
          else lastSeen += advertised.size;
          if (!available) issues.push(endpoint.url + ' — inventory unavailable');
          else if (!advertised.size) issues.push(endpoint.url + ' — no models advertised');
          for (const [key, name] of advertised) {
            const row = known.get(key) || add(name, endpoint.url, null);
            const entry = row.services.get(service.id) || {routes: []};
            entry.inventory = inventoryLabel;
            row.services.set(service.id, entry);
          }
        }
        const info = $('overview-' + service.id);
        let summary = 'Checking endpoints…';
        if (service.snapshot) {
          const assigned = rows.filter(row => row.endpoint && row.services.get(service.id)?.routes.length).length;
          summary = endpoints.length ? endpoints.length + (endpoints.length === 1 ? ' endpoint' : ' endpoints') +
            ' · ' + listings + ' listed' + (lastSeen ? ' · ' + lastSeen + ' last seen' : '') +
            (state.overview ? ' · ' + assigned + ' assigned' : '')
            : service.id === 'stt' && service.snapshot.legacy ? 'Built-in transcription' : 'No endpoints configured';
        }
        if (service.failed) summary = service.snapshot ? summary + ' · Refresh failed' : 'Inventory unavailable. Use Refresh to retry.';
        info.replaceChildren(document.createTextNode(summary));
        for (const issue of issues) info.append(node('small', issue));
      }
      for (const row of rows) {
        for (const service of services) {
          const {id, label} = service;
          const entry = row.services.get(id);
          if (!entry) continue;
          const unknown = state.errors.length ? 'Routing unavailable' : 'Checking routes…';
          const unused = id === 'chat' ? 'Unassigned' : 'Off';
          const routes = entry.routes.length ? entry.routes : [{selector: state.overview ? unused : unknown}];
          for (const route of routes) {
            const selector = {on: 'On', off: 'Off'}[route.selector] || route.selector;
            const name = label + ' · ' + selector;
            row.labels.push({name, text: route.ranking == null ? name : name + ' · rank ' + format(route.ranking)});
          }
          entry.inventory ||= !row.endpoint ? 'No endpoint' : (service.snapshot || service.failed) ? 'Unavailable' : 'Checking…';
        }
        if (!row.labels.length) row.labels.push({name: 'No current route', text: 'No current route'});
      }
      const categories = [...new Set(rows.flatMap(row => row.labels.map(label => label.name)))].sort();
      const key = JSON.stringify(categories);
      if (key !== optionsKey) {
        const selected = category.value;
        category.replaceChildren(node('option', 'All routes', {value: ''}), ...categories.map(value => node('option', value, {value})));
        category.value = categories.includes(selected) ? selected : '';
        optionsKey = key;
      }
      const table = $('overview-table').querySelector('table');
      const counts = rows.some(row => row.endpoint && row.counters);
      const calibration = rows.some(row => finite(row.counters?.ttft_seconds) || finite(row.counters?.tokens_per_second));
      table.classList.toggle('with-counts', counts);
      table.classList.toggle('with-calibration', calibration);
      $('overview-counter-note').textContent = counts ? 'Traffic share is the percentage of all client calls routed by this Brain process since startup. Calibration is shown separately.'
        : state.overview ? 'Assign a model to an endpoint to see its request counts here.' : '';
      $('overview-calibration-note').hidden = !calibration;
      render();
    }

    function render() {
      const query = search.value.trim().toLowerCase();
      const filtered = rows.filter(row => (!category.value || row.labels.some(label => label.name === category.value)) &&
        (!activity.value || (activity.value === 'active' ? row.counters?.active_requests : row.counters?.routed_requests) > 0) &&
        [row.model, row.endpoint || ''].some(value => folded(value).includes(query)));
      function sortValue(row) {
        if (order.value === 'model') return 0;
        if (order.value === 'last_routed_at') return Date.parse(row.counters?.last_routed_at) || 0;
        return row.counters?.[order.value] ?? -1;
      }
      filtered.sort((a, b) => sortValue(b) - sortValue(a) ||
        (order.value === 'active_requests' ? (b.counters?.routed_requests || 0) - (a.counters?.routed_requests || 0) : 0) ||
        a.model.localeCompare(b.model) || (a.endpoint || '').localeCompare(b.endpoint || ''));
      page = Math.min(page, Math.max(0, Math.ceil(filtered.length / pageSize) - 1));
      const start = page * pageSize, visible = filtered.slice(start, start + pageSize);
      $('overview-rows').replaceChildren(...visible.map(row => {
        const line = node('tr'), model = node('th', row.model, {scope: 'row'}), routes = node('td'), inventory = node('td');
        model.append(node('small', row.endpoint || 'No assigned endpoint'));
        for (const label of row.labels) routes.append(node('span', label.text));
        const checks = services.filter(({id}) => row.services.has(id));
        const statuses = new Set(checks.map(({id}) => row.services.get(id).inventory));
        if (!checks.length) inventory.textContent = '—';
        else if (statuses.size === 1) inventory.textContent = [...statuses][0];
        else for (const {id, label} of checks) inventory.append(node('span', label + ' · ' + row.services.get(id).inventory));
        const c = row.endpoint && row.counters;
        const active = node('td', c ? 'Idle' : '—'), share = node('td', '—');
        if (c) {
          const clientCalls = c.active_requests - (c.calibration_requests || 0);
          if (c.active_requests) {
            line.dataset.active = '';
            active.textContent = clientCalls ? format(clientCalls) + ' active' : '';
            if (c.calibration_requests) active.append(node('span', format(c.calibration_requests) + ' calibrating'));
          }
          if (c.endpoint_active_requests > 0) active.append(node('small', format(c.endpoint_active_requests) + ' on endpoint'));
          if (totalCalls) {
            const pct = format(100 * c.routed_requests / totalCalls) + '%';
            share.textContent = pct;
            share.append(node('meter', pct, {min: '0', max: totalCalls, value: c.routed_requests, 'aria-label': 'Share of routed calls'}));
          }
        }
        const last = node('td', '—');
        if (c?.last_routed_at) {
          const when = new Date(c.last_routed_at);
          last.replaceChildren(node('time', when.toLocaleTimeString(), {datetime: c.last_routed_at, title: date(c.last_routed_at)}));
          last.append(node('small', when.toLocaleDateString()));
        }
        line.append(model, active, node('td', format(c?.routed_requests)), share, last, routes, inventory,
          node('td', c?.ttft_seconds?.toFixed(3) ?? '—'), node('td', format(c?.tokens_per_second)));
        return line;
      }));
      const pending = services.some(s => !s.snapshot && !s.failed);
      const incomplete = services.some(s => s.failed || s.snapshot?.endpoints.some(e => !Array.isArray(e.inventory)));
      let summary;
      if (visible.length) summary = filtered.length > pageSize ? (start + 1) + '–' + (start + visible.length) + ' of ' + filtered.length + ' entries'
        : filtered.length + (filtered.length === 1 ? ' model entry' : ' model entries');
      else if (activity.value === 'active' && !category.value && !query && state.overview) summary = 'No models are in use right now.';
      else if (rows.length) summary = 'No models match these filters.';
      else if (pending || (!state.overview && !state.errors.length)) summary = 'Reading model inventory and request counts…';
      else if (!state.overview || incomplete) summary = 'No models to display from the available data. Check the endpoint status above.';
      else summary = 'No models listed. Connect a provider or add a model route on a configuration page above.';
      const count = $('overview-count');
      if (count.textContent !== summary) count.textContent = summary;
      const updated = $('overview-updated');
      updated.dateTime = state.overview?.checked_at || '';
      updated.textContent = updated.dateTime ? 'Counts as of ' + new Date(updated.dateTime).toLocaleTimeString() : '';
      if (state.errors.length) updated.textContent += updated.dateTime ? ' · Refresh failed' : 'Request counts unavailable';
      $('overview-table').hidden = !visible.length;
      $('overview-note').hidden = !visible.length;
      $('overview-clear').hidden = !query && !category.value && !activity.value;
      $('overview-prev').disabled = page === 0;
      $('overview-next').disabled = start + pageSize >= filtered.length;
      $('overview-pages').hidden = filtered.length <= pageSize;
    }
    function resetPage() { page = 0; render(); }
    search.addEventListener('input', resetPage);
    category.addEventListener('change', resetPage);
    activity.addEventListener('change', resetPage);
    order.addEventListener('change', resetPage);
    $('overview-clear').addEventListener('click', () => { search.value = ''; category.value = ''; activity.value = ''; resetPage(); search.focus(); });
    $('overview-prev').addEventListener('click', () => { page--; render(); });
    $('overview-next').addEventListener('click', () => { page++; render(); });
    async function refreshInventory(force) {
      if (readingInventory) { retryInventory ||= force; return; }
      if (!force && performance.now() - lastRead < 30000) return;
      readingInventory = true;
      try {
        await Promise.all(services.map(async service => {
          try {
            const snapshot = await api(service.path);
            const previous = new Map(service.snapshot?.endpoints.map(e => [e.url, e]));
            for (const endpoint of snapshot.endpoints) {
              const prior = previous.get(endpoint.url);
              if (endpoint.inventory == null && prior?.provider === endpoint.provider) {
                endpoint.lastInventory = prior.inventory ?? prior.lastInventory;
              }
            }
            service.snapshot = snapshot;
            service.failed = false;
          } catch { service.failed = true; }
          update();
        }));
      } finally {
        lastRead = performance.now();
        readingInventory = false;
        if (retryInventory) {
          retryInventory = false;
          if (!document.hidden) refreshInventory(true);
        }
      }
    }
    function accept(snapshot) {
      state.overview = snapshot;
      state.errors = [];
      status('');
      update();
    }
    function connect() {
      const source = new EventSource(root + '/monitoring/models/events');
      events = source;
      source.onmessage = event => {
        if (source !== events) return;
        const snapshot = JSON.parse(event.data);
        streamUpdates++;
        lastFrame = performance.now();
        live = true;
        showFeed('Live', 'success');
        accept(snapshot);
      };
      source.onerror = () => {
        if (source !== events) return;
        live = false;
        if (source.readyState === EventSource.CLOSED) {
          events = null;
          nextConnect = performance.now() + 30000;
        }
        showFeed('Reconnecting…', 'busy');
        if (!document.hidden) schedule(0);
      };
    }
    parts.refreshOverview = async force => {
      if (document.hidden) return;
      refreshInventory(force);
      // Idle streams send a snapshot every 15 seconds. Recover if an intermediary silently stalls.
      if (live && performance.now() - lastFrame > 25000) {
        parts.closeOverview();
        showFeed('Reconnecting…', 'busy');
      }
      if (!events && window.EventSource && (force || performance.now() >= nextConnect)) connect();
      // Poll when a proxy or an older server cannot deliver events. A push supersedes any older HTTP read.
      if ((!live || force) && !readingCounts) {
        readingCounts = true;
        $('refresh').disabled = true;
        const before = streamUpdates;
        try {
          const snapshot = await api('/monitoring/models');
          if (streamUpdates === before) {
            if (!live) showFeed('Polling · every 2 s', 'neutral');
            accept(snapshot);
          }
        } catch {
          if (!live && streamUpdates === before) {
            state.errors = ['Request counts unavailable'];
            showFeed('Updates interrupted', 'error');
            update();
          }
        } finally {
          readingCounts = false;
          $('refresh').disabled = false;
        }
      }
      schedule(live ? 5000 : 2000);
    };
    parts.closeOverview = () => {
      events?.close();
      events = null;
      live = false;
      nextConnect = 0;
    };
    update();
  }
  function draw() {
    if (state.view === 'chat-requests') { drawChatRequests(); return; }
    $('service-summary').hidden = !state.service && !state.calibration;
    $('service-state').textContent = state.service ? state.service.ready ? 'Service ready' : 'Service not ready' : 'Service status unknown';
    $('service-state').setAttribute('data-state', state.service ? state.service.ready ? 'success' : 'error' : 'neutral');
    $('endpoint-count').textContent = state.calibration ? state.calibration.endpoints.length + ' configured endpoint' + (state.calibration.endpoints.length === 1 ? '' : 's') : '';
    if (state.view === 'models') {
      $('inventory-checked').textContent = state.fleet ? 'Last checked ' + date(state.fleet.checked_at) : '';
      drawRun();
      drawModels();
    }
    else if (state.view === 'monitoring') drawMonitoring();
    else if (state.view === 'connections') drawConnections();
    else if (audioMonitors[state.view]) drawAudioMonitor(audioMonitors[state.view]);

  }
  function select(label, values, selected, change, parent) {
    const wrapper = node('label', label), input = node('select');
    for (const [value, text] of values) input.append(node('option', text, {value}));
    input.value = selected;
    input.addEventListener('change', () => change(input.value));
    wrapper.append(input);
    parent.append(wrapper);
    return input;
  }
  function closeMenus() {
    for (const menu of menuGroups) menu.open = false;
  }
  function mount() {
    if (state.view === 'model-overview') { mountOverview(); return; }
    if (state.view === 'chat-requests') { mountChatLog(); return; }
    if (state.view === 'swagger') {
      const frame = $('swagger-frame');
      const closeOnFrameClick = () => frame.contentDocument?.addEventListener('click', closeMenus);
      frame.addEventListener('load', closeOnFrameClick);
      closeOnFrameClick();
      return;
    }
    if (state.view.endsWith('-configuration')) {
      mountConfiguration({panel: $('panel'), root, node, api, view: state.view});
      return;
    }
    if (state.view === 'chat') {
      chatView = mountChat({panel: $('panel'), sidebar: $('context-panel'), root, node, select, table});
    } else if (state.view === 'speech') {
      speechView = mountSpeech({panel: $('panel'), sidebar: $('context-panel'), root, node});
    } else if (state.view === 'tts') {
      ttsView = mountTTS({panel: $('panel'), sidebar: $('context-panel'), root, node, table});
    } else if (state.view === 'models') {
      const controls = node('section', undefined, {'data-ui': 'calibration-controls', 'aria-label': 'Calibration controls'});
      controls.append(node('h3', 'Endpoint calibration'));
      parts.run = node('div', undefined, {'aria-live': 'polite'});
      const controlsDetail = node('details');
      controlsDetail.open = state.controlsOpen;
      controlsDetail.addEventListener('toggle', () => { state.controlsOpen = controlsDetail.open; });
      controlsDetail.append(node('summary', 'Calibration controls'));
      const toolbar = node('div', undefined, {'data-ui': 'calibration-toolbar'});
      parts.scope = select('Scope', [['configured', 'Configured chat / speech'], ['all', 'All advertised models']], state.scope,
        value => { state.scope = value; }, toolbar);
      parts.start = button('Start calibration', () => mutate('POST', {scope: state.scope}), toolbar);
      parts.start.setAttribute('data-primary', '');
      parts.stop = button('Cancel run', () => mutate('DELETE'), toolbar);
      controlsDetail.append(toolbar, node('p', 'Starting replaces previous measurements and makes inference calls to configured providers; charges may apply.'));
      controls.append(parts.run, controlsDetail);
      const filters = $('model-filters');
      filters.addEventListener('submit', event => event.preventDefault());
      filters.addEventListener('input', event => {
        if (event.target.name !== 'sort') state.limits.clear();
        drawModels();
      });
      parts.models = node('div', undefined, {id: 'endpoints'});
      $('panel').append(parts.models, controls);
    } else {
      parts.content = node('div');
      $('panel').append(parts.content);
      if (state.view === 'monitoring') mountMonitoring();
    }
    draw();
  }

  for (const menu of menuGroups) {
    const options = node('optgroup', undefined, {label: menu.querySelector('summary').textContent});
    for (const link of menu.querySelectorAll('a')) {
      options.append(node('option', link.textContent, {value: link.getAttribute('href')}));
    }
    pageSelect.append(options);
    menu.addEventListener('toggle', () => {
      if (menu.open) for (const other of menuGroups) if (other !== menu) other.open = false;
    });
  }
  pageChooser.addEventListener('submit', event => {
    event.preventDefault();
    location.assign(pageSelect.value);
  });
  pageChooser.hidden = false;
  navigation.setAttribute('data-chooser-ready', '');
  const currentLink = navigation.querySelector('[aria-current="page"]');
  pageSelect.value = currentLink.getAttribute('href');
  currentLink.closest('[data-navigation-group]')?.setAttribute('data-current', '');
  document.addEventListener('click', event => {
    if (!navigation.contains(event.target) || event.target.closest('a')) closeMenus();
  });
  document.addEventListener('keydown', event => {
    if (event.key === 'Escape') for (const menu of menuGroups) if (menu.open) {
      menu.open = false; menu.querySelector('summary').focus(); event.preventDefault();
    }
  });
  $('skip-navigation').addEventListener('click', event => {
    event.preventDefault(); $('panel').focus();
  });
  if (state.view === 'index') {
    const base = new URL('.', location.href).href.replace(/\/$/, '');
    for (const address of document.querySelectorAll('[data-service-path]')) {
      address.textContent = base + address.dataset.servicePath;
    }
    return;
  }
  const contextDetails = $('context-details');
  if (contextDetails) {
    const sizeSidebar = () => { contextDetails.open = !compactNavigation.matches; };
    sizeSidebar();
    compactNavigation.addEventListener('change', sizeSidebar);
  }
  $('refresh').addEventListener('click', () => refresh(true));
  window.addEventListener('pagehide', () => {
    clearTimeout(state.timer);
    parts.closeOverview?.();
    chatView?.dispose();
    speechView?.dispose();
    ttsView?.dispose();
    if (chatView || speechView || ttsView) $('panel').replaceChildren();
  });
  window.addEventListener('pageshow', event => {
    // Back/forward cache can restore a document whose service controls were disposed.
    if (event.persisted && (chatView || speechView || ttsView)) location.reload();
    if (event.persisted && parts.refreshOverview) parts.refreshOverview(true);
  });
  document.addEventListener('keydown', event => {
    if (event.defaultPrevented || event.isComposing || event.key !== 'Enter' || !(event.ctrlKey || event.metaKey)) return;
    const form = event.target.closest('form') || ($('context-panel')?.contains(event.target) ? $('panel').querySelector('form') : null);
    if (form && $('panel').contains(form) && !form.querySelector('button[type="submit"]:disabled')) {
      event.preventDefault(); form.requestSubmit();
    }
  });
  document.addEventListener('visibilitychange', () => {
    if (document.hidden) {
      clearTimeout(state.timer);
      parts.closeOverview?.();
    } else refresh();
  });
  mount();
  refresh();
})();
