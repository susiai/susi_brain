import {$, button, format, node, status} from './common.js';

const previewLimit = 64 * 1024;
const audioTypes = new Set(['audio/wav', 'audio/x-wav', 'audio/mpeg', 'audio/ogg', 'audio/webm',
  'audio/mp4', 'audio/flac', 'video/webm']);
const serviceNames = {text: 'Text', tts: 'Text to speech', stt: 'Speech to text'};

function mimeType(header) {
  return header.split(';', 1)[0].toLowerCase().trim();
}

// Brain serves mono, signed 16-bit little-endian PCM at 24 kHz over HTTP and Realtime.
export function pcmWave(parts) {
  const pcm = new Blob(parts), header = new ArrayBuffer(44), view = new DataView(header);
  for (const [offset, text] of [[0, 'RIFF'], [8, 'WAVE'], [12, 'fmt '], [36, 'data']]) {
    new Uint8Array(header, offset, 4).set(new TextEncoder().encode(text));
  }
  for (const [offset, value] of [[4, pcm.size + 36], [16, 16], [24, 24000], [28, 48000], [40, pcm.size]]) {
    view.setUint32(offset, value, true);
  }
  for (const [offset, value] of [[20, 1], [22, 1], [32, 2], [34, 16]]) view.setUint16(offset, value, true);
  return new Blob([header, pcm], {type: 'audio/wav'});
}

export async function realtimeAudio(response) {
  const parts = [];
  let pending = '';
  for await (const chunk of response.body.pipeThrough(new TextDecoderStream())) {
    const lines = (pending + chunk).split('\n');
    pending = lines.pop();
    for (const line of lines) {
      const frame = JSON.parse(line);
      if (frame.type !== 'websocket.send' || !frame.text) continue;
      const event = JSON.parse(frame.text);
      if (event.type === 'response.output_audio.delta') {
        parts.push(Uint8Array.from(atob(event.delta), character => character.charCodeAt(0)));
      }
    }
  }
  if (!parts.length) throw new Error('No audio frames were recorded.');
  return pcmWave(parts);
}

