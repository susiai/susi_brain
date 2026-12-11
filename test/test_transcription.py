"""Exercise local Whisper configuration, inference, and the Builder upload route."""

import io
import json
from pathlib import Path
import shutil
import subprocess
import types
import time
import wave

import httpx
import pytest
from fastapi.testclient import TestClient

from src.config import ComputeSettings
from src.main import create_compute_app

pytestmark = pytest.mark.usefixtures('cpu_speech_runtime', 'local_stt_doubles')


def wav_bytes(channels=1):
    output = io.BytesIO()
    with wave.open(output, 'wb') as stream:
        stream.setnchannels(channels)
        stream.setsampwidth(2)
        stream.setframerate(16000)
        stream.writeframes(b'\0\0' * 16000 * channels)
    return output.getvalue()


CONFIG = '/api/v1/compute/configuration/stt'
BASE = '/api/v1/compute/stt'


def select_models(client, models):
    return client.put(CONFIG, json={'revision': client.get(CONFIG).json()['revision'], 'models': models})


def await_restored(client, models):
    for _ in range(100):
        if [m['id'] for m in client.get(BASE + '/models').json()['data']] == models:
            return
        time.sleep(.02)
    pytest.fail('The selected transcription models were not restored.')


def test_service_catalogues_and_exact_model_dispatch(monkeypatch):
    import whisper
    calls = []
    def load(name, *, device):
        calls.append(name)
        return types.SimpleNamespace(transcribe=lambda samples, **opts: {'text': name})
    monkeypatch.setattr(whisper, 'load_model', load)
    with TestClient(create_compute_app(), root_path='/proxy', base_url='https://testserver/proxy/') as client:
        names = ['large-v3', 'tiny.en', 'small']
        assert client.get(BASE + '/models').json()['data'] == []
        assert select_models(client, names).json()['loaded'] == names
        def catalogue(path):
            return [row['id'] for row in client.get(path + '/models').json()['data']]
        assert catalogue('/v1') == ['small', 'smart']
        assert catalogue(BASE) == names
        assert catalogue('/api/v1/compute/tts') == ['pocket-tts']
        for name in names + names[::-1]:
            response = client.post(BASE + '/audio/transcriptions', files={'file': wav_bytes()}, data={'model': name})
            assert response.json() == {'text': name}
        assert calls == names
        assert select_models(client, names[1:]).json()['loaded'] == names[1:]
        for name in ('large-v3', 'whisper-1', 'smart', 'pocket-tts'):
            assert client.post(BASE + '/audio/transcriptions', files={'file': wav_bytes()}, data={'model': name}).status_code == 400
        assert select_models(client, []).is_success and catalogue(BASE) == []


def test_audio_missing_file_keeps_original_error():
    settings = ComputeSettings()
    with TestClient(create_compute_app(settings)) as client:
        response = client.post('/v1/audio/transcriptions')
    assert response.status_code == 400
    assert response.json()['error']['code'] == 'missing_file'


@pytest.mark.parametrize('root_path', ['', '/proxy'])
@pytest.mark.parametrize('container,codec,media', [('wav', 'pcm_s16le', 'audio/wav'),
    ('webm', 'libopus', 'audio/webm;codecs=opus'), ('m4a', 'aac', 'audio/mp4')])
def test_speech_files_and_browser_containers_use_the_existing_local_decoder(monkeypatch, tmp_path, root_path, container, codec, media):
    """Decode real audio containers while keeping model inference offline and mocked."""
    if not shutil.which('ffmpeg'):
        pytest.skip('FFmpeg is required for the local Whisper decoder.')
    import whisper
    file = tmp_path / ('speech.' + container)
    subprocess.run(['ffmpeg', '-nostdin', '-v', 'error', '-f', 'lavfi', '-i',
                    'sine=frequency=440:sample_rate=16000', '-t', '0.2', '-c:a', codec, str(file)], check=True)
    calls = []
    def transcribe(samples, **opts):
        assert len(samples) >= 3000 and abs(samples).max() > 0
        return {'text': 'Grüße aus dem Mikrofon. <b>Plain text</b>'}
    def model(name, *, device):
        calls.append(name)
        return types.SimpleNamespace(transcribe=transcribe)
    monkeypatch.setattr(whisper, 'load_model', model)
    with TestClient(create_compute_app(ComputeSettings()), root_path=root_path) as client:
        assert select_models(client, ['tiny']).is_success
        response = client.post(root_path + '/v1/audio/transcriptions',
            files={'file': (file.name, file.read_bytes(), media)}, data={'model': 'tiny'})
    assert response.status_code == 200
    assert response.json() == {'text': 'Grüße aus dem Mikrofon. <b>Plain text</b>'}
    assert calls == ['tiny']


