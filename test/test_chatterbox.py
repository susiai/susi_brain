"""Chatterbox model selection, language routing and voice isolation."""

import base64
import errno
import io
import wave
from threading import Event

import pytest
import torch
from fastapi.testclient import TestClient
from huggingface_hub.errors import LocalEntryNotFoundError

from realtime_helpers import builder_narration, builder_session
from src.config import ComputeSettings
from src.main import create_compute_app
from src.tts import chatterbox
from src.tts.models import CHATTERBOX_MODEL

BASE = '/api/v1/compute'
CONFIG = BASE + '/configuration/tts'
SPEECH = '/v1/audio/speech'


@pytest.fixture
def native(monkeypatch, local_tts_doubles):
    class Model:
        sr = 24000
        conds = 'builtin'
        calls = []
        loads = 0

        def generate(self, text, *, language_id, audio_prompt_path):
            if audio_prompt_path:
                self.conds = audio_prompt_path.stem
            self.calls.append((text, language_id, self.conds))
            if text == 'Fail':
                raise ValueError('inference failed')
            return torch.full((1, 1200), .25)

    model = Model()

    def load(device):
        model.loads += 1
        return model

    monkeypatch.setattr(chatterbox, 'load_model', load)
    monkeypatch.setattr('src.tts.chatterbox.multilingual_runtime', lambda: Model)
    monkeypatch.setattr(chatterbox.ChatterboxEngine, 'runtime_installed', lambda self: True)
    return model


def configure(client, **changes):
    view = client.get(CONFIG).json()
    return client.put(CONFIG, json={'revision': view['revision'], 'synthesis': view['synthesis'] | changes})


def ids(client, url):
    return [model['id'] for model in client.get(url).json()['data']]


def test_local_selection_and_restart(tmp_path, native):
    path = tmp_path / 'config.json'
    voices = tmp_path / 'chatterbox-voices'
    voices.mkdir()
    (voices / 'reader.wav').touch()
    (voices / 'link.wav').symlink_to(voices / 'reader.wav')
    with TestClient(create_compute_app(config_path=path)) as client:
        view = client.get(CONFIG).json()
        assert view['chatterbox_voices'] == ['builtin', 'reader']
        assert view['chatterbox_languages']['de'] == 'German' and len(view['chatterbox_languages']) == 23
        assert CHATTERBOX_MODEL not in ids(client, BASE + '/tts/models')
        assert configure(client, chatterbox_enabled=True, chatterbox_language='zz').status_code == 422
        assert configure(client, chatterbox_enabled=True, chatterbox_voice='link').status_code == 422
        assert configure(client, chatterbox_enabled=True, default_model=CHATTERBOX_MODEL, chatterbox_voice='reader').status_code == 200
        assert ids(client, BASE + '/tts/models') == ['pocket-tts', CHATTERBOX_MODEL]
        assert CHATTERBOX_MODEL not in ids(client, BASE + '/stt/models')
        assert CHATTERBOX_MODEL not in ids(client, '/v1/models')
        assert native.loads == 0
    with TestClient(create_compute_app(config_path=path)) as client:
        body = {'input': 'Guten Morgen.', 'model': 'tts-1', 'response_format': 'wav'}
        for overrides in ({'language': 'en-US'}, {'language': {}}, {'voice': '../reader'}, {'voice': ['bad']},
                          {'model': 'pocket-tts', 'language': 'de'}):
            assert client.post(SPEECH, json=body | overrides).status_code == 400
        assert native.loads == 0
        audio = client.post(SPEECH, json=body)
        assert audio.status_code == 200
        with wave.open(io.BytesIO(audio.content)) as wav:
            assert (wav.getframerate(), wav.getsampwidth(), wav.getnchannels()) == (24000, 2, 1)
            assert len(wav.readframes(2400)) == 2400
        assert native.calls[-1] == ('Guten Morgen.', 'de', 'reader')
        card = client.get(BASE + '/tts/models/tts-1').json()
        assert card['id'] == card['engine'] == CHATTERBOX_MODEL
        assert card['voices'] == {'builtin': 'Built-in voice', 'reader': 'reader'}
        assert card['languages']['fr'] == 'French' and card['language_mode'] == 'request'
        assert card['default_language'] == 'de' and card['default_voice'] == 'reader'
        pcm = client.post(card['endpoints']['speech'], json=body | {'model': card['id'], 'voice': 'builtin',
                          'input': 'Bonjour.', 'language': 'fr', 'response_format': 'pcm'})
        assert pcm.content == audio.content[44:]
        assert native.calls[-1] == ('Bonjour.', 'fr', 'builtin')
        assert native.loads == 1
        assert client.get(BASE + '/monitoring/tts').json()['chatterbox_loaded']
        assert configure(client, chatterbox_enabled=False, default_model='pocket-tts').status_code == 200
        assert client.post(SPEECH, json=body | {'model': CHATTERBOX_MODEL}).status_code == 400


def test_realtime_language_override(tmp_path, native):
    settings = ComputeSettings(tts={'chatterbox_enabled': True, 'default_model': CHATTERBOX_MODEL})
    with TestClient(create_compute_app(settings, config_path=tmp_path / 'config.json')) as client:
        session = builder_session()
        session['session']['model'] = 'tts-1'
        session['session']['audio']['output']['language'] = 'es'
        grant = client.post('/v1/realtime/client_secrets', json=session)
        assert grant.status_code == 200
        assert configure(client, default_model='pocket-tts').status_code == 200
        protocols = ['realtime', 'openai-insecure-api-key.' + grant.json()['value']]
        with client.websocket_connect('/v1/realtime?model=tts-1', subprotocols=protocols) as socket:
            assert socket.receive_json()['type'] == 'session.created'
            socket.send_json(builder_narration('Buenos días.'))
            assert socket.receive_json()['type'] == 'response.created'
            event = socket.receive_json()
            assert event['type'] == 'response.output_audio.delta' and len(base64.b64decode(event['delta'])) == 2400
            assert socket.receive_json()['type'] == 'response.output_audio.done'
            assert socket.receive_json()['type'] == 'response.done'
        assert native.calls == [('Buenos días.', 'es', 'builtin')]