export function mountAccessLog({root}) {
  const service = $('archive-service'), day = $('archive-day'), rows = $('archive-rows');
  const summary = $('archive-summary'), detail = $('archive-detail'), key = $('archive-key');
  const newer = $('archive-newer'), older = $('archive-older');
  const initial = new URLSearchParams(location.search).get('service');
  if (Object.hasOwn(serviceNames, initial)) service.value = initial;
  let pageRequest, bodyRequest, cursor, resultDay, history = [null], urls = [], filters = {};

  function clearDetail() {
    bodyRequest?.abort();
    for (const url of urls) URL.revokeObjectURL(url);
    urls = [];
    detail.hidden = true;
    detail.replaceChildren();
  }

  async function get(path, signal) {
    const response = await fetch(root + '/monitoring/access/' + path, {
      signal, cache: 'no-store', credentials: 'same-origin', redirect: 'error',
      headers: key.value ? {Authorization: 'Bearer ' + key.value} : {},
    });
    if (!response.ok) {
      if ([401, 403].includes(response.status)) $('archive-auth').open = true;
      const problem = await response.json().catch(() => ({}));
      throw new Error(problem.detail || 'HTTP ' + response.status);
    }
    return response;
  }

  function blobURL(blob) {
    const url = URL.createObjectURL(blob);
    urls.push(url);
    return url;
  }

  function player(container, blob, type) {
    const audio = node('audio', undefined, {controls: '', preload: 'metadata',
      src: blobURL(new Blob([blob], {type}))});
    container.append(audio);
  }

  async function showBody(row, path, side, box, signal) {
    const info = row[side], type = mimeType(info.content_type);
    box.append(node('h3', side === 'request' ? 'Request' : 'Response'),
      node('p', [info.content_type || 'No media type', format(info.stored_bytes, ' archived bytes'),
        info.redacted ? 'Credential redacted' : '', info.complete ? '' : 'Capture incomplete'].filter(Boolean).join(' · ')));
    if (!info.stored_bytes) {
      box.append(node('p', info.redacted ? 'Credential-bearing body withheld.' :
        info.complete ? 'Empty body.' : 'No body bytes available.'));
      return;
    }
    const textual = type.startsWith('text/') || type.includes('json') ||
      ['application/x-subrip', 'application/x-www-form-urlencoded'].includes(type);
    const download = button('Download archived body', async () => {
      download.disabled = true;
      try {
        const blob = await (await get(path, signal)).blob();
        if (signal.aborted) return;
        const extension = {'application/json': 'json', 'application/problem+json': 'json',
          'application/x-ndjson': 'ndjson', 'text/event-stream': 'txt', 'text/plain': 'txt',
          'audio/wav': 'wav', 'audio/mpeg': 'mp3', 'audio/pcm': 'pcm'}[type] || 'bin';
        const link = node('a', 'Download', {href: blobURL(blob), download: row.id + '-' + side + '.' + extension});
        link.click();
      } catch (error) { if (!signal.aborted) status(error.message, 'error'); }
      finally { download.disabled = false; }
    }, box);

    if (textual) {
      const pre = node('pre'), decoder = new TextDecoder();
      let offset = 0;
      box.append(pre);
      const more = button('Show more text', async () => {
        try { await readPage(); }
        catch (error) { if (!signal.aborted) status(error.message, 'error'); }
      }, box);
      async function readPage() {
        more.disabled = true;
        try {
          const query = '?limit_bytes=' + previewLimit + (offset ? '&offset_bytes=' + offset : '');
          const bytes = await (await get(path + query, signal)).arrayBuffer();
          if (signal.aborted) return;
          offset += bytes.byteLength;
          more.hidden = !bytes.byteLength || offset >= info.stored_bytes;
          let display = decoder.decode(bytes, {stream: !more.hidden});
          if (info.stored_bytes <= previewLimit && (type === 'application/json' || type.endsWith('+json'))) {
            try { display = JSON.stringify(JSON.parse(display), null, 2); } catch { /* Preserve malformed JSON. */ }
          }
          pre.append(display);
        } finally { more.disabled = false; }
      }
      await readPage();
    }
    const realtime = row.method === 'WS' && side === 'response' && row.status === 101;
    if (realtime || type === 'audio/pcm' || audioTypes.has(type) || type === 'multipart/form-data') {
      const play = button(type === 'multipart/form-data' ? 'Inspect upload' : 'Load audio', async () => {
        play.disabled = true;
        try {
          const response = await get(path, signal);
          const blob = realtime ? await realtimeAudio(response) : await response.blob();
          if (signal.aborted) return;
          if (type === 'multipart/form-data') {
            const fields = await new Response(blob, {headers: {'Content-Type': info.content_type}}).formData();
            if (signal.aborted) return;
            for (const [name, field] of fields) {
              if (typeof field === 'string') box.append(node('p', name + ' = ' + field));
              else {
                box.append(node('p', name + ' · ' + field.name + ' · ' + format(field.size, ' bytes')));
                if (audioTypes.has(mimeType(field.type))) player(box, field, mimeType(field.type));
              }
            }
          } else if (type === 'audio/pcm') player(box, pcmWave([blob]), 'audio/wav');
          else player(box, blob, realtime ? 'audio/wav' : type);
          play.remove();
        } catch (error) {
          if (!signal.aborted) box.append(node('p', 'Preview unavailable. ' + error.message));
          play.disabled = false;
        }
      }, box);
    }
  }

  function inspect(row, archive) {
    clearDetail();
    const signal = (bodyRequest = new AbortController()).signal;
    detail.hidden = false;
    const query = row.query_model ? '?' + new URLSearchParams({model: row.query_model}) : '';
    detail.append(node('h2', row.method + ' ' + row.path + query), node('p', [row.started_at, row.ip, row.endpoint_id,
      row.correlation_id && 'Request ID ' + row.correlation_id, row.close_code && 'WebSocket close ' + row.close_code]
      .filter(Boolean).join(' · ')));
    for (const side of ['request', 'response']) {
      const box = node('section');
      detail.append(box);
      showBody(row, archive + '/' + row.id + '/' + side, side, box, signal)
        .catch(error => { if (!signal.aborted) box.append(node('p', error.message)); });
    }
    detail.scrollIntoView({block: 'start'});
  }

  async function refresh() {
    pageRequest?.abort();
    const signal = (pageRequest = new AbortController()).signal;
    clearDetail();
    rows.replaceChildren();
    newer.disabled = older.disabled = true;
    summary.textContent = 'Reading archive…';
    const params = new URLSearchParams(filters);
    if (day.value || history.length > 1) params.set('day', day.value || resultDay);
    if (history.at(-1)) params.set('before', history.at(-1));
    try {
      const result = await (await get(service.value + '?' + params, signal)).json();
      if (signal.aborted) return;
      const chosen = day.value, archive = result.service + '/' + result.day;
      day.replaceChildren(node('option', 'Today', {value: ''}));
      for (const d of new Set([chosen, ...result.days])) if (d) day.append(node('option', d, {value: d}));
      day.value = chosen;
      for (const row of result.operations) {
        const line = node('tr'), address = node('td'), action = node('td');
        if (row.ip) button(row.ip, () => { $('archive-ip').value = row.ip; apply(); }, address);
        else address.textContent = '—';
        button('Inspect', () => inspect(row, archive), action);
        line.append(node('td', row.started_at.slice(11, 23)), address, node('td', row.method + ' ' + row.path),
          node('td', row.model || '—'), node('td', [row.status, row.outcome === 'open' ? 'Completion unconfirmed' : row.outcome]
            .filter(Boolean).join(' · ')), node('td', format(row.duration_seconds, ' s')), action);
        rows.append(line);
      }
      cursor = result.next_before;
      resultDay = result.day;
      newer.disabled = history.length === 1;
      older.disabled = !cursor;
      const {pending, error, dropped_writes: dropped} = result.storage;
      summary.textContent = serviceNames[result.service] + ' · ' + result.day + ' UTC · ' +
        (result.operations.length ? result.operations.length + ' operations on this page' : 'No matching operations') +
        (pending ? ' · ' + pending + ' writes pending' : '');
      status([error && 'Archive writes are failing', dropped && dropped + ' writes omitted since startup']
        .filter(Boolean).join(' · '), error || dropped ? 'error' : 'success');
    } catch (error) {
      if (!signal.aborted) { summary.textContent = 'Archive unavailable.'; status(error.message, 'error'); }
    }
  }

  function apply() {
    history = [null];
    filters = {};
    for (const [id, name] of [['ip', 'ip'], ['min', 'min_seconds'], ['max', 'max_seconds'], ['code', 'status']]) {
      const value = $('archive-' + id).value.trim();
      if (value) filters[name] = value;
    }
    refresh();
  }
  $('archive-filters').addEventListener('submit', event => { event.preventDefault(); apply(); });
  service.addEventListener('change', () => {
    day.value = '';
    const url = new URL(location.href);
    url.searchParams.set('service', service.value);
    window.history.replaceState(null, '', url);
    apply();
  });
  day.addEventListener('change', apply);
  older.addEventListener('click', () => { history.push(cursor); refresh(); });
  newer.addEventListener('click', () => { history.pop(); refresh(); });
  $('archive-unlock').addEventListener('click', apply);
  key.addEventListener('keydown', event => { if (event.key === 'Enter') { event.preventDefault(); apply(); } });
  return {refresh, dispose() { pageRequest?.abort(); clearDetail(); key.value = ''; }};
}
