import {$, api, date, finite, folded, format, node, ollamaModelKey, status} from './common.js';

export function mountOverview({root}) {
  let routing = null, countsFailed = false, visible = false, timer;
  function schedule(delay) {
    clearTimeout(timer);
    if (visible && !document.hidden) timer = setTimeout(refresh, delay);
  }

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
    const known = Boolean(routing);
    const active = targets.reduce((n, row) => n + row.active_requests - (row.calibration_requests || 0), 0);
    const busy = targets.filter(row => row.active_requests > 0).length;
    const calibrating = targets.reduce((n, row) => n + (row.calibration_requests || 0), 0);
    totalCalls = targets.reduce((n, row) => n + row.routed_requests, 0);
    const last = targets.reduce((latest, row) => row.last_routed_at && (!latest ||
      Date.parse(row.last_routed_at) > Date.parse(latest.last_routed_at)) ? row : latest, null);
    $('balance-active-label').textContent = known && !routing.other_activity ? 'Occupied slots' : 'In-flight calls';
    $('balance-active').textContent = known ? format(active) : '—';
    $('balance-busy').textContent = known ? format(busy) : '—';
    $('balance-calibration').hidden = !calibrating;
    $('balance-calibration').textContent = calibrating ? '+ ' + format(calibrating) + ' calibrating' : '';
    $('balance-total').textContent = known ? format(totalCalls) : '—';
    $('balance-latest').textContent = last ? last.model : known && !totalCalls ? 'No calls yet' : '—';
    $('balance-last-endpoint').textContent = last ? last.endpoint + ' · ' + date(last.last_routed_at) : '';
  }

  function labelForService(report) {
    const selectors = Object.entries(report.selectors).map(([id, value]) => id + ' ' + value);
    return [report.status, ...selectors].join(' · ');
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
    const targets = [...(routing?.models || []), ...(routing?.other_activity || [])];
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
        const modelKey = endpoint.provider === 'ollama' ? ollamaModelKey : folded;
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
      let summary = service.id === 'stt' ? 'Checking transcription models…' : 'Checking endpoints…';
      if (service.snapshot) {
        const assigned = rows.filter(row => row.endpoint && row.services.get(service.id)?.routes.length).length;
        summary = endpoints.length ? endpoints.length + (endpoints.length === 1 ? ' endpoint' : ' endpoints') +
          ' · ' + listings + ' listed' + (lastSeen ? ' · ' + lastSeen + ' last seen' : '') +
          (routing ? ' · ' + assigned + ' assigned' : '')
          : service.id === 'stt' ? service.snapshot.loaded.length + ' transcription models loaded' : 'No endpoints configured';
      }
      if (service.id === 'tts' && service.snapshot) summary = service.snapshot.enabled
        ? 'Default model · ' + service.snapshot.default_model : 'Synthesis disabled';
      const report = service.snapshot?.readiness;
      if (report) {
        summary = labelForService(report);
        for (const model of report.models) {
          const key = model.endpoint ? byEndpoint.get(model.endpoint) : rows;
          const row = key?.find(r => r.model === model.id && r.endpoint === model.endpoint && r.services.has(service.id))
            || add(model.id, model.endpoint, null);
          const entry = row.services.get(service.id) || {routes: []};
          if (!model.endpoint && service.id !== 'chat') {
            row.local = true;
            entry.routes = [{selector: model.id === report.default_model ? 'Default' : model.configured ? 'Configured' : 'Unassigned'}];
          }
          entry.inventory = (service.failed ? 'Last check · ' : '') + model.status + ' · ' + model.detail;
          row.services.set(service.id, entry);
        }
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
        const unknown = countsFailed ? 'Routing unavailable' : 'Checking routes…';
        const unused = id === 'chat' ? 'Unassigned' : 'Off';
        const routes = entry.routes.length ? entry.routes : [{selector: routing ? unused : unknown}];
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
      : routing ? 'Assign a model to an endpoint to see its request counts here.' : '';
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
      model.append(node('small', row.endpoint || (row.local ? 'Local' : 'No assigned endpoint')));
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
    const incomplete = services.some(s => s.failed || s.snapshot?.endpoints?.some(e => !Array.isArray(e.inventory)));
    let summary;
    if (visible.length) summary = filtered.length > pageSize ? (start + 1) + '–' + (start + visible.length) + ' of ' + filtered.length + ' entries'
      : filtered.length + (filtered.length === 1 ? ' model entry' : ' model entries');
    else if (activity.value === 'active' && !category.value && !query && routing) summary = 'No models are in use right now.';
    else if (rows.length) summary = 'No models match these filters.';
    else if (pending || (!routing && !countsFailed)) summary = 'Reading model inventory and request counts…';
    else if (!routing || incomplete) summary = 'No models to display from the available data. Check the endpoint status above.';
    else summary = 'No models listed. Connect a provider or add a model route on a configuration page above.';
    const count = $('overview-count');
    if (count.textContent !== summary) count.textContent = summary;
    const updated = $('overview-updated');
    updated.dateTime = routing?.checked_at || '';
    updated.textContent = updated.dateTime ? 'Counts as of ' + new Date(updated.dateTime).toLocaleTimeString() : '';
    if (countsFailed) updated.textContent += updated.dateTime ? ' · Refresh failed' : 'Request counts unavailable';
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
          const previous = new Map(service.snapshot?.endpoints?.map(e => [e.url, e]));
          for (const endpoint of snapshot.endpoints || []) {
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
        if (visible && !document.hidden) refreshInventory(true);
      }
    }
  }
  function accept(value) {
    routing = value;
    countsFailed = false;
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
  async function refresh(force = false) {
    if (!visible || document.hidden) return;
    refreshInventory(force);
    // Idle streams send a snapshot every 15 seconds. Recover if an intermediary silently stalls.
    if (live && performance.now() - lastFrame > 25000) {
      closeStream();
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
          countsFailed = true;
          showFeed('Updates interrupted', 'error');
          update();
        }
      } finally {
        readingCounts = false;
        $('refresh').disabled = false;
      }
    }
    schedule(live ? 5000 : 2000);
  }
  function closeStream() {
    events?.close();
    events = null;
    live = false;
    nextConnect = 0;
  }
  update();
  return {
    refresh(force) { visible = true; return refresh(force); },
    pause() { visible = false; clearTimeout(timer); closeStream(); },
  };
}
