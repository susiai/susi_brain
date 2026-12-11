import {$, node, status, readinessTable} from './common.js';
import {CHATTERBOX_MODEL, THORSTEN_HIGH, compareSynthesisSpeed, modelOptionLabel, modelVoices, readSpeech} from '../tts.js';

const modelNames = new Map([
  ['pocket-tts', 'Pocket TTS'], [CHATTERBOX_MODEL, 'Chatterbox Multilingual'],
  ['piper/' + THORSTEN_HIGH, 'Piper · Thorsten High'],
]);

export function mountSynthesisConfiguration({root, api}) {
  const fields = $('pocket-fields'), voices = $('pocket-voices'), defaultVoice = $('pocket-default');
  const preview = $('preview-voice'), player = $('preview-player');
  let current, busy = false, disposed = false, previewURL, controller;
  const checks = new Map(), piper = new Map();
  const defaultModel = $('synthesis-default'), previewModel = $('preview-model');

  function readiness(id) {
    return current.readiness.models.find(row => row.id === id);
  }
  function modelOptions(select, ids, selected) {
    const ordered = [...ids].sort(compareSynthesisSpeed);
    select.replaceChildren(...ordered.map(id => node('option', modelOptionLabel(modelNames.get(id) || id, readiness(id)), {value: id})));
    select.value = ordered.includes(selected) ? selected : ordered[0] || '';
  }
  function updateModels() {
    const ids = $('pocket-active').checked ? ['pocket-tts'] : [];
    const chatterbox = $('chatterbox-enabled').checked;
    $('chatterbox-options').hidden = !chatterbox;
    $('chatterbox-language').disabled = $('chatterbox-voice').disabled = !chatterbox;
    if (chatterbox) ids.push(CHATTERBOX_MODEL);
    for (const [name, row] of piper) {
      row.speaker.disabled = !row.check.checked;
      if (row.check.checked) ids.push('piper/' + name);
    }
    modelOptions(defaultModel, ids, defaultModel.value);
    const pocketEnabled = $('pocket-active').checked;
    $('pocket-options').hidden = !pocketEnabled;
    voices.disabled = defaultVoice.disabled = !pocketEnabled;
    $('pocket-save').disabled = busy || !ids.length || (pocketEnabled && !defaultVoice.value);
  }
  function showPiper(selected) {
    const container = $('piper-models');
    container.replaceChildren();
    if (!Object.keys(current.piper_catalogue).length) container.append(node('p', 'No Piper models installed.'));
    piper.clear();
    for (const name of Object.keys(current.piper_catalogue).sort((a, b) => compareSynthesisSpeed('piper/' + a, 'piper/' + b))) {
      const info = current.piper_catalogue[name];
      const row = node('div', undefined, {class: 'synthesis-piper-row'});
      const label = node('label', undefined, {class: 'synthesis-toggle'}), check = node('input', undefined, {type: 'checkbox'});
      check.checked = Object.hasOwn(selected, name);
      label.append(check, document.createTextNode((name === THORSTEN_HIGH ? 'Piper · Thorsten High' : name) + ' · ' + info.language));
      const speakerLabel = node('label', 'Default speaker');
      const speaker = node('select', undefined, {'aria-label': 'Default speaker for ' + name});
      speaker.replaceChildren(...Object.entries(info.speakers).map(([id, text]) => node('option', text, {value: id})));
      speaker.value = String(selected[name] ?? 0);
      speakerLabel.append(speaker);
      row.append(label, speakerLabel); container.append(row);
      check.addEventListener('change', updateModels);
      piper.set(name, {check, speaker});
    }
    if (!piper.has(THORSTEN_HIGH)) {
      const install = node('button', 'Install Piper · Thorsten High (German, 114 MB)', {type: 'button'});
      install.addEventListener('click', () => edit(async () => {
        const key = $('pocket-key').value;
        status('Installing Piper · Thorsten High…', 'busy');
        const response = await fetch(root + '/configuration/tts/piper/presets/' + THORSTEN_HIGH, {
          method: 'POST', credentials: 'same-origin', headers: key ? {Authorization: 'Bearer ' + key} : {}});
        if (!response.ok) throw new Error((await response.json()).detail || 'Installation failed.');
        const snapshot = await api('/configuration/tts');
        if (disposed) return;
        current.piper_catalogue = snapshot.piper_catalogue;
        showPiper({...chosenPiper(), [THORSTEN_HIGH]: 0});
        status('Thorsten High is installed. Save synthesis settings to serve the voice.');
      }));
      container.append(install);
    }
  }
  function chosenPiper() {
    return Object.fromEntries([...piper].filter(([, row]) => row.check.checked).map(([name, row]) => [name, Number(row.speaker.value)]));
  }
  function previewVoices() {
    const {options, defaultVoice} = modelVoices(current, previewModel.value);
    preview.replaceChildren(...options.map(([id, text]) => node('option', text, {value: id})));
    preview.value = defaultVoice;
    $('preview-language-label').hidden = previewModel.value !== CHATTERBOX_MODEL;
    $('preview-language').value = current.synthesis.chatterbox_language;
    updatePreview();
  }
  function updatePreview() {
    const report = readiness(previewModel.value);
    const missing = report?.runtime === 'missing';
    const note = $('preview-runtime');
    note.hidden = !missing;
    note.textContent = missing ? report.detail : '';
    $('preview-submit').disabled = Boolean(controller) || !current.synthesis.enabled || !previewModel.value || missing;
  }
  $('chatterbox-enabled').addEventListener('change', () => {
    updateModels();
    if ($('chatterbox-enabled').checked !== current.synthesis.chatterbox_enabled) {
      status('Save synthesis settings to publish this change.');
    }
  });
  $('pocket-active').addEventListener('change', updateModels);
  previewModel.addEventListener('change', previewVoices);

  function options(select, names, selected) {
    select.replaceChildren(...names.map(name => node('option', name + ' · ' + current.catalogue[name], {value: name})));
    select.value = names.includes(selected) ? selected : names[0] || '';
  }
  function updateDefault() {
    const enabled = [...checks.keys()].filter(name => checks.get(name).checked);
    $('pocket-voice-count').textContent = '(' + enabled.length + ' of ' + checks.size + ')';
    options(defaultVoice, enabled, defaultVoice.value);
    updateModels();
  }
  function showReadiness(report) {
    $('tts-default-readiness').textContent = 'tts-1 · ' + report.default_model + ' · ' + report.selectors['tts-1'];
    $('tts-readiness').replaceChildren(readinessTable(report));
    $('tts-check').disabled = busy || !current.synthesis.enabled;
  }

  $('tts-check').addEventListener('click', () => edit(async () => {
    const key = $('pocket-key').value;
    status('Testing ' + current.synthesis.default_model + ' with its saved voice…', 'busy');
    const response = await fetch(root + '/configuration/tts/check', {method: 'POST', credentials: 'same-origin',
      headers: {'Content-Type': 'application/json', ...(key ? {Authorization: 'Bearer ' + key} : {})},
      body: JSON.stringify({revision: current.revision})});
    const result = await response.json();
    if (!response.ok) throw new Error(result.detail || 'Readiness check failed.');
    const snapshot = await api('/configuration/tts');
    if (!disposed) {
      showReadiness(snapshot.readiness);
      status(result.id + ' · ' + result.detail, result.status === 'ready' ? 'success' : 'error');
    }
  }));

  function show(value) {
    current = value;
    const saved = value.synthesis;
    showReadiness(value.readiness);
    const languages = [...new Set(Object.values(value.catalogue))];
    $('pocket-language').replaceChildren(...languages.map(language => node('option', language, {value: language})));
    showInstalled(value.installed);
    $('pocket-enabled').checked = saved.enabled;
    $('pocket-active').checked = saved.pocket_enabled;
    $('chatterbox-enabled').checked = saved.chatterbox_enabled;
    $('chatterbox-enabled').disabled = !value.chatterbox_installed && !saved.chatterbox_enabled;
    $('chatterbox-missing').hidden = value.chatterbox_installed;
    for (const select of [$('chatterbox-language'), $('preview-language')]) {
      select.replaceChildren(...Object.entries(value.chatterbox_languages).map(([id, text]) => node('option', text, {value: id})));
      select.value = saved.chatterbox_language;
    }
    const chatterbox = modelVoices(value, CHATTERBOX_MODEL);
    $('chatterbox-voice').replaceChildren(...chatterbox.options.map(([id, text]) => node('option', text, {value: id})));
    $('chatterbox-voice').value = value.chatterbox_voices.includes(chatterbox.defaultVoice) ? chatterbox.defaultVoice : 'builtin';
    $('pocket-auth').hidden = !value.requires_key;
    voices.replaceChildren();
    checks.clear();
    const entries = Object.entries(value.catalogue).sort(([a, langA], [b, langB]) => langA.localeCompare(langB) || a.localeCompare(b));
    for (const [name, language] of entries) {
      const label = node('label'), check = node('input', undefined, {type: 'checkbox'});
      check.checked = saved.voices.includes(name);
      label.append(check, document.createTextNode(name + ' · ' + language));
      check.addEventListener('change', updateDefault);
      checks.set(name, check);
      voices.append(label);
    }
    options(defaultVoice, saved.voices, saved.default_voice);
    showPiper(saved.piper_models);
    updateModels(); defaultModel.value = saved.default_model;
    const models = Array.from(defaultModel.options, option => option.value);
    modelOptions(previewModel, models, saved.default_model);
    previewVoices();
  }
  function showInstalled(installed) {
    const labels = Object.entries(installed).map(([lang, names]) => lang + ' (' + names.join(', ') + ')');
    $('installed-languages').textContent = labels.length ? 'Installed locally · ' + labels.join(' / ') : '';
  }
  async function edit(action) {
    if (busy) return;
    $('tts-check').disabled = true;
    $('piper-submit').disabled = $('install-submit').disabled = true;
    busy = fields.disabled = $('pocket-save').disabled = true;
    try { await action(); } catch (error) { if (!disposed) status(error.message, 'error'); }
    finally {
      busy = false;
      $('tts-check').disabled = !current?.synthesis.enabled;
      fields.disabled = $('piper-submit').disabled = $('install-submit').disabled = !current;
      if (current && !disposed) updateDefault();
    }
  }
  $('pocket-form').addEventListener('submit', event => {
    event.preventDefault();
    edit(async () => {
      const key = $('pocket-key').value;
      const synthesis = {enabled: $('pocket-enabled').checked, pocket_enabled: $('pocket-active').checked,
        chatterbox_enabled: $('chatterbox-enabled').checked, chatterbox_language: $('chatterbox-language').value,
        chatterbox_voice: $('chatterbox-voice').value, piper_models: chosenPiper(), default_model: defaultModel.value, default_voice: defaultVoice.value || current.synthesis.default_voice,
        voices: defaultVoice.value ? [...checks.keys()].filter(name => checks.get(name).checked) : current.synthesis.voices};
      const response = await fetch(root + '/configuration/tts', {method: 'PUT', credentials: 'same-origin',
        headers: {'Content-Type': 'application/json', ...(key ? {Authorization: 'Bearer ' + key} : {})},
        body: JSON.stringify({revision: current.revision, synthesis})});
      const result = await response.json();
      if (!response.ok) {
        if ((response.status === 503 || response.status === 504) &&
            synthesis.chatterbox_enabled && !current.synthesis.chatterbox_enabled) {
          $('chatterbox-enabled').checked = false;
          updateModels();
          if (synthesis.default_model === CHATTERBOX_MODEL && Array.from(defaultModel.options).some(option => option.value === current.synthesis.default_model)) {
            defaultModel.value = current.synthesis.default_model;
          }
        }
        throw new Error(result.detail || 'Could not save voices.');
      }
      if (!disposed) { show(result); status('Synthesis settings saved.'); }
    });
  });
  $('pocket-install').addEventListener('submit', event => {
    event.preventDefault();
    edit(async () => {
      const language = $('pocket-language').value, key = $('pocket-key').value;
      const file = $('pocket-bundle').files[0];
      if (!file || file.size > 1024 ** 3) throw new Error('Choose a ZIP archive up to 1 GiB.');
      status('Installing ' + language + ' weights…', 'busy');
      const response = await fetch(root + '/configuration/tts/bundles/' + encodeURIComponent(language),
        {method: 'PUT', body: file, headers: {'Content-Type': 'application/zip', ...(key ? {Authorization: 'Bearer ' + key} : {})}});
      if (!response.ok) throw new Error((await response.json()).detail || 'Installation failed.');
      const {installed} = await api('/configuration/tts');
      if (disposed) return;
      showInstalled(installed);
      $('pocket-bundle').value = '';
      status('Installed ' + language + ' weights.');
    });
  });
  $('piper-install').addEventListener('submit', event => {
    event.preventDefault();
    edit(async () => {
      const file = $('piper-file').files[0], config = $('piper-config').files[0];
      if (!file?.name.endsWith('.onnx') || config?.name !== file.name + '.json') throw new Error('Choose a matching .onnx and .onnx.json pair.');
      if (file.size > 1024 ** 3 || config.size > 2 * 1024 ** 2) throw new Error('Weights must fit within 1 GiB and configuration within 2 MiB.');
      const name = file.name.slice(0, -5), body = new FormData(), key = $('pocket-key').value;
      body.append('model', file); body.append('config', config);
      status('Installing ' + name + '…', 'busy');
      const response = await fetch(root + '/configuration/tts/piper/' + encodeURIComponent(name), {
        method: 'PUT', body, credentials: 'same-origin', headers: key ? {Authorization: 'Bearer ' + key} : {}});
      if (!response.ok) throw new Error((await response.json()).detail || 'Installation failed.');
      const snapshot = await api('/configuration/tts');
      if (disposed) return;
      current.piper_catalogue = snapshot.piper_catalogue;
      showPiper(chosenPiper());
      $('piper-install').reset();
      status('Installed ' + name + '. Enable the model and save your selection.');
    });
  });
  $('pocket-preview').addEventListener('submit', async event => {
    event.preventDefault();
    if ($('preview-submit').disabled) return;
    controller = new AbortController();
    $('preview-submit').disabled = true;
    status('Generating speech with ' + preview.value + '…', 'busy');
    const started = performance.now();
    try {
      const response = await fetch(root + '/tts/audio/speech',
        {method: 'POST', headers: {'Content-Type': 'application/json'}, signal: controller.signal,
          body: JSON.stringify({model: previewModel.value, voice: preview.value,
            language: previewModel.value === CHATTERBOX_MODEL ? $('preview-language').value : undefined, input: $('preview-text').value, response_format: 'wav'})});
      if (!response.ok) throw new Error((await response.json()).error?.message || 'Preview failed.');
      const {blob} = await readSpeech(response, {started});
      if (disposed) return;
      if (previewURL) URL.revokeObjectURL(previewURL);
      player.src = previewURL = URL.createObjectURL(blob);
      player.hidden = false;
      status('Preview ready.');
      await player.play().catch(() => {});
    } catch (error) { if (!disposed) status(error.message, 'error'); }
    finally {
      controller = null;
      updatePreview();
      if (!disposed) {
        try {
          const snapshot = await api('/configuration/tts');
          if (!disposed) showReadiness(snapshot.readiness);
        } catch { /* The preview result remains available if the status refresh fails. */ }
      }
    }
  });
  return {refresh(force) {
    if (!current || force) return edit(async () => { const result = await api('/configuration/tts'); if (!disposed) show(result); });
  }, dispose() {
    disposed = true; controller?.abort(); player.pause();
    if (previewURL) URL.revokeObjectURL(previewURL);
  }};
}