def test_whisper_decode_failure_is_reported_to_builder(monkeypatch):
    if not shutil.which('ffmpeg'):
        pytest.skip('FFmpeg is required for the local Whisper decoder.')
    import whisper

    monkeypatch.setattr(whisper, 'load_model', lambda name, *, device: types.SimpleNamespace(transcribe=whisper.load_audio))
    with TestClient(create_compute_app()) as client:
        assert select_models(client, ['tiny']).is_success
        response = client.post('/v1/audio/transcriptions', files={'file': ('bad.webm', b'invalid', 'audio/webm')}, data={'model': 'tiny'})
    assert response.status_code == 400
    assert response.json()['error']['code'] == 'invalid_audio'


def test_legacy_configuration_serves_only_local_weights_and_reuses_them(monkeypatch, tmp_path):
    import whisper
    path = tmp_path / 'config.json'
    path.write_text(json.dumps({'compute': {
        'stt': {'endpoints': [{'url': 'https://retired.invalid', 'api_key': 'old'}], 'models': [{'name': 'old'}]},
        'builtin_transcription': {'smart': 'gpt-transcribe', 'small': 'tiny.en'}, 'openai_api_key': 'unused',
    }}))
    def unexpected_http(request):
        pytest.fail('Local transcription attempted a provider request.')
    calls = []
    def load(name, *, device):
        calls.append(name)
        return types.SimpleNamespace(transcribe=lambda samples, **opts: {'text': 'recognized locally'})
    monkeypatch.setattr(whisper, 'load_model', load)
    with TestClient(create_compute_app(config_path=path, chat_transport=httpx.MockTransport(unexpected_http))) as client:
        await_restored(client, ['tiny.en', 'base'])
        for model in ('tiny.en', 'base', 'tiny.en'):
            result = client.post('/v1/audio/transcriptions', files={'file': ('clip.wav', wav_bytes())},
                                 data={'model': model}, headers={'Authorization': 'Bearer caller-key'})
            assert result.json() == {'text': 'recognized locally'}
        config = client.get('/api/v1/compute/configuration/stt').json()
        assert 'endpoints' not in config and config['models'] == ['tiny.en', 'base']
    assert calls == ['tiny.en', 'base']


