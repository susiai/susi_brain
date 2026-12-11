"""Verify local Pocket TTS output, Realtime sessions and independent endpoint calibration."""

import asyncio
import base64
import io
import json
import struct
import time
import wave

import httpx
import pytest
from fastapi.testclient import TestClient
from jsonschema import Draft202012Validator
from starlette.websockets import WebSocketDisconnect

from realtime_helpers import builder_narration, builder_session

from src.tts import speech_service
from src.calibration_api import SNAPSHOT
from src.config import ComputeSettings
from src.main import create_compute_app
from src.routing import endpoint_id
from src.tts.wav import wav_header, wav_duration

pytestmark = pytest.mark.usefixtures('cpu_speech_runtime', 'local_tts_doubles')

PATH = '/api/v1/compute/speech'
OLLAMA_SPEECH_PATH = '/v1/audio/speech'
COUNTS = '/api/v1/compute/chat/connections'
CALIBRATION = '/api/v1/compute/calibration'
REALTIME = '/v1/realtime'
ORIGIN = 'https://builder.example'


def audio(*, unknown=False):
    content = io.BytesIO()
    with wave.open(content, 'wb') as file:
        file.setnchannels(1)
        file.setsampwidth(2)
        file.setframerate(24000)
        file.writeframes(struct.pack('<h', 123) * 48000)
    result = bytearray(content.getvalue())
    if unknown:
        struct.pack_into('<I', result, 4, 0xffffffff)
        struct.pack_into('<I', result, 40, 0xffffffff)
    return bytes(result)


class AudioChunks(httpx.AsyncByteStream):
    def __init__(self, data=None, *, fail=False, clock=None):
        self.data, self.fail, self.clock, self.closed = data or audio(), fail, clock, False

    async def __aiter__(self):
        origin = self.clock.value if self.clock else None
        for offset, part in [(0.1, self.data[:18]), (0.2, self.data[18:44]),
                             (0.4, self.data[44:46]), (1.0, self.data[46:])]:
            if self.clock:
                self.clock.value = origin + offset
            yield part
        if self.fail:
            raise httpx.ReadError('private transport failure')

    async def aclose(self):
        self.closed = True


def app_for(handler, **changes):
    values = {'endpoints': ['first:11434', 'second:11434'], 'small': ['chat'], 'speech': ['phonon']}
    values.update(changes)
    return create_compute_app(ComputeSettings(**values), chat_transport=httpx.MockTransport(handler))


def metadata(voices=None):
    return httpx.Response(200, json={'capabilities': ['speech'], 'voices': voices or ['default', 'Fréya']})


def inventory():
    return httpx.Response(200, json={'data': [{'id': 'phonon:latest'}, {'id': 'chat'}]})


def payload(**changes):
    return {'model': 'pocket-tts', 'input': 'Grüße aus Compute.', **changes}


def narrate_with_builder(client):
    headers = {'Origin': ORIGIN}
    grant = client.post(REALTIME + '/client_secrets', json=builder_session(), headers=headers)
    assert grant.status_code == 200
    with client.websocket_connect(REALTIME + '?model=pocket-tts', headers=headers,
            subprotocols=['realtime', 'openai-insecure-api-key.' + grant.json()['value']]) as socket:
        assert socket.receive_json()['type'] == 'session.created'
        socket.send_json(builder_narration('Guten Morgen, dies ist eine deutsche Sprachprobe.'))
        pcm = bytearray()
        while True:
            event = socket.receive_json()
            if event['type'] == 'error':
                return event['error']
            if event['type'] == 'response.output_audio.delta':
                pcm.extend(base64.b64decode(event['delta'], validate=True))
            if event['type'] == 'response.done':
                assert event['response']['status'] == 'completed'
                return bytes(pcm)


@pytest.fixture
def local_model(monkeypatch):
    import torch
    calls = []
    class Model:
        sample_rate = 24000

        def get_state_for_audio_prompt(self, voice):
            calls.append(('voice', voice))
            return voice

        def generate_audio_stream(self, state, text, stop):
            calls.append(('generate', state, text))
            for _ in range(2):
                if not stop.is_set():
                    yield torch.full((24000,), 123 / 32767)

    def load(language):
        calls.append(('load', language))
        return Model()
    monkeypatch.setattr(speech_service, 'load_pocket', load)
    return calls


