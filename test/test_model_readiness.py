"""Model readiness across configuration, real inference paths, and recovery."""

import httpx
import pytest
from fastapi.testclient import TestClient

from src.config import ComputeSettings
from src.main import create_compute_app
from src.shared.http.errors import ServiceError
from src.shared.http.upstream import proxy_error
from src.tts.speech_service import PocketEngine

BASE = '/api/v1/compute'
READY = BASE + '/health/ready/'
CONFIG = BASE + '/configuration/tts'


def test_unavailable_default_is_visible_without_affecting_process_health(tmp_path, monkeypatch):
    monkeypatch.setattr('src.tts.chatterbox.ChatterboxEngine.runtime_installed', lambda self: False)
    settings = ComputeSettings(tts={'chatterbox_enabled': True, 'default_model': 'chatterbox-multilingual'})
    with TestClient(create_compute_app(settings, config_path=tmp_path / 'config.json')) as client:
        assert client.get(BASE + '/health/ready').status_code == 200
        response = client.get(READY + 'tts')
        assert response.status_code == 503
        report = response.json()
        assert report['selectors'] == {'tts-1': 'unavailable'}
        rows = {r['id']: r for r in report['models']}
        assert rows['chatterbox-multilingual']['runtime'] == 'missing'
        scoped = client.get(READY + 'tts', params={'model': 'tts-1'})
        assert scoped.status_code == 503 and scoped.json()['models'] == [rows['chatterbox-multilingual']]
        assert client.get(READY + 'tts', params={'model': 'smart'}).status_code == 404
        assert rows['pocket-tts']['last_inference'] is None
        assert report == client.get(CONFIG).json()['readiness'] == client.get(BASE + '/monitoring/tts').json()['readiness']
        assert client.get(READY + 'stt').json()['status'] == 'disabled'


def test_saved_voice_check_failure_recovery_and_default_change(tmp_path, monkeypatch, local_tts_doubles):
    outcome = 'fail'
    calls = []

    def generate(engine, text, voice, stop):
        calls.append(voice)
        if outcome == 'fail':
            raise ServiceError(503, 'voice_unavailable', 'Missing test weights.')
        yield b'\x00\x00' if outcome == 'silent' else b'\x00\x01'

    monkeypatch.setattr(PocketEngine, 'generate', generate)
    settings = ComputeSettings(susi_api_key='operator')
    with TestClient(create_compute_app(settings, config_path=tmp_path / 'config.json')) as client:
        saved = client.get(CONFIG).json()
        body, auth = {'revision': saved['revision']}, {'Authorization': 'Bearer operator'}
        assert saved['readiness']['models'][0]['status'] == 'unverified'
        assert client.post(CONFIG + '/check', json=body).status_code == 401
        assert client.post(CONFIG + '/check', json={'revision': 'stale'}, headers=auth).status_code == 409
        assert not calls
        for outcome, code in [('fail', 'voice_unavailable'), ('silent', 'silent_audio')]:
            checked = client.post(CONFIG + '/check', json=body, headers=auth).json()
            assert checked['status'] == 'unavailable'
            assert checked['last_inference']['code'] == code
        outcome = 'ok'
        checked = client.post(CONFIG + '/check', json=body, headers=auth).json()
        assert checked['status'] == 'ready' and checked['loaded']
        assert checked['last_inference']['success']
        assert client.get(READY + 'tts').status_code == 200
        assert client.get(BASE + '/tts/models/tts-1').json()['readiness'] == checked
        assert calls == ['juergen'] * 3
        changed = client.put(CONFIG, headers=auth, json=body | {'synthesis': saved['synthesis'] | {'default_voice': 'alba'}})
        assert changed.json()['readiness']['selectors']['tts-1'] == 'unverified'
        request = {'model': 'tts-1', 'input': 'Hello.', 'response_format': 'pcm'}
        assert client.post('/v1/audio/speech', json=request | {'voice': 'juergen'}).is_success
        assert client.get(READY + 'tts').status_code == 503
        assert client.post('/v1/audio/speech', json=request).is_success
        assert client.get(READY + 'tts').json()['selectors']['tts-1'] == 'ready'
        # Worker loss invalidates readiness even when its last successful check is retained.
        worker = client.app.state.speech.pocket_worker
        client.portal.call(worker.close)
        row = client.get(READY + 'tts').json()['models'][0]
        assert row['last_inference']['success'] and not row['loaded'] and row['status'] == 'unverified'