def test_install_select_and_serve_checkpoint(monkeypatch, tmp_path):
    import whisper
    from src.stt import configuration
    path = tmp_path / 'config.json'
    path.write_text(json.dumps({'compute': {'susi_api_key': 'operator'}}))
    config = '/api/v1/compute/configuration/stt'
    checkpoint = config + '/checkpoints/my-weights.pt'
    auth = {'Authorization': 'Bearer operator'}
    loaded = []
    def load(name, *, device):
        loaded.append(name)
        assert Path(name).read_bytes() == b'weights'
        return types.SimpleNamespace(transcribe=lambda samples, **opts: {'text': 'local'})
    monkeypatch.setattr(whisper, 'load_model', load)
    with TestClient(create_compute_app(config_path=path)) as client:
        initial = client.get(config).json()
        edit = {'revision': initial['revision'], 'models': ['my-weights.pt']}
        assert client.put(config, json=edit, headers=auth).status_code == 422
        assert client.put(checkpoint, content=b'weights').status_code == 401
        assert client.put(checkpoint, content=b'weights', headers={**auth, 'Origin': 'https://elsewhere.test'}).status_code == 403
        assert client.put(checkpoint, content=b'', headers=auth).status_code == 400
        monkeypatch.setattr(configuration, 'MAX_CHECKPOINT_BYTES', 8)
        assert client.put(checkpoint, content=b'oversized', headers=auth).status_code == 413
        assert client.get(config).json()['checkpoints'] == []
        assert client.put(checkpoint, content=b'weights', headers=auth).status_code == 201
        assert client.put(checkpoint, content=b'replace', headers=auth).status_code == 409
        assert client.get(config).json()['checkpoints'] == ['my-weights.pt']
        assert client.put(config, json=edit, headers=auth).is_success
        assert client.put(config, json=edit, headers=auth).status_code == 409
        assert loaded == [str(tmp_path / 'whisper-models/my-weights.pt')]
    with TestClient(create_compute_app(config_path=path)) as client:
        await_restored(client, ['my-weights.pt'])
        result = client.post('/v1/audio/transcriptions', files={'file': ('clip.wav', wav_bytes())},
                             data={'model': 'my-weights.pt'})
        assert result.json() == {'text': 'local'}
        assert client.get('/api/v1/compute/monitoring/stt').json()['loaded'] == ['my-weights.pt']
        assert loaded == [str(tmp_path / 'whisper-models/my-weights.pt')] * 2


def test_whisper_formats_and_options(monkeypatch):
    import whisper
    calls = []
    def transcribe(samples, **options):
        calls.append(options)
        return {'text': 'hello', 'language': 'en', 'segments': [
            {'start': 0.0, 'end': 0.9, 'text': ' hello', 'words': [{'start': 0.1, 'end': 0.5, 'word': ' hello'}]}]}
    monkeypatch.setattr(whisper, 'load_model', lambda name, *, device: types.SimpleNamespace(transcribe=transcribe))
    with TestClient(create_compute_app(ComputeSettings())) as client:
        assert select_models(client, ['tiny']).is_success
        def post(**fields):
            return client.post('/v1/audio/transcriptions', data={'model': 'tiny', **fields},
                               files={'file': ('clip.wav', wav_bytes())})
        verbose = post(response_format='verbose_json', language='en', prompt='greeting', temperature='0.2',
                       **{'timestamp_granularities[]': ['word', 'segment']}).json()
        assert calls == [dict(initial_prompt='greeting', temperature=0.2, language='en', word_timestamps=True, fp16=False)]
        assert verbose['duration'] == 1 and verbose['segments'][0]['start'] == 0
        assert verbose['words'] == [{'start': 0.1, 'end': 0.5, 'word': ' hello'}]
        assert post(response_format='text').text == 'hello'
        assert post(response_format='srt').text == '1\n00:00:00,000 --> 00:00:00,900\nhello\n\n'
        assert post(response_format='vtt').text.startswith('WEBVTT\n\n00:00:00.000 --> 00:00:00.900')
        assert post(response_format='diarized_json').status_code == 400
        assert post(language='unknown').status_code == 400
        assert post(model='/tmp/private.pt').status_code == 400
        assert post(**{'timestamp_granularities[]': 'word'}).status_code == 400


def test_checkpoint_load_failure_can_be_retried(monkeypatch):
    import whisper
    def load(name, *, device):
        if name == 'base':
            raise RuntimeError('invalid weights')
        return types.SimpleNamespace(transcribe=lambda samples, **opts: {'text': 'ok'})
    monkeypatch.setattr(whisper, 'load_model', load)
    with TestClient(create_compute_app(ComputeSettings())) as client:
        assert select_models(client, ['tiny']).is_success
        original = client.get(CONFIG).json()
        result = select_models(client, ['base'])
        assert result.status_code == 503 and result.json()['code'] == 'model_unavailable'
        failed = client.get(CONFIG).json()
        assert failed == original | {'errors': {'base': result.json()['detail']}}
        assert failed['progress'] == {}
        monkeypatch.setattr(whisper, 'load_model', lambda name, *, device: types.SimpleNamespace(transcribe=lambda samples, **opts: {'text': name}))
        assert select_models(client, ['base']).json()['errors'] == {}
        assert client.post(BASE + '/audio/transcriptions', files={'file': wav_bytes()}, data={'model': 'base'}).json() == {'text': 'base'}