def test_pocket_discovery_drives_prefixed_synthesis(tmp_path, local_model):
    config = ComputeSettings(tts={'voices': ['anna', 'juergen']})
    path = '/proxy/api/v1/compute/tts/models'
    with TestClient(create_compute_app(config, config_path=tmp_path / 'config.json'), root_path='/proxy') as client:
        response = client.get(path)
        assert response.headers['cache-control'] == 'no-store'
        card, = response.json()['data']
        assert card['id'] == card['engine'] == 'pocket-tts'
        assert card['object'] == 'model' and card['task'] == 'text-to-speech'
        assert card['default_voice'] == 'juergen' and card['default_language'] == 'de'
        assert card['voices'] == {'anna': 'anna', 'juergen': 'juergen'}
        assert card['language_mode'] == 'voice' and card['voice_languages'] == {'anna': 'en', 'juergen': 'de'}
        assert card['languages'] == {'de': 'German', 'en': 'English'}
        assert card['response_formats'] == ['mp3', 'wav', 'pcm'] and card['default_response_format'] == 'mp3'
        assert (card['sample_rate_hz'], card['channels'], card['pcm_encoding']) == (24000, 1, 's16le')
        assert card['endpoints'] == {'speech': '/proxy/api/v1/compute/tts/audio/speech',
                                     'realtime_client_secrets': '/proxy/v1/realtime/client_secrets', 'realtime': '/proxy/v1/realtime'}
        assert card['is_default'] and card['aliases'] == ['tts-1']
        assert card == client.get(path + '/tts-1').json()
        assert not card['loaded'] and not local_model
        for other in ['small', 'smart', 'whisper-1', 'chatterbox-multilingual', 'piper/no-such-model']:
            assert client.get(path + '/' + other).status_code == 404
        voice = next(v for v, lang in card['voice_languages'].items() if lang == 'en')
        response = client.post(card['endpoints']['speech'], json={
            'model': card['id'], 'voice': voice, 'input': 'Hello.', 'response_format': 'pcm'})
        assert response.content == audio()[44:]
        assert ('generate', 'anna', 'Hello.') in local_model
        after = client.get(path + '/' + card['id']).json()
        assert after['loaded'] and after['loaded_language'] == 'en'


@pytest.mark.parametrize('voice,expected_voice', [('marin', 'juergen'), ('anna', 'anna')])
def test_builder_realtime_mints_origin_bound_secret_and_streams_pcm(local_model, voice, expected_voice):
    app = app_for(lambda req: pytest.fail('Unexpected provider request'), susi_api_key='client-key')
    headers = {'Origin': ORIGIN, 'Authorization': 'Bearer client-key'}
    with TestClient(app, root_path='/proxy') as client:
        secret_path = '/proxy' + REALTIME + '/client_secrets'
        assert client.options(secret_path, headers={'Origin': ORIGIN, 'Access-Control-Request-Method': 'POST',
            'Access-Control-Request-Headers': 'authorization,content-type'}).status_code == 200
        assert client.post(secret_path, json=builder_session(voice)).status_code == 401
        assert client.post(secret_path, headers={'Authorization': 'Bearer wrong'}, json=builder_session(voice)).status_code == 401
        secret = client.post(secret_path, headers=headers, json=builder_session(voice))
        assert secret.status_code == 200 and secret.headers['cache-control'] == 'no-store'
        assert secret.headers['access-control-allow-origin'] == '*'
        protocols = ['realtime', 'openai-insecure-api-key.' + secret.json()['value']]
        url = '/proxy' + REALTIME + '?model=pocket-tts'
        with pytest.raises(WebSocketDisconnect):
            with client.websocket_connect(url, headers={'Origin': 'https://another.example'}, subprotocols=protocols):
                pytest.fail('The browser origin must match the issued secret.')
        with client.websocket_connect(url, headers={'Origin': ORIGIN}, subprotocols=protocols) as socket:
            assert socket.accepted_subprotocol == 'realtime'
            assert socket.receive_json()['type'] == 'session.created'
            socket.send_json(builder_narration())
            assert socket.receive_json()['type'] == 'response.created'
            chunks = []
            while (event := socket.receive_json())['type'] == 'response.output_audio.delta':
                chunk = base64.b64decode(event['delta'], validate=True)
                assert 0 < len(chunk) <= 16384 and len(chunk) % 2 == 0
                chunks.append(chunk)
            assert event['type'] == 'response.output_audio.done'
            done = socket.receive_json()
            assert done['type'] == 'response.done' and done['response']['status'] == 'completed'
        assert b''.join(chunks) == audio()[44:]
        assert ('voice', expected_voice) in local_model
        assert client.get('/proxy' + COUNTS).json()['active_connections'] == 0
        with pytest.raises(WebSocketDisconnect):
            with client.websocket_connect(url, headers={'Origin': ORIGIN}, subprotocols=protocols):
                pytest.fail('The client secret is single-use.')


