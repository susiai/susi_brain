/* WAV synthesis, bounded browser buffering and temporary audio playback. */

const MAX_BYTES = 32 * 1024 * 1024;
const UNKNOWN_SIZE = 0xffffffff;

export function waveHeader(bytes) {
  if (bytes.length < 12) return null;
  const view = new DataView(bytes.buffer, bytes.byteOffset, bytes.byteLength);
  const word = offset => String.fromCharCode(...bytes.subarray(offset, offset + 4));
  if (word(0) !== 'RIFF' || word(8) !== 'WAVE') throw new Error('The server did not return WAV audio.');
  let offset = 12, format = false;
  while (offset + 8 <= bytes.length) {
    const kind = word(offset), size = view.getUint32(offset + 4, true);
    offset += 8;
    if (kind === 'data') {
      if (!format || size === 0 || (size !== UNKNOWN_SIZE && size % 2)) throw new Error('Invalid PCM WAV data.');
      return {offset, dataSize: size};
    }
    const end = offset + size + size % 2;
    if (end > 65536) throw new Error('The WAV header exceeds its size limit.');
    if (end > bytes.length) return null;
    if (kind === 'fmt ') {
      if (size < 16 || view.getUint16(offset, true) !== 1 || view.getUint16(offset + 2, true) !== 1
          || view.getUint32(offset + 4, true) !== 24000 || view.getUint32(offset + 8, true) !== 48000
          || view.getUint16(offset + 12, true) !== 2 || view.getUint16(offset + 14, true) !== 16) {
        throw new Error('Expected 24 kHz mono 16-bit PCM WAV.');
      }
      format = true;
    }
    offset = end;
  }
  if (offset + 8 > 65536) throw new Error('The WAV header exceeds its size limit.');
  return null;
}

export async function readSpeech(response, {started, now = () => performance.now(), onProgress = () => {}}) {
  if (response.headers.get('content-type')?.split(';')[0].trim().toLowerCase() !== 'audio/wav' || !response.body) {
    throw new Error('The server did not return a WAV stream.');
  }
  const reader = response.body.getReader(), chunks = [];
  let size = 0, header = new Uint8Array(), info = null, first = null, complete = false;
  try {
    for (;;) {
      const {value, done} = await reader.read();
      if (done) { complete = true; break; }
      size += value.length;
      if (size > MAX_BYTES) throw new Error('Audio exceeds the 32 MiB limit.');
      chunks.push(value);
      if (info === null) {
        const count = Math.min(65536, header.length + value.length), joined = new Uint8Array(count);
        joined.set(header); joined.set(value.subarray(0, count - header.length), header.length);
        header = joined; info = waveHeader(header);
        if (info === null && size > 65536) throw new Error('Invalid WAV header.');
      }
      if (first === null && info && size >= info.offset + 2) first = now();
      onProgress(size);
    }
    const ended = now();
    if (!info || first === null) throw new Error('The audio stream is empty.');
    const actual = size - info.offset, audioBytes = info.dataSize === UNKNOWN_SIZE ? actual : info.dataSize;
    if (audioBytes <= 0 || audioBytes > actual || audioBytes % 2) throw new Error('The WAV stream is truncated.');
    const bytes = new Uint8Array(await new Blob(chunks).arrayBuffer()), data = new DataView(bytes.buffer);
    // Give browser players/downloads finite sizes after the original stream has completed.
    data.setUint32(4, bytes.length - 8, true);
    data.setUint32(info.offset - 4, audioBytes, true);
    const duration = Math.max(0, (ended - started) / 1000), audioDuration = audioBytes / 48000;
    return {blob: new Blob([bytes], {type: 'audio/wav'}), metrics: {
      duration_seconds: duration, ttfa_seconds: Math.max(0, (first - started) / 1000),
      audio_duration_seconds: audioDuration, real_time_factor: duration / audioDuration,
    }};
  } finally {
    if (!complete) { try { await reader.cancel(); } catch {} }
    reader.releaseLock();
  }
}

export const CHATTERBOX_MODEL = 'chatterbox-multilingual';

export const THORSTEN_HIGH = 'de_DE-thorsten-high';

function synthesisSpeedRank(id) {
  if (id === 'piper/' + THORSTEN_HIGH) return 0;
  if (id.startsWith('piper/')) return 1;
  if (id === 'pocket-tts') return 2;
  if (id === CHATTERBOX_MODEL) return 3;
  return 4;
}

export function compareSynthesisSpeed(a, b) {
  return synthesisSpeedRank(a) - synthesisSpeedRank(b) || a.localeCompare(b, 'en');
}

