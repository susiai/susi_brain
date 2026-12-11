import {$, api, button, date, finite, folded, format, node, select, ollamaModelKey, stats, status, table} from './common.js';
import {createDashboard, serviceReads, showServiceSummary} from './dashboard.js';

export function mountModels() {
  const state = {scope: 'configured', expanded: new Set(), limits: new Map()};
  const parts = {};
  const poll = createDashboard(state, () => [...serviceReads, ['fleet', '/monitoring/endpoints']], draw,
    {clearOnError: ['fleet']});

  async function mutate(method, body) {
    if (state.mutating) return;
    state.mutating = true;
    drawRun();
    let message, kind = 'success';
    try {
      // Finish older reads before applying a mutation's newer snapshot.
      await poll.pending;
      state.calibration = await api('/calibration', method, body);
      message = method === 'POST' ? 'Calibration started.' : 'Calibration cancelled; partial results retained.';
    } catch (error) {
      kind = 'error';
      message = error.name === 'AbortError' || error instanceof TypeError
        ? 'Request outcome uncertain. Check the refreshed run before starting again; the request was not retried.'
        : 'Calibration request failed: ' + error.message;
    } finally {
      state.mutating = false;
      await poll.read();
      drawRun();
      status(message + (state.errors.length ? ' Refresh failed; displayed data may be stale.' : ''), kind);
    }
  }

  function endpointConnections(endpoint) {
    return state.connections?.endpoints.find(value => value.id === endpoint.id);
  }
  function endpointModels(endpoint, live) {
    const items = new Map();
    const speechModels = (state.calibration.speech_models || []).filter(model =>
      !model.endpoints || model.endpoints.includes(endpoint.url));
    const speechKeys = new Set(speechModels.map(model => ollamaModelKey(model.name)));
    function item(name) {
      const speech = speechKeys.has(ollamaModelKey(name));
      const key = live?.provider === 'ollama' || speech ? ollamaModelKey(name) : folded(name);
      if (!items.has(key)) items.set(key, {name, groups: [], record: null, active: null});
      return items.get(key);
    }
    for (const [group, models] of Object.entries(state.calibration.model_groups)) {
      for (const model of models) {
        if (model.endpoints == null || model.endpoints.includes(endpoint.url)) item(model.name).groups.push({group, ranking: model.ranking});
      }
    }
    for (const model of speechModels) item(model.name).groups.push({group: 'speech'});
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

  const controls = node('section', undefined, {'data-ui': 'calibration-controls', 'aria-label': 'Calibration controls'});
  controls.append(node('h3', 'Endpoint calibration'));
  parts.run = node('div', undefined, {'aria-live': 'polite'});
  const controlsDetail = node('details');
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

  function draw() {
    showServiceSummary(state);
    $('inventory-checked').textContent = state.fleet ? 'Last checked ' + date(state.fleet.checked_at) : '';
    drawRun();
    drawModels();
  }
  draw();
  return poll;
}