def test_published_realtime_examples_stream_audio_anonymously(local_model):
    with TestClient(app_for(lambda req: pytest.fail('Unexpected provider request'))) as client:
        paths = client.get('/api/v1/compute/openapi.json').json()['paths']
        grant_path = REALTIME + '/client_secrets'
        operation = paths[grant_path]['post']
        session = operation['requestBody']['content']['application/json']['example']
        contract = operation['x-websocket']
        grant = client.post(grant_path, json=session)
        assert grant.status_code == 200
        protocols = [protocol.format(value=grant.json()['value']) for protocol in contract['subprotocols']]
        with client.websocket_connect(contract['path'], params={'model': session['session']['model']},
                                      subprotocols=protocols) as socket:
            assert socket.receive_json()['type'] == 'session.created'
            assert client.get('/api/v1/compute/monitoring/workload').json()['open_realtime_sessions'] == 1
            socket.send_json(contract['client-event-example'])
            pcm = bytearray()
            while (event := socket.receive_json())['type'] != 'response.done':
                assert event['type'] in contract['server-events'] and event['type'] != 'error', event
                if event['type'] == 'response.output_audio.delta':
                    pcm.extend(base64.b64decode(event['delta'], validate=True))
            assert pcm == audio()[44:]
        assert client.get('/api/v1/compute/monitoring/workload').json()['open_realtime_sessions'] == 0


@pytest.mark.parametrize('body', [None, {}, payload(model='phonon'), payload(model='unknown'), payload(input=' '),
    payload(input='a' * 4097), payload(input=1), payload(voice=''), payload(voice='bad\nvoice'),
    payload(response_format='mp3'), payload(stream_format='sse'), payload(speed=2), payload(speed=True),
    payload(instructions='quiet'), payload(stream=True)])
def test_invalid_requests_never_contact_servers(body):
    def unexpected(request):
        raise AssertionError('Invalid speech must not contact providers.')
    with TestClient(app_for(unexpected)) as client:
        response = client.post(PATH, json=body)
    assert response.status_code == 400 and 'error' in response.json()


def wait(client):
    deadline = time.monotonic() + 3
    while time.monotonic() < deadline:
        value = client.get(CALIBRATION).json()
        Draft202012Validator(SNAPSHOT).validate(value)
        if value['run']['state'] != 'running':
            return value
        time.sleep(0.005)
    pytest.fail('Calibration did not finish.')


