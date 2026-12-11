import {$, date, format, node, stats, table, readinessTable} from './common.js';
import {createDashboard} from './dashboard.js';

export function mountServiceMonitor({view}) {
  const state = {};
  const content = node('div');
  $('panel').append(content);
  function audioThroughput(service) {
    const models = state.performance?.[service];
    if (!models) return node('p', 'Audio throughput unavailable.');
    return table(['Model', 'Audio seconds / processing second', 'Samples', 'Last measured'],
      Object.entries(models).map(([name, metric]) => [name, format(metric.value), metric.samples,
        date(metric.updated_at)]));
  }
  function drawConnections() {
    content.replaceChildren(node('p', 'Shared chat and calibration reservations, including requests waiting for headers. Counts are local to this process; idle sockets and discovery are excluded.'));
    const providers = state.performance?.chat;
    if (providers?.length) {
      content.append(table(['Endpoint', 'Model groups', 'Reservations', 'Output tokens/s', 'Rate samples', 'First token (ms)', 'TTFT samples', 'Last measured'],
        [...providers].sort((a, b) => a.active_requests - b.active_requests
          || (b.tokens_per_second.value ?? 0) - (a.tokens_per_second.value ?? 0)
          || (a.ttft_seconds.value ?? Infinity) - (b.ttft_seconds.value ?? Infinity)).map(p => [p.endpoint, p.groups.join(', ') || '—', p.active_requests,
          format(p.tokens_per_second.value), p.tokens_per_second.samples,
          p.ttft_seconds.value == null ? '—' : format(1000 * p.ttft_seconds.value), p.ttft_seconds.samples,
          date([p.tokens_per_second.updated_at, p.ttft_seconds.updated_at].filter(Boolean).sort().at(-1))])));
      content.append(node('p', 'Each successful measurement contributes 10% to the running average. First-token time is measured on streamed replies.'));
    } else content.append(node('p', providers ? 'No providers configured.' : 'Waiting for provider measurements.'));
    if (!state.connections) { content.append(node('p', 'Connection data unavailable.')); return; }
    content.append(stats([['Total active requests', format(state.connections.active_connections)]], 'Connection summary'));
    if (!state.connections.endpoints.length) content.append(node('p', 'No endpoints configured.'));
    for (const endpoint of state.connections.endpoints) {
      const section = node('section', undefined, {'data-ui': 'endpoint'}), header = node('header');
      header.append(node('h3', endpoint.url), node('span', endpoint.active_connections + ' active', {'data-ui': 'badge'}));
      section.append(header, Object.keys(endpoint.models).length ? table(['Model', 'Active requests'], Object.entries(endpoint.models))
        : node('p', 'No active requests.'));
      content.append(section);
    }
  }
  if (view === 'connections') {
    drawConnections();
    return createDashboard(state, () => [['connections', '/chat/connections'], ['performance', '/monitoring/performance']], drawConnections, {clearOnError: ['connections', 'performance']});
  }
  if (view === 'stt-monitoring') {
    return createDashboard(state, () => [['inventory', '/monitoring/stt'], ['performance', '/monitoring/performance']], () => {
      const current = state.inventory;
      if (!current) { content.replaceChildren(node('p', 'Transcription status unavailable.')); return; }
      content.replaceChildren(stats([['Readiness', current.readiness.status], ['Worker', current.busy ? 'Transcribing' : 'Idle'],
        ['Request slots in use', current.admitted + ' / ' + current.capacity], ['Resident models', current.loaded.length]], 'Local transcription'), readinessTable(current.readiness), node('h2', 'Transcription throughput'), audioThroughput('stt'));
    }, {clearOnError: ['inventory', 'performance']});
  }
  return createDashboard(state, () => [['inventory', '/monitoring/tts'], ['performance', '/monitoring/performance']], () => {
    const current = state.inventory;
    if (!current) { content.replaceChildren(node('p', 'Speech synthesis status unavailable.')); return; }
    content.replaceChildren(stats([['Readiness', current.readiness.status],
      ['Worker', current.busy ? 'Generating speech' : 'Idle'], ['Default model', current.default_model],
      ['Default readiness', current.readiness.selectors['tts-1']]], 'Local synthesis'), readinessTable(current.readiness), node('h2', 'Synthesis throughput'), audioThroughput('tts'));
  }, {clearOnError: ['inventory', 'performance']});
}
