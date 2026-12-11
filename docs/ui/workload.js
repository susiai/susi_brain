import {$, date, format, node} from './common.js';
import {createDashboard} from './dashboard.js';
import {trafficChart, trafficLegend} from './traffic-chart.js';

const areas = [
  ['chat', 'Chat', 'Completions and streamed replies', 'chat.html'],
  ['transcription', 'Speech to text', 'Audio transcription', 'speech.html'],
  ['synthesis', 'Text to speech', 'WAV output and Realtime session grants', 'tts.html'],
  ['files', 'File storage', 'Uploads, downloads, directory listings and deletion', '/docs#/Services/compute__file_get_0'],
  ['search', 'File search', 'Full-word search across JSON Lines documents', '/docs#/Services/compute__search_0'],
  ['models', 'Models & connections', 'Public model catalogue and connection counts', 'model-overview.html'],
  ['calibration', 'Calibration', 'Start, inspect and cancel provider checks', 'models.html'],
  ['configuration', 'Configuration', 'Routing and endpoint settings for chat and speech', 'chat-configuration.html'],
  ['monitoring', 'Monitoring', 'Request history, model inventory and routing events', 'monitoring.html'],
  ['system', 'System', 'Health checks, capabilities and host metrics', '/system/status.json'],
  ['interface', 'Web interface', 'Operator pages, API documentation and assets', 'index.html'],
  ['other', 'Other API traffic', 'Other requests under /api and /v1', 'monitoring.html'],
];

const modes = {managed: 'Managed routing', legacy: 'Legacy routing',
  local: 'Local inference', disabled: 'Routing disabled'};
const buckets = {minute: 30, ten_minutes: 36, hour: 24};
const columns = ['active', 'finished', 'failed'];

export function mountWorkload({root}) {
  const state = {};
  const rows = new Map(), resources = new Map();
  for (const [id, label, description, path] of areas) {
    const row = node('tr'), heading = node('th', undefined, {scope: 'row'});
    const detail = node('small', description);
    heading.append(node('a', label, {href: path.startsWith('/') ? root + path : path}), detail);
    const cells = columns.map(() => node('td', '—'));
    row.append(heading, ...cells);
    $('work-areas').append(row);
    rows.set(id, {row, detail, description, cells});
  }
  for (const [key, label] of [['cpu_percent', 'CPU'], ['memory_percent', 'Memory'], ['disk_percent', 'Disk']]) {
    const block = node('div'), value = node('strong', '—');
    const meter = node('meter', undefined, {min: '0', max: '100', 'aria-label': label});
    meter.hidden = true;
    block.append(node('span', label), value, meter);
    $('work-resources').append(block);
    resources.set(key, {value, meter});
  }
  $('work-legend').append(trafficLegend());

  const windowSelect = $('work-window');
  const poll = createDashboard(state, () => [
    ['workload', '/monitoring/workload'],
    ['history', '/monitoring/histogram?exclude_monitoring=true&interval=' + windowSelect.value +
      '&buckets=' + buckets[windowSelect.value]],
  ], draw, {clearOnError: ['workload', 'history']});
  windowSelect.addEventListener('change', () => {
    poll.invalidate();
    $('work-chart').replaceChildren();
    $('work-traffic-summary').textContent = 'Loading request history…';
    poll.read();
  });

  function draw() {
    const {workload, history} = state;
    $('work-active').textContent = format(workload && Object.values(workload.areas).reduce((n, area) => n + area.active, 0));
    $('work-sockets').textContent = format(workload?.open_realtime_sessions);
    $('work-models').textContent = format(workload?.model_reservations);
    $('work-calibration').textContent = workload?.calibration_phase || '—';
    $('work-start').textContent = workload ? 'Since ' + date(workload.process_started_at) : 'Workload unavailable';
    for (const [id, {row, detail, description, cells}] of rows) {
      const area = workload?.areas[id];
      row.toggleAttribute('data-busy', Boolean(area?.active));
      cells.forEach((cell, index) => { cell.textContent = format(area?.[columns[index]]); });
      const mode = workload?.[id + '_mode'];
      detail.textContent = mode ? description + ' · ' + modes[mode] : description;
    }
    for (const [key, {meter, value}] of resources) {
      const percent = workload?.host?.[key];
      value.textContent = format(percent, '%');
      meter.hidden = !Number.isFinite(percent);
      if (!meter.hidden) meter.value = percent;
    }
    $('work-updated').textContent = workload?.host ? 'Updated ' + date(workload.generated_at) : 'Host measurements unavailable';
    const chart = $('work-chart');
    chart.replaceChildren();
    $('work-traffic-summary').textContent = history
      ? format(history.totals.requests) + ' finished · ' + format(history.totals.errors) + ' failed · ' +
        format(history.totals.cancelled) + ' cancelled'
      : 'Request history unavailable';
    if (history) chart.append(trafficChart(history, chart.clientWidth));
  }
  return poll;
}