def test_speech_calibration_default_scope_order_metrics_voices_and_routing():
    class Clock:
        value = 10.0
        def __call__(self):
            return self.value
    clock, events, streams = Clock(), [], []
    def handler(request):
        if request.method == 'GET':
            return inventory()
        if request.url.path.endswith('/api/show'):
            return metadata()
        body = json.loads(request.content)
        assert request.url.path == OLLAMA_SPEECH_PATH  # Speech models never receive chat probes.
        events.append((request.url.host, body['input']))
        stream = AudioChunks(audio(unknown=True), clock=clock)
        streams.append(stream)
        return httpx.Response(200, stream=stream, headers={'Content-Type': 'audio/wav'})
    app = app_for(handler, small=[])
    calibration = app.state.calibration
    calibration.clock = clock
    with TestClient(app) as client:
        assert client.post(CALIBRATION).status_code == 202
        snapshot = wait(client)
        assert snapshot['run']['state'] == 'completed' and snapshot['run']['total_models'] == 2
        assert all('Hello.' in prompt for _, prompt in events[:2])
        assert all('speech test' in prompt for _, prompt in events[2:])
        for records in snapshot['results'].values():
            record = records['phonon:latest']
            assert record['task'] == 'speech' and record['available'] is True
            assert record['capabilities'] == {'forms': None, 'vision': None, 'thinking': None, 'speech': True}
            assert record['speech']['voices'] == ['default', 'Fréya']
            assert all(check['state'] == 'passed' for check in record['checks'].values())
            assert record['metrics']['ttfa_seconds'] == pytest.approx(.4)
            assert record['metrics']['duration_seconds'] == pytest.approx(1)
            assert record['metrics']['audio_duration_seconds'] == 2
            assert record['metrics']['real_time_factor'] == pytest.approx(.5)
            assert 'tokens_per_second' not in record['metrics']
    assert all(stream.closed for stream in streams)


@pytest.mark.parametrize('scope', [{}, {'scope': 'all'}, {'scope': 'all', 'models': ['phonon:latest']}])
def test_speech_scope_classification_and_bad_audio_never_run_speed(scope):
    calls = []
    def handler(request):
        if request.method == 'GET':
            return httpx.Response(200, json={'data': [{'id': 'phonon:latest'}]})
        if request.url.path.endswith('/api/show'):
            return metadata()
        calls.append(request.url.path)
        return httpx.Response(200, content=b'broken', headers={'Content-Type': 'audio/wav'})
    app = app_for(handler, endpoints=['first:11434'], small=[])
    with TestClient(app) as client:
        assert client.post(CALIBRATION, json=scope).status_code == 202
        record = wait(client)['results'][endpoint_id(app.state.calibration.chat.endpoints[0])]['phonon:latest']
    assert record['task'] == 'speech' and record['available'] is not True
    assert record['checks']['speed']['state'] == 'skipped'
    assert calls == [OLLAMA_SPEECH_PATH]


def test_wav_parser_rejects_truncation_and_accepts_unknown_stream_lengths():
    data = audio()
    assert wav_header(data[:40]) is None
    assert wav_duration(wav_header(data), len(data)) == 2
    assert wav_duration(wav_header(audio(unknown=True)), len(data)) == 2
    with pytest.raises(ValueError):
        wav_duration(wav_header(data), len(data) - 2)
    with pytest.raises(ValueError):
        wav_duration(wav_header(audio(unknown=True)), len(data) - 1)


def test_calibration_detects_unconfigured_speech_in_all_scope_and_accepts_configured_latest_filter():
    def handler(request):
        if request.method == 'GET':
            return httpx.Response(200, json={'data': [{'id': 'phonon:latest'}]})
        if request.url.path.endswith('/api/show'):
            return metadata()
        assert request.url.path == OLLAMA_SPEECH_PATH
        return httpx.Response(200, stream=AudioChunks(), headers={'Content-Type': 'audio/wav'})
    for speech, body in [([], {'scope': 'all'}), (['phonon'], {'models': ['phonon:latest']})]:
        app = app_for(handler, speech=speech, small=[], endpoints=['first:11434'])
        with TestClient(app) as client:
            assert client.post(CALIBRATION, json=body).status_code == 202
            record = next(iter(next(iter(wait(client)['results'].values())).values()))
            assert record['task'] == 'speech' and record['capabilities']['speech'] is True
            if speech:
                assert client.post(CALIBRATION, json={'scope': 'all', 'models': ['phonon', 'phonon:latest']}).status_code == 422