def test_concurrent_requests_share_model_and_configuration_edits_apply_to_new_requests(monkeypatch, tmp_path):
    import asyncio
    import threading
    import whisper
    entered, finish = threading.Event(), threading.Event()
    calls = []

    def load(name, *, device):
        calls.append(name)
        def transcribe(samples, **opts):
            if name == 'base':
                entered.set()
                assert finish.wait(5)
            return {'text': name}
        return types.SimpleNamespace(transcribe=transcribe)
    monkeypatch.setattr(whisper, 'load_model', load)
    app = create_compute_app(ComputeSettings(), config_path=tmp_path / 'config.json')

    async def scenario():
        async with app.router.lifespan_context(app), httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url='http://brain.test') as client:
            async def select(names):
                revision = (await client.get(CONFIG)).json()['revision']
                return await client.put(CONFIG, json={'revision': revision, 'models': names})
            assert (await select(['base'])).is_success
            def post(model):
                return client.post('/v1/audio/transcriptions', files={'file': ('clip.wav', wav_bytes())},
                                   data={'model': model})
            pending = asyncio.create_task(post('base'))
            try:
                assert await asyncio.to_thread(entered.wait, 5)
                monitor = (await client.get('/api/v1/compute/monitoring/stt')).json()
                assert monitor['busy'] and monitor['loaded'] == ['base']
                updated = await select(['tiny'])
                assert updated.is_success
            finally:
                finish.set()
            assert (await pending).json() == {'text': 'base'}
            assert [r.json() for r in await asyncio.gather(post('tiny'), post('tiny'))] == [{'text': 'tiny'}] * 2
            assert calls == ['base', 'tiny']
    asyncio.run(scenario())

@pytest.mark.parametrize('wrapped', [True, False])
def test_install_vosk_archive(tmp_path, wrapped, monkeypatch):
    import zipfile
    import vosk
    def packed(names):
        data = io.BytesIO()
        with zipfile.ZipFile(data, 'w') as archive:
            for name in names:
                archive.writestr(name, b'test weights')
        return data.getvalue()
    app = create_compute_app(ComputeSettings(susi_api_key='operator'), config_path=tmp_path / 'config.json')
    path = CONFIG + '/vosk/german'
    auth = {'Authorization': 'Bearer operator'}
    loaded = []
    monkeypatch.setattr(vosk, 'Model', lambda path: loaded.append(path) or object())
    with TestClient(app) as client:
        for files in (['../escape'], ['am/final.mdl', '../escape'], ['invalid.txt']):
            assert client.put(path, content=packed(files), headers=auth).status_code == 422
        assert client.get(CONFIG).json()['vosk_models'] == []
        prefix = 'original-name/' if wrapped else ''
        archive = packed([prefix + 'am/final.mdl', prefix + 'conf/model.conf'])
        assert client.put(path, content=archive).status_code == 401
        assert client.put(path, content=archive, headers=auth).status_code == 201
        assert client.put(path, content=archive, headers=auth).status_code == 409
        snapshot = client.get(CONFIG).json()
        assert snapshot['vosk_models'] == ['vosk/german'] and snapshot['loaded'] == []
        edit = {'revision': snapshot['revision'], 'models': ['vosk/german']}
        assert client.put(CONFIG, json=edit, headers=auth).json()['loaded'] == ['vosk/german']
        assert loaded == [str(tmp_path / 'vosk-models/german')]