export function modelOptionLabel(name, readiness) {
  return readiness?.runtime === 'missing' ? name + ' · runtime missing' : name;
}

export function modelVoices(config, model) {
  const saved = config.synthesis;
  if (model === CHATTERBOX_MODEL) return {defaultVoice: saved.chatterbox_voice,
    options: config.chatterbox_voices.map(id => [id, id === 'builtin' ? 'Built-in voice' : id])};
  if (model === 'pocket-tts') return {defaultVoice: saved.default_voice,
    options: saved.voices.map(name => [name, name + ' · ' + config.catalogue[name]])};
  const name = model.slice('piper/'.length);
  return {defaultVoice: String(saved.piper_models?.[name] ?? 0),
    options: Object.entries(config.piper_catalogue?.[name]?.speakers || {})};
}

export function mountTTS({panel, sidebar = panel, node, table, api}) {
  let controller = null, disposed = false, objectURL = null;
  const view = node('div', undefined, {'data-ui': 'tts-view'}), form = node('form', undefined, {'data-ui': 'tts-form'});
  const settings = node('div', undefined, {'data-ui': 'tts-settings'});
  const modelLabel = node('label', 'Speech model'), model = node('select', undefined, {'aria-label': 'Speech model'});
  const voiceLabel = node('label', 'Voice'), voice = node('select', undefined, {'aria-label': 'Voice'});
  const languageLabel = node('label', 'Language'), language = node('select', undefined, {'aria-label': 'Output language'});
  languageLabel.append(language);
  languageLabel.hidden = true;
  let cards = new Map();
  function showOptions() {
    const card = cards.get(model.value);
    const previousVoice = voice.value, previousLanguage = language.value;
    languageLabel.hidden = card?.language_mode !== 'request';
    language.replaceChildren();
    language.value = '';
    if (!languageLabel.hidden) {
      language.append(node('option', 'Configured default (' + card.languages[card.default_language] + ')', {value: ''}),
        ...Object.entries(card.languages).map(([id, name]) => node('option', name, {value: id})));
      language.value = Object.hasOwn(card.languages, previousLanguage) ? previousLanguage : '';
    }
    voice.replaceChildren();
    if (card) {
      const options = Object.entries(card.voices).map(([id, name]) => {
        const lang = card.languages[card.voice_languages[id]];
        return [id, lang ? name + ' · ' + lang : name];
      });
      const defaultLabel = options.find(([id]) => id === card.default_voice)?.[1];
      if (defaultLabel) voice.append(node('option', 'Configured default (' + defaultLabel + ')', {value: ''}));
      voice.append(...options.map(([id, label]) => node('option', label, {value: id})));
      voice.value = Object.hasOwn(card.voices, previousVoice) ? previousVoice : defaultLabel ? '' : options[0][0];
    }
    const missing = card?.readiness?.runtime === 'missing';
    runtimeNotice.hidden = !missing;
    runtimeNotice.textContent = missing ? card.readiness.detail : '';
    send.disabled = !card || missing;
    count();
  }
  model.addEventListener('change', () => { voice.value = language.value = ''; showOptions(); });
  modelLabel.append(model); voiceLabel.append(voice); settings.append(modelLabel, voiceLabel, languageLabel);
  const runtimeNotice = node('p', '', {role: 'status', id: 'tts-runtime-notice'});
  runtimeNotice.hidden = true;
  sidebar.append(settings, runtimeNotice, node('p', 'WAV / 24 kHz mono', {'data-ui': 'tts-hint'}));
  const label = node('label', 'Text'), input = node('textarea', undefined, {rows: '6', required: '', autocomplete: 'off',
    'aria-label': 'Text to speak', placeholder: 'Write the text to read aloud…'});
  label.append(input);
  const length = node('p', '', {'data-ui': 'tts-hint'});
  const count = () => {
    const card = cards.get(model.value);
    length.textContent = card ? Array.from(input.value || '').length + ' / ' + card.max_input_characters + ' characters' : '';
  };
  input.addEventListener('input', count);
  const actions = node('div', undefined, {'data-ui': 'chat-actions'}), send = node('button', 'Generate speech →', {type: 'submit'});
  const stop = node('button', 'Cancel', {type: 'button'}); stop.disabled = true;
  stop.addEventListener('click', () => controller?.abort());
  actions.append(send, stop, node('small', 'Ctrl / ⌘ + Enter to generate'));
  const status = node('p', '', {role: 'status', 'aria-live': 'polite', id: 'tts-status'});
  const result = node('section', undefined, {'data-ui': 'tts-result', 'aria-label': 'Generated speech'}); result.hidden = true;
  const player = node('audio', undefined, {controls: '', preload: 'metadata', 'aria-label': 'Speech playback'});
  const download = node('a', 'Download WAV ↓', {download: 'speech.wav'}), speed = node('div');
  result.append(node('h3', 'Audio'), player, download, speed);
  form.append(label, length, actions);
  view.append(form, status, result); panel.append(view);
  const metric = (value, unit = '') => typeof value === 'number' && Number.isFinite(value) && value >= 0
    ? new Intl.NumberFormat('en', {maximumFractionDigits: 3}).format(value) + unit : 'unavailable';
  function clearAudio() {
    player.pause(); player.removeAttribute('src'); player.load(); download.removeAttribute('href');
    if (objectURL) URL.revokeObjectURL(objectURL);
    objectURL = null; result.hidden = true;
  }
  send.disabled = model.disabled = true;
  async function refresh() {
    if (controller) return;
    try {
      const {data} = await api('/tts/models');
      if (disposed || controller) return;
      cards = new Map(data.map(card => [card.id, card]));
      const previous = model.value;
      const ordered = [...data].sort((a, b) => compareSynthesisSpeed(a.id, b.id));
      model.replaceChildren(...ordered.map(card => node('option', modelOptionLabel(card.name || card.id, card.readiness), {value: card.id})));
      model.value = cards.has(previous) ? previous : (ordered.find(card => card.is_default) || ordered[0])?.id || '';
      showOptions();
      status.textContent = data.length ? '' : 'No synthesis models are available.';
    } catch (error) {
      if (disposed) return;
      cards.clear(); model.replaceChildren(); model.value = ''; showOptions();
      status.textContent = 'Could not read speech models: ' + error.message;
    }
    model.disabled = !model.value;
  }
  form.addEventListener('submit', async event => {
    event.preventDefault();
    if (disposed || controller) return;
    const text = input.value || '';
    const card = cards.get(model.value);
    if (!card || card.readiness?.runtime === 'missing') return;
    if (!text.trim() || Array.from(text).length > card.max_input_characters) {
      status.setAttribute('data-state', 'error');
      status.textContent = 'Enter 1–' + card.max_input_characters + ' characters.'; return;
    }
    clearAudio(); controller = new AbortController();
    send.disabled = model.disabled = voice.disabled = language.disabled = true; stop.disabled = false; input.readOnly = true;
    status.textContent = 'Connecting…';
    status.setAttribute('data-state', 'busy');
    const started = performance.now();
    try {
      const response = await fetch(card.endpoints.speech, {
        method: 'POST', cache: 'no-store', credentials: 'same-origin', signal: controller.signal,
        headers: {'Content-Type': 'application/json'},
        body: JSON.stringify({model: model.value, voice: voice.value?.trim() || undefined,
          language: card.language_mode === 'request' && language.value || undefined, input: text, response_format: 'wav'}),
      });
      if (!response.ok) {
        let value; try { value = await response.json(); } catch {}
        throw new Error(value?.error?.message || value?.detail || 'HTTP ' + response.status);
      }
      const audio = await readSpeech(response, {started, onProgress: size => {
        if (!disposed) status.textContent = 'Receiving audio… ' + metric(size / 1024, ' KiB');
      }});
      if (disposed || controller.signal.aborted) return;
      objectURL = URL.createObjectURL(audio.blob); player.src = objectURL; download.href = objectURL;
      result.hidden = false;
      const measured = audio.metrics;
      speed.replaceChildren(table(['Measurement', 'Measured in browser'], [
        ['First audio', metric(measured.ttfa_seconds, ' s')],
        ['Real-time factor', metric(measured.real_time_factor)],
        ['Audio duration', metric(measured.audio_duration_seconds, ' s')],
      ]));
      status.textContent = 'Speech complete. Use the player to listen or download the WAV file.';
      status.setAttribute('data-state', 'success');
    } catch (error) {
      status.setAttribute('data-state', error.name === 'AbortError' ? 'neutral' : 'error');
      if (!disposed) status.textContent = error.name === 'AbortError' ? 'Speech generation cancelled.' : 'Speech failed: ' + error.message;
    } finally {
      controller = null;
      if (!disposed) { send.disabled = model.disabled = !model.value; language.disabled = voice.disabled = false; stop.disabled = true; input.readOnly = false; }
    }
  });
  function dispose() {
    if (disposed) return;
    disposed = true; controller?.abort(); clearAudio(); input.value = '';
  }
  return {refresh, dispose};
}
