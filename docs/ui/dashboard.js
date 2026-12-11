import {$, api, status} from './common.js';

export const serviceReads = [
  ['calibration', '/calibration'], ['connections', '/chat/connections'], ['service', '/status'],
];

export function showServiceSummary({service, calibration}) {
  $('service-summary').hidden = !service && !calibration;
  $('service-state').textContent = service ? service.ready ? 'HTTP process ready' : 'HTTP process not ready' : 'Process status unknown';
  $('service-state').setAttribute('data-state', service ? service.ready ? 'success' : 'error' : 'neutral');
  $('endpoint-count').textContent = calibration ? calibration.endpoints.length + ' configured endpoint' +
    (calibration.endpoints.length === 1 ? '' : 's') : '';
}

// One read at a time. A filter change invalidates older replies and queues an immediate refresh.
export function createDashboard(state, requests, draw, {clearOnError = [], receive} = {}) {
  let active = false, pending = null, version = 0, timer;
  state.errors = [];
  function read() {
    if (!active || document.hidden || pending || state.mutating) return pending;
    clearTimeout(timer);
    $('refresh').disabled = true;
    const generation = version;
    const reads = requests();
    pending = Promise.allSettled(reads.map(([, path]) => api(path))).then(results => {
      if (generation !== version) return;
      state.errors = [];
      results.forEach((result, index) => {
        const [key] = reads[index];
        if (result.status === 'fulfilled') {
          if (receive) receive(key, result.value);
          else state[key] = result.value;
        } else {
          if (clearOnError.includes(key)) state[key] = null;
          const error = result.reason;
          state.errors.push(key + ': ' + (error.name === 'AbortError' ? 'request timed out' : error.message));
        }
      });
      draw();
      if (state.errors.length) status('Could not refresh Compute data. ' + state.errors.join('; '), 'error');
      else status('');
    }).catch(() => status('Could not display Compute data. Use Refresh to try again.', 'error')).finally(() => {
      pending = null;
      $('refresh').disabled = false;
      if (active && !document.hidden && !state.mutating) timer = setTimeout(read, generation === version ? 5000 : 0);
    });
    return pending;
  }
  return {
    read,
    get pending() { return pending; },
    invalidate() { version++; },
    refresh() { active = true; return read(); },
    pause() { active = false; clearTimeout(timer); },
  };
}