def test_stt_readiness_follows_loading_inference_error_and_retry(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock
    from starlette.responses import JSONResponse

    with TestClient(create_compute_app(ComputeSettings(), config_path=tmp_path / 'config.json')) as client:
        reg = client.app.state.transcription.registry
        client.app.state.settings.stt.root.append('tiny')
        reg.progress['tiny'] = 'loading'
        assert client.get(READY + 'stt').json()['status'] == 'loading'
        reg.progress.clear()
        reg.errors['tiny'] = 'Weights could not be opened.'
        assert client.get(READY + 'stt').json()['models'][0]['detail'] == reg.errors['tiny']
        reg.errors.clear()
        worker = SimpleNamespace(loaded=True, close=AsyncMock(), infer=AsyncMock())
        reg.models['tiny'] = worker
        assert client.get(READY + 'stt').json()['status'] == 'unverified'
        args = {'files': {'file': ('audio.wav', b'audio')}, 'data': {'model': 'tiny'}}
        worker.infer.return_value = proxy_error(503, 'model_failed', 'Unavailable')
        assert client.post('/v1/audio/transcriptions', **args).status_code == 503
        assert client.get(READY + 'stt').json()['models'][0]['last_inference']['success'] is False
        worker.infer.return_value = JSONResponse({'text': 'Hallo'})
        assert client.post('/v1/audio/transcriptions', **args).is_success
        assert client.get(READY + 'stt').json()['status'] == 'ready'
        monkeypatch.setattr('src.readiness.which', lambda binary: None)
        assert client.get(READY + 'stt').json()['models'][0]['runtime'] == 'missing'


@pytest.mark.parametrize('stream', [False, True])
def test_chat_readiness_requires_eligible_inventory_and_completed_inference(tmp_path, stream):
    advertised, fail = True, True
    calls = []
    def upstream(request):
        calls.append(request.method)
        if request.method == 'GET':
            return httpx.Response(200, json={'data': [{'id': 'language-model'}] if advertised else []})
        if fail:
            return httpx.Response(200, json={'error': {'message': 'failed'}}, headers={'Content-Type': 'application/json'}) if not stream else httpx.Response(
                200, content=b'data: {"error":{}}\n\ndata: [DONE]\n\n', headers={'Content-Type': 'text/event-stream'})
        if stream:
            return httpx.Response(200, content=b'data: {"choices":[{"finish_reason":"stop"}]}\n\ndata: [DONE]\n\n',
                                  headers={'Content-Type': 'text/event-stream'})
        return httpx.Response(200, json={'choices': [{'message': {'content': 'Online'}}]})

    settings = ComputeSettings(endpoints=['localhost:8080'], small=['language-model'])
    app = create_compute_app(settings, chat_transport=httpx.MockTransport(upstream), config_path=tmp_path / 'config.json')
    with TestClient(app) as client:
        report = client.get(READY + 'chat').json()
        assert report['selectors'] == {'small': 'unverified', 'smart': 'disabled'} and 'POST' not in calls
        request = {'model': 'small', 'messages': [{'role': 'user', 'content': 'Hi'}], 'stream': stream}
        client.post('/v1/chat/completions', json=request)
        assert client.get(READY + 'chat').json()['models'][0]['status'] == 'unavailable'
        fail = False
        client.post('/v1/chat/completions', json=request)
        assert client.get(READY + 'chat').status_code == 200
        advertised = False
        row = client.get(READY + 'chat').json()['models'][0]
        assert row['status'] == 'unavailable' and row['last_inference']['success']