def test_calibration_cancellation_releases_shared_speech_reservation_and_closes_audio():
    class Blocked(httpx.AsyncByteStream):
        closed = False
        async def __aiter__(self):
            await asyncio.Event().wait()
            yield b'never'
        async def aclose(self):
            self.closed = True
    stream = Blocked()
    def handler(request):
        if request.method == 'GET':
            return inventory()
        if request.url.path.endswith('/api/show'):
            return metadata()
        return httpx.Response(200, stream=stream, headers={'Content-Type': 'audio/wav'})
    with TestClient(app_for(handler, endpoints=['first:11434'], small=[])) as client:
        assert client.post(CALIBRATION).status_code == 202
        deadline = time.monotonic() + 2
        while time.monotonic() < deadline:
            result = client.get(CALIBRATION).json()
            if result['run']['current'] and result['run']['current']['step'] == 'speech':
                break
            time.sleep(.005)
        else:
            pytest.fail('No speech probe started.')
        counts = client.get(COUNTS).json()
        assert counts['active_connections'] == 1 and counts['endpoints'][0]['models'] == {'phonon:latest': 1}
        assert client.delete(CALIBRATION).json()['run']['state'] == 'cancelled'
        assert client.get(COUNTS).json()['active_connections'] == 0
        assert stream.closed


def test_speech_contract_assets_and_metadata_reads_are_inert():
    app = app_for(lambda request: pytest.fail('Snapshot and page loading must never contact Ollama.'))
    with TestClient(app) as client:
        assert client.get('/api/v1/compute/capabilities').json()['tasks'] == ['chat', 'transcription', 'speech']
        page = client.get('/')
        assert "media-src 'self' blob:" in page.headers['content-security-policy']
        assert client.get('/api/v1/compute/tts.js').status_code == 200
        snapshot = client.get(CALIBRATION).json()
        assert snapshot['speech_models'] == [{'name': 'phonon', 'voice': 'default'}]
        assert snapshot['results'] == {} and snapshot['run'] is None
        assert client.post(PATH, content='broken', headers={'Content-Type': 'application/json'}).status_code == 422
    spec = app.openapi()['paths'][PATH]['post']
    assert set(spec['responses']['200']['content']) == {'audio/wav'}
    assert spec['requestBody']['content']['application/json']['schema']['properties']['response_format']['default'] == 'wav'


def test_mixed_chat_and_speech_calibration_finishes_all_features_before_speed():
    events = []
    def handler(request):
        if request.method == 'GET':
            return inventory()
        if request.url.path.endswith('/api/show'):
            return metadata()
        body = json.loads(request.content)
        if request.url.path == OLLAMA_SPEECH_PATH:
            events.append('speed' if 'The speech test' in body['input'] else 'feature')
            return httpx.Response(200, stream=AudioChunks(), headers={'Content-Type': 'audio/wav'})
        events.append('speed' if body['stream'] else 'feature')
        if body['stream']:
            return httpx.Response(200, content=(
                b'data: {"choices":[{"delta":{"content":"one two"},"finish_reason":"stop"}]}\n\n'
                b'data: {"choices":[],"usage":{"completion_tokens":2}}\n\ndata: [DONE]\n\n'),
                headers={'Content-Type': 'text/event-stream'})
        reply = {'content': '42', 'reasoning_content': 'A short calculation.'}
        if 'response_format' in body:
            reply['content'] = '{"mood":"angry"}'
        return httpx.Response(200, json={'choices': [{'message': reply}]})
    with TestClient(app_for(handler, endpoints=['first:11434'])) as client:
        assert client.post(CALIBRATION).status_code == 202
        result = wait(client)
        assert result['run']['state'] == 'completed' and result['run']['completed_models'] == 2
        assert events.count('speed') == 2
        assert max(index for index, kind in enumerate(events) if kind == 'feature') < events.index('speed')
        assert client.get(COUNTS).json()['active_connections'] == 0


