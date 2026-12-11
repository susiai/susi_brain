import {compareTranscriptionSpeed, transcriptionSpeedRank} from '../audio.js';
import {$, node, status} from './common.js';

export function transcriptionState(runtime, id) {
  const phase = runtime.progress[id];
  if (phase === 'loading') return 'Loading';
  if (phase === 'queued') return 'Queued';
  if (phase === 'staged') return 'Ready to publish';
  if (runtime.loaded.includes(id)) return 'Loaded';
  return Object.hasOwn(runtime.errors, id) ? 'Load failed' : '';
}

export function mountWhisper({root}) {
  const path = root + '/configuration/stt';
  $('stt-catalogue').textContent = 'GET ' + new URL(root + '/stt/models', location.href).href;
  const selection = $('whisper-selection'), install = $('whisper-install'), choices = $('stt-options');
  const rows = new Map(), controls = selection.querySelector('fieldset'), installer = install.querySelector('fieldset');
  let current, runtime, busy = false, pending, visible = true, timer, reading;

  function modelOperationActive() {
    return busy || Object.keys(runtime?.progress || {}).length > 0;
  }

  function draw() {
    const locked = modelOperationActive();
    controls.disabled = installer.disabled = !current || locked;
    $('refresh').disabled = locked;
    const readiness = new Map(runtime?.readiness?.models.map(model => [model.id, model]));
    for (const [id, {actions, state}] of rows) {
      const live = transcriptionState(runtime, id);
      let text = live || 'Not loaded';
      if (pending?.id === id && !runtime.progress[id]) text = pending.action === 'load' ? 'Loading' : 'Unloading';
      state.textContent = text;
      const model = readiness.get(id);
      if (model) state.append(node('small', model.status + ' · ' + model.detail));
      state.title = text === 'Load failed' ? runtime.errors[id] : '';
      state.dataset.state = pending?.id === id || runtime.progress[id] ? 'busy'
        : text === 'Load failed' ? 'error' : text === 'Loaded' ? 'success' : 'neutral';
      const saved = current.models.includes(id), loaded = runtime.loaded.includes(id);
      actions.load.hidden = loaded || !actions.available;
      actions.unload.hidden = !saved && !loaded;
      actions.load.disabled = actions.unload.disabled = locked;
    }
  }

  function show(value) {
    current = runtime = value;
    $('operator-label').hidden = !value.requires_key;
    const available = new Set([...value.presets, ...value.checkpoints, ...value.vosk_models,
      ...Object.values(value.engine_models).flat()]);
    const ordered = [...available].sort(compareTranscriptionSpeed);
    const groups = [
      ['Estimated macOS speed · fastest first', ordered.filter(id => transcriptionSpeedRank(id) >= 0)],
      ['Speed unknown', ordered.filter(id => transcriptionSpeedRank(id) < 0)],
      ['Missing weights', value.models.filter(id => !available.has(id))],
    ];
    rows.clear();
    choices.replaceChildren();
    for (const [title, ids] of groups) {
      if (!ids.length) continue;
      const group = node('table'), head = node('thead'), headings = node('tr'), body = node('tbody');
      for (const heading of ['Model', 'Status', 'Action']) {
        headings.append(node('th', heading, {scope: 'col'}));
      }
      head.append(headings);
      group.append(node('caption', title), head, body);
      for (const id of ids) {
        const row = node('tr'), state = node('td'), change = node('td');
        // Whisper uses bare IDs. Vosk and extension models include their engine prefix.
        const label = id.includes('/') ? id : 'Whisper · ' + id;
        const actions = {available: available.has(id)};
        for (const [operation, verb] of [['load', 'Load'], ['unload', 'Unload']]) {
          const button = node('button', verb, {type: 'button', 'aria-label': verb + ' ' + label});
          button.addEventListener('click', () => changeModel(id, operation));
          actions[operation] = button;
          change.append(button);
        }
        row.append(node('th', label, {scope: 'row'}), state, change);
        body.append(row);
        rows.set(id, {actions, state});
      }
      choices.append(group);
    }
    draw();
  }

  async function request(url, options) {
    const response = await fetch(url, {cache: 'no-store', credentials: 'same-origin', ...options});
    const result = await response.json();
    if (!response.ok) throw new Error(result.detail || 'HTTP ' + response.status);
    return result;
  }

  function stopPolling() {
    clearTimeout(timer);
    reading?.abort();
    reading = null;
  }

  function schedule(delay) {
    clearTimeout(timer);
    if (visible && current) timer = setTimeout(poll, delay);
  }

  async function poll() {
    if (!visible || reading) return;
    const controller = new AbortController();
    reading = controller;
    try {
      const signal = AbortSignal.any([controller.signal, AbortSignal.timeout(8000)]);
      const result = await request(root + '/monitoring/stt', {signal});
      if (controller.signal.aborted) return;
      if (!busy && (result.models.length !== current.models.length || result.models.some(id => !current.models.includes(id)))) {
        const updated = await request(path, {signal});
        if (controller.signal.aborted) return;
        show(updated);
      } else {
        runtime = result;
        draw();
      }
      $('stt-live-message').textContent = '';
    } catch (error) {
      if (!controller.signal.aborted) $('stt-live-message').textContent = 'Live status unavailable. Retrying…';
    } finally {
      if (reading === controller) {
        reading = null;
        schedule(pending || Object.keys(runtime.progress).length ? 500 : 3000);
      }
    }
  }

  function headers(type) {
    const key = $('operator-key').value;
    return {'Content-Type': type, ...(key ? {Authorization: 'Bearer ' + key} : {})};
  }

  async function perform(action) {
    if (busy) return;
    busy = true;
    stopPolling();
    draw();
    try { await action(); } catch (error) { status(error.message, 'error'); }
    finally {
      stopPolling();
      pending = null;
      busy = false;
      draw();
      schedule(0);
    }
  }

  function changeModel(id, action) {
    if (modelOperationActive() || rows.get(id).actions[action].hidden) return;
    pending = {id, action};
    return perform(async () => {
      schedule(0);
      status((action === 'load' ? 'Loading ' : 'Unloading ') + id + '…', 'busy');
      try {
        show(await request(path, {method: 'PATCH', headers: headers('application/json'),
          body: JSON.stringify({revision: current.revision, model: id, action})}));
      } catch (error) {
        stopPolling();
        // Reconcile failures and revision conflicts before accepting another click.
        try { show(await request(path)); } catch {}
        throw error;
      }
      status(id + (action === 'load' ? ' loaded.' : ' unloaded.'));
    });
  }
  install.addEventListener('submit', event => {
    event.preventDefault();
    if (modelOperationActive()) return;
    perform(async () => {
      const file = $('whisper-file').files[0];
      if (!file) return;
      if (file.size > 4 * 1024 ** 3) throw new Error('Choose a checkpoint up to 4 GiB.');
      status('Installing ' + file.name + '…', 'busy');
      const vosk = file.name.toLowerCase().endsWith('.zip');
      const resource = vosk ? '/vosk/' + encodeURIComponent(file.name.slice(0, -4)) : '/checkpoints/' + encodeURIComponent(file.name);
      const result = await request(path + resource,
        {method: 'PUT', headers: headers(vosk ? 'application/zip' : 'application/octet-stream'), body: file});
      const field = vosk ? 'vosk_models' : 'checkpoints', name = vosk ? result.model : result.filename;
      show({...current, loaded: runtime.loaded, progress: runtime.progress, errors: runtime.errors,
        [field]: [...new Set([...current[field], name])].sort()});
      install.reset();
      status(name + ' installed. Click Load to serve it.');
    });
  });
  return {refresh(force) {
    visible = true;
    if ((current && !force) || busy) { schedule(0); return; }
    return perform(async () => {
      show(await request(path));
      status('');
    });
  }, pause() { visible = false; stopPolling(); }};
}