def test_restore_advertises_successful_models_even_when_other_weights_fail(tmp_path, monkeypatch):
    def load(self, name):
        if name == 'missing.pt':
            raise FileNotFoundError(name)
        return object()
    monkeypatch.setattr('src.stt.local.ModelFiles.load', load)
    app = create_compute_app(ComputeSettings(stt=['missing.pt', 'tiny']), config_path=tmp_path / 'config.json')
    with TestClient(app) as client:
        await_restored(client, ['tiny'])
        snapshot = client.get(CONFIG).json()
        assert snapshot['loaded'] == ['tiny'] and 'missing.pt' in snapshot['errors']
        assert client.post(BASE + '/audio/transcriptions', files={'file': wav_bytes()}, data={'model': 'missing.pt'}).status_code == 503


def test_stale_load_cannot_publish_after_another_configuration_save(tmp_path, monkeypatch):
    import asyncio
    import threading
    started, release = threading.Event(), threading.Event()

    def load(self, name):
        started.set()
        assert release.wait(5)
        return object()

    monkeypatch.setattr('src.stt.local.ModelFiles.load', load)
    app = create_compute_app(ComputeSettings(), config_path=tmp_path / 'config.json')

    async def exercise():
        async with app.router.lifespan_context(app), httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url='http://brain.test') as client:
            revision = (await client.get(CONFIG)).json()['revision']
            pending = asyncio.create_task(client.put(CONFIG, json={'revision': revision, 'models': ['tiny']}))
            try:
                assert await asyncio.to_thread(started.wait, 5)
                assert (await client.get(BASE + '/models')).json()['data'] == []
                edit = {'revision': revision, 'synthesis': {'enabled': False}}
                assert (await client.put('/api/v1/compute/configuration/tts', json=edit)).is_success
                assert (await client.get('/api/v1/compute/tts/models')).json()['data'] == []
            finally:
                release.set()
            assert (await pending).status_code == 409
            assert (await client.get(BASE + '/models')).json()['data'] == []
            assert (await client.get(CONFIG)).json()['models'] == []
    asyncio.run(exercise())


@pytest.mark.parametrize('device_aware', [False, True])
def test_installed_asr_engine_is_discovered_and_served_by_its_own_id(monkeypatch, tmp_path, device_aware):
    class Provider:
        def available_models(self, directory):
            assert directory == tmp_path / 'stt-models/acme'
            return ['german/meeting-v2']

        def load_model(self, directory, name):
            assert name == 'german/meeting-v2'
            return types.SimpleNamespace(transcribe=lambda samples, **opts: {'text': 'Guten Morgen.'})

    if device_aware:
        def load_on_device(self, directory, name, *, device):
            assert device == 'cpu'
            return self.load_model(directory, name)
        Provider.load_model_on_device = load_on_device

    entry = types.SimpleNamespace(name='acme', load=Provider)
    monkeypatch.setattr('src.stt.extensions.entry_points', lambda **kwargs: [entry])
    with TestClient(create_compute_app(ComputeSettings(), config_path=tmp_path / 'config.json')) as client:
        name = 'acme/german/meeting-v2'
        assert client.get(CONFIG).json()['engine_models'] == {'acme': [name]}
        assert select_models(client, [name]).json()['loaded'] == [name]
        assert [row['id'] for row in client.get(BASE + '/models').json()['data']] == [name]
        response = client.post(BASE + '/audio/transcriptions', data={'model': name}, files={'file': wav_bytes()})
        assert response.json() == {'text': 'Guten Morgen.'}
        assert select_models(client, ['acme/../outside']).status_code == 422