def test_local_formats_and_configured_voices(local_model, tmp_path):
    path = tmp_path / 'config.json'
    path.write_text(json.dumps({'compute': {'tts': {'endpoints': [{'url': 'https://unused.invalid/v1'}],
                                                   'models': [{'name': 'old'}]}}}))
    app = create_compute_app(config_path=path, chat_transport=httpx.MockTransport(lambda req: pytest.fail('Unexpected upstream')))
    config = '/api/v1/compute/configuration/tts'
    with TestClient(app) as client:
        original = client.get(config).json()
        assert original['synthesis']['default_voice'] == 'juergen'
        assert 'endpoints' not in original and local_model == []
        edit = {'revision': original['revision'], 'synthesis': {'voices': ['alba', 'anna'], 'default_voice': 'anna'}}
        assert client.put(config, json=edit).status_code == 200
        assert client.put(config, json=edit).status_code == 409
        for model, fmt, voice in [('pocket-tts', 'wav', 'anna'), ('tts-1', 'pcm', 'alba'), ('pocket-tts', 'mp3', 'anna')]:
            data = payload(model=model)
            if fmt != 'mp3':
                data.update(voice=voice, response_format=fmt)
            result = client.post('/v1/audio/speech', json=data)
            assert result.status_code == 200
            if fmt == 'mp3':
                assert result.headers['content-type'] == 'audio/mpeg' and result.content.startswith(b'ID3')
            elif fmt == 'pcm':
                assert result.content == audio()[44:]
            else:
                assert result.content == audio(unknown=True)
            assert ('generate', voice, data['input']) in local_model
        assert local_model.count(('load', 'english')) == 1
        assert local_model.count(('voice', 'anna')) == 1
        assert client.post(PATH, json=payload()).content == audio(unknown=True)
        for name in ('juergen', '/tmp/voice', 'https://invalid.test'):
            assert client.post(PATH, json=payload(voice=name)).status_code == 400
        assert client.get('/api/v1/compute/monitoring/tts').json()['loaded_language'] == 'english'
    with TestClient(create_compute_app(config_path=path)) as client:
        assert client.get(config).json()['synthesis'] == {'enabled': True, 'pocket_enabled': True, 'default_model': 'pocket-tts',
            'piper_models': {}, 'default_voice': 'anna', 'voices': ['alba', 'anna'], 'chatterbox_enabled': False,
            'chatterbox_language': 'de', 'chatterbox_voice': 'builtin'}
        assert client.post(PATH, json=payload()).content == audio(unknown=True)


def test_disabled_and_model_load_failure(monkeypatch):
    with TestClient(create_compute_app(ComputeSettings(tts={'enabled': False}))) as client:
        assert client.post(PATH, json=payload()).status_code == 503
        assert client.post(REALTIME + '/client_secrets', json=builder_session()).status_code == 503
    def unavailable(language):
        raise OSError('Model download failed.')
    monkeypatch.setattr(speech_service, 'load_pocket', unavailable)
    with TestClient(create_compute_app(ComputeSettings())) as client:
        for _ in range(2):
            assert client.post(PATH, json=payload()).json()['error']['code'] == 'voice_unavailable'
        assert narrate_with_builder(client)['code'] == 'voice_unavailable'


def test_offline_bundle_installation_and_voice_loading(tmp_path, monkeypatch, local_model):
    import zipfile
    from pocket_tts import TTSModel
    config_path = tmp_path / 'config.json'
    app = create_compute_app(ComputeSettings(susi_api_key='operator', tts={'default_voice': 'alba'}), config_path=config_path)
    path = '/api/v1/compute/configuration/tts'
    bundle = path + '/bundles/english'
    auth = {'Authorization': 'Bearer operator'}
    def packed(names):
        data = io.BytesIO()
        with zipfile.ZipFile(data, 'w') as archive:
            for name in names:
                archive.writestr(name, b'test data')
        return data.getvalue()
    valid = packed(['model.safetensors', 'tokenizer.json', 'voices/anna.safetensors'])
    with TestClient(app) as client:
        assert client.put(bundle, content=valid).status_code == 401
        assert client.put(bundle, content=valid, headers={**auth, 'Origin': 'https://other.invalid'}).status_code == 403
        assert client.put(bundle, content=packed(['../untrusted']), headers=auth).status_code == 422
        assert client.get(path).json()['installed'] == {}
        assert client.put(bundle, content=valid, headers=auth).status_code == 201
        assert client.put(bundle, content=valid, headers=auth).status_code == 409
        assert client.get(path).json()['installed'] == {'english': ['anna']}
        folder = tmp_path / 'pocket-models/english'
        def load(config):
            from pathlib import Path
            recipe = json.loads(Path(config).read_text())
            assert recipe['weights_path'] == str(folder / 'model.safetensors')
            assert recipe['flow_lm']['lookup_table']['tokenizer_path'] == str(folder / 'tokenizer.json')
            return speech_service.load_pocket('offline')
        monkeypatch.setattr(TTSModel, 'load_model', load)
        response = client.post(PATH, json=payload(voice='anna'))
        assert response.content == audio(unknown=True)
        assert ('voice', folder / 'voices/anna.safetensors') in local_model
        card = client.get('/api/v1/compute/tts/models/pocket-tts').json()
        assert 'anna' in card['voices'] and 'alba' not in card['voices']
        assert card['default_voice'] is None and card['default_voice_aliases'] == []
        missing = client.post(PATH, json=payload(voice='alba'))
        assert missing.status_code == 503 and 'alba' in missing.json()['error']['message']