def test_cancel_or_error_restores_cached_voice(tmp_path, native):
    engine = chatterbox.ChatterboxEngine(tmp_path, tmp_path / 'public')
    (tmp_path / 'reader.wav').touch()
    stream = engine.generate('First. Second.', ('reader', 'en'), Event())
    assert next(stream)
    stream.close()
    assert native.conds == 'builtin' and len(native.calls) == 1
    with pytest.raises(chatterbox.ServiceError, match='Chatterbox'):
        list(engine.generate('Fail', ('reader', 'en'), Event()))
    assert native.conds == 'builtin'
    assert len(list(engine.generate('First. Second.', ('reader', 'en'), Event()))) == 2
    assert native.calls[-2:] == [('First.', 'en', 'reader'), ('Second.', 'en', 'reader')]


@pytest.mark.parametrize(('failure', 'message'), [
    (LocalEntryNotFoundError('missing snapshot'), 'ResembleAI/chatterbox'),
    (PermissionError('private directory'), 'permissions'),
    (OSError(errno.ENOSPC, 'full'), 'free space'),
    (FileNotFoundError('weights'), 'incomplete'),
    (RuntimeError('unexpected'), 'RuntimeError'),
])
def test_load_failure_can_be_retried(tmp_path, native, monkeypatch, failure, message):
    load = chatterbox.load_model

    def unavailable(device):
        raise failure

    settings = ComputeSettings(tts={'chatterbox_enabled': True})
    with TestClient(create_compute_app(settings, config_path=tmp_path / 'config.json')) as client:
        body = {'model': CHATTERBOX_MODEL, 'input': 'Hallo.', 'response_format': 'pcm'}
        monkeypatch.setattr(chatterbox, 'load_model', unavailable)
        response = client.post(SPEECH, json=body)
        assert response.status_code == 503 and message in response.json()['error']['message']
        monkeypatch.setattr(chatterbox, 'load_model', load)
        assert client.post(SPEECH, json=body).status_code == 200


def test_enabling_without_runtime_preserves_previous_configuration(tmp_path, monkeypatch, local_tts_doubles):
    import sys
    monkeypatch.setitem(sys.modules, 'chatterbox.mtl_tts', None)
    with TestClient(create_compute_app(config_path=tmp_path / 'config.json')) as client:
        original = client.get(CONFIG).json()
        response = configure(client, chatterbox_enabled=True, default_model=CHATTERBOX_MODEL)
        assert response.status_code == 503
        assert 'pip install -r requirements.txt -e .' in response.json()['detail']
        assert client.get(CONFIG).json() == original

def test_saved_chatterbox_is_discoverable_with_missing_runtime_and_rejected_for_inference(tmp_path, monkeypatch):
    monkeypatch.setattr(chatterbox.ChatterboxEngine, 'runtime_installed', lambda self: False)
    settings = ComputeSettings(tts={'pocket_enabled': False, 'chatterbox_enabled': True, 'default_model': CHATTERBOX_MODEL})
    with TestClient(create_compute_app(settings, config_path=tmp_path / 'config.json')) as client:
        cards = client.get(BASE + '/tts/models').json()['data']
        assert [card['id'] for card in cards] == [CHATTERBOX_MODEL]
        assert cards[0]['is_default'] and cards[0]['default_language'] == 'de'
        assert cards[0]['readiness']['status'] == 'unavailable'
        assert cards[0]['readiness']['runtime'] == 'missing'
        assert 'pip install' in cards[0]['readiness']['detail']
        assert not client.get(CONFIG).json()['chatterbox_installed']
        for selector in (CHATTERBOX_MODEL, 'tts-1'):
            card = client.get(BASE + '/tts/models/' + selector)
            assert card.status_code == 200 and card.json() == cards[0]
            session = builder_session()
            session['session']['model'] = selector
            grant = client.post('/v1/realtime/client_secrets', json=session)
            assert grant.status_code == 503 and grant.json()['code'] == 'chatterbox_unavailable'
            response = client.post(SPEECH, json={'model': selector, 'input': 'Hallo.'})
            assert response.status_code == 503
            assert 'videopython-chatterbox' in response.json()['error']['message']


def test_reference_cache_invalidates_for_file_and_language(tmp_path, native, monkeypatch):
    engine = chatterbox.ChatterboxEngine(tmp_path, tmp_path / 'public')
    ref = tmp_path / 'reader.wav'
    ref.touch()
    prompts = []
    generate = native.generate

    def record(*args, **kwargs):
        prompts.append(kwargs['audio_prompt_path'])
        return generate(*args, **kwargs)

    monkeypatch.setattr(native, 'generate', record)
    for voice, lang in [('reader', 'de'), ('builtin', 'de'), ('reader', 'de'), ('reader', 'en')]:
        assert list(engine.generate('Hello.', (voice, lang), Event()))
        assert native.conds == 'builtin'
    ref.write_bytes(b'changed')
    assert list(engine.generate('Hello.', ('reader', 'en'), Event()))
    assert prompts == [ref, None, None, ref, ref]