@pytest.mark.parametrize('startup', [False, True])
def test_per_model_progress_during_restore_and_apply(tmp_path, monkeypatch, startup):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    names = ['tiny', 'base']
    entered = {name: Event() for name in names}
    release = {name: Event() for name in names}

    def load(self, name):
        entered[name].set()
        assert release[name].wait(10)
        return object()

    monkeypatch.setattr('src.stt.local.ModelFiles.load', load)
    app = create_compute_app(ComputeSettings(stt=names if startup else []), config_path=tmp_path / 'config.json')
    with TestClient(app) as client, ThreadPoolExecutor(1) as pool:
        def check(loading, progress, loaded):
            for path in (CONFIG, '/api/v1/compute/monitoring/stt'):
                snapshot = client.get(path).json()
                assert snapshot['models'] == (names if startup else [])
                assert snapshot['progress'] == progress and snapshot['loading'] == loading
                assert snapshot['loaded'] == loaded
            assert [card['id'] for card in client.get(BASE + '/models').json()['data']] == loaded
        edit = None if startup else pool.submit(select_models, client, names)
        try:
            assert entered['tiny'].wait(5)
            check('tiny', {'tiny': 'loading', 'base': 'queued'}, [])
            revision = client.get(CONFIG).json()['revision']
            blocked = client.patch(CONFIG, json={'revision': revision, 'model': 'small', 'action': 'load'})
            assert blocked.status_code == 409 and blocked.json()['code'] == 'model_change_active'
            release['tiny'].set()
            assert entered['base'].wait(5)
            if startup:
                check('base', {'base': 'loading'}, ['tiny'])
            else:
                check('base', {'tiny': 'staged', 'base': 'loading'}, [])
        finally:
            for gate in release.values():
                gate.set()
        if edit:
            assert edit.result(timeout=5).is_success
        await_restored(client, names)
        view = client.get(CONFIG).json()
        assert view['models'] == names and view['progress'] == {} and view['loading'] is None


@pytest.mark.parametrize('slots,expected', [({}, []), ({'smart': 'large-v3'}, ['large-v3']), ({'small': 'tiny.en'}, ['tiny.en'])])
def test_legacy_partial_selection_only_restores_configured_slots(slots, expected):
    assert ComputeSettings(builtin_transcription=slots).stt.root == expected


def test_individual_actions_preserve_unrelated_failed_models(tmp_path, monkeypatch):
    calls = []

    def load(self, name):
        calls.append(name)
        if name == 'missing.pt':
            raise FileNotFoundError(name)
        return object()

    monkeypatch.setattr('src.stt.local.ModelFiles.load', load)
    app = create_compute_app(ComputeSettings(stt=['missing.pt', 'tiny'], susi_api_key='key'),
                             config_path=tmp_path / 'config.json')
    with TestClient(app) as client:
        await_restored(client, ['tiny'])
        snapshot = client.get(CONFIG).json()
        edit = {'revision': snapshot['revision'], 'action': 'load', 'model': 'base'}
        auth = {'Authorization': 'Bearer key'}
        assert client.patch(CONFIG, json=edit).status_code == 401
        result = client.patch(CONFIG, json=edit, headers=auth).json()
        assert result['models'] == ['missing.pt', 'tiny', 'base']
        assert result['loaded'] == ['tiny', 'base'] and result['errors'] == snapshot['errors']
        assert client.patch(CONFIG, json=edit | {'action': 'unload'}, headers=auth).status_code == 409
        for model in ['tiny', 'missing.pt']:
            result = client.patch(CONFIG, headers=auth, json={
                'revision': result['revision'], 'action': 'unload', 'model': model}).json()
        assert result['models'] == result['loaded'] == ['base']
        assert result['errors'] == {}
        assert calls == ['missing.pt', 'tiny', 'base']


def test_audio_throughput_uses_decoded_duration_for_plain_text(monkeypatch):
    import whisper
    from src.stt import worker_process

    times = iter([1., 1.25, 2., 2.5])
    monkeypatch.setattr(worker_process, 'time', types.SimpleNamespace(monotonic=lambda: next(times)))
    monkeypatch.setattr(whisper, 'load_model', lambda *a, **k: types.SimpleNamespace(transcribe=lambda *a, **k: {'text': 'ok'}))
    with TestClient(create_compute_app(ComputeSettings())) as c:
        assert select_models(c, ['tiny']).is_success
        body = {'model': 'tiny', 'response_format': 'text'}
        assert c.post('/v1/audio/transcriptions', files={'file': wav_bytes()}, data=body).text == 'ok'
        assert c.post(BASE + '/audio/transcriptions', files={'file': wav_bytes()}, data=body).text == 'ok'
        metric = c.get('/api/v1/compute/monitoring/performance').json()['stt']['tiny']
        assert metric['samples'] == 2 and metric['value'] == pytest.approx(3.8)