@pytest.mark.parametrize(('previous', 'expected', 'enabled'), [
    ({'default_model': 'pocket-tts'}, 'pocket-tts', True),
    ({'default_model': 'neutts-nano-german'}, 'pocket-tts', True),
    ({'default_model': 'neutts-nano-german', 'pocket_enabled': False,
      'piper_models': {'de_DE-thorsten-high': 0}}, 'piper/de_DE-thorsten-high', True),
    ({'default_model': 'neutts-nano-german', 'pocket_enabled': False,
      'chatterbox_enabled': True}, 'chatterbox-multilingual', True),
    ({'default_model': 'neutts-nano-german', 'pocket_enabled': False}, 'pocket-tts', False),
])
def test_retired_synthesizer_configuration(tmp_path, previous, expected, enabled):
    path = tmp_path / 'config.json'
    path.write_text(json.dumps({'compute': {'tts': {**previous, 'neutts_enabled': True}}}))
    with TestClient(create_compute_app(config_path=path)) as client:
        config = '/api/v1/compute/configuration/tts'
        snapshot = client.get(config).json()
        synthesis = snapshot['synthesis']
        assert synthesis['default_model'] == expected
        assert synthesis['enabled'] is enabled
        assert 'neutts_enabled' not in synthesis
        retired = 'neutts-nano-german'
        assert client.get('/api/v1/compute/tts/models/' + retired).status_code == 404
        assert retired not in [row['id'] for row in client.get('/api/v1/compute/tts/models').json()['data']]
        edit = {'revision': snapshot['revision'], 'synthesis': {**synthesis, 'neutts_enabled': True}}
        assert client.put(config, json=edit).status_code == 422


def test_http_and_realtime_update_same_model_throughput(local_model):
    with TestClient(create_compute_app(ComputeSettings())) as client:
        path = '/api/v1/compute/monitoring/performance'
        assert client.get(path).json()['tts']['pocket-tts']['samples'] == 0
        assert client.post('/v1/audio/speech', json=payload(model='tts-1', response_format='wav')).is_success
        assert narrate_with_builder(client) == audio()[44:]
        metric = client.get(path).json()['tts']['pocket-tts']
        assert metric['samples'] == 2 and metric['value'] > 0 and metric['updated_at']


def test_synthesized_audio_is_archived_as_delivered(local_model):
    base = '/api/v1/compute/monitoring/access/tts'
    with TestClient(create_compute_app(), base_url='http://localhost', client=('127.0.0.1', 42)) as client:
        response = client.post('/v1/audio/speech', json=payload(response_format='pcm'))
        assert response.status_code == 200 and len(response.content) > 65536
        pcm = narrate_with_builder(client)
        page = client.get(base).json()
        rows = {r['path']: r for r in page['operations']}
        for path in ('/v1/audio/speech', REALTIME):
            row = rows[path]
            assert row['model'] == 'pocket-tts/german/juergen'
            stored = client.get(f'{base}/{page["day"]}/{row["id"]}/response')
            assert stored.status_code == 200
            if path == REALTIME:
                frames = [json.loads(line) for line in stored.content.splitlines()]
                events = [json.loads(frame['text']) for frame in frames if frame['type'] == 'websocket.send']
                chunks = [base64.b64decode(event['delta']) for event in events if event['type'] == 'response.output_audio.delta']
                assert b''.join(chunks) == pcm
            else:
                assert stored.content == response.content
