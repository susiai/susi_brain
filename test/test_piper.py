"""Piper installation, selection and local audio delivery through the public services."""

import base64
import io
import json
import sys
import wave
from types import SimpleNamespace

import numpy as np
import pytest
from fastapi.testclient import TestClient

from src.config import ComputeSettings
from src.main import create_compute_app
from realtime_helpers import builder_narration, builder_session

BASE = '/api/v1/compute'
CONFIG = BASE + '/configuration/tts'
NAME = 'de_DE-test-medium'
MODEL = 'piper/' + NAME
INSTALL = CONFIG + '/piper/' + NAME
METADATA = {'audio': {'sample_rate': 22050}, 'espeak': {'voice': 'de'}, 'language': {'code': 'de_DE'},
            'phoneme_id_map': {'_': [0]}, 'num_speakers': 2, 'speaker_id_map': {'Erste': 0, 'Zweite': 1}}


def files(weights=b'weights', config=METADATA, name=NAME):
    return {'model': (name + '.onnx', weights), 'config': (name + '.onnx.json', json.dumps(config).encode())}


def ids(client, url):
    return [card['id'] for card in client.get(url).json()['data']]


def configure(client, **settings):
    snapshot = client.get(CONFIG).json()
    return client.put(CONFIG, json={'revision': snapshot['revision'], 'synthesis': snapshot['synthesis'] | settings})


@pytest.fixture
def native(monkeypatch, local_tts_doubles):
    loads, requests = [], []

    class Voice:
        @classmethod
        def load(cls, path, *, use_cuda, download_dir):
            assert use_cuda is False and download_dir == path.parent
            if path.read_bytes() != b'weights':
                raise ValueError('Invalid weights')
            voice = cls()
            voice.name = path.stem
            loads.append(path)
            return voice

        def synthesize(self, text, config):
            requests.append((self.name, text, config.speaker_id))
            yield SimpleNamespace(sample_rate=22050, audio_float_array=np.full(2205, 0.25, dtype=np.float32))

    monkeypatch.setitem(sys.modules, 'onnxruntime', SimpleNamespace(get_available_providers=lambda: ['CPUExecutionProvider']))
    monkeypatch.setitem(sys.modules, 'piper_tts', SimpleNamespace(PiperVoice=Voice, SynthesisConfig=SimpleNamespace))
    return loads, requests


def test_validate_piper_pair_before_publishing(tmp_path, native):
    auth = {'Authorization': 'Bearer operator'}
    app = create_compute_app(ComputeSettings(susi_api_key='operator'), config_path=tmp_path / 'config.json')
    with TestClient(app) as client:
        assert client.put(INSTALL, files=files()).status_code == 401
        assert client.put(INSTALL, files=files(), headers=auth | {'Origin': 'http://other.invalid'}).status_code == 403
        mismatch = files() | {'config': ('different.onnx.json', b'{}')}
        for invalid in [mismatch, files(config={}), files(config=METADATA | {'num_speakers': 0}), files(weights=b'bad')]:
            assert client.put(INSTALL, files=invalid, headers=auth).status_code == 422
            assert client.get(CONFIG).json()['piper_catalogue'] == {}
        assert client.put(INSTALL, files=files(), headers=auth).status_code == 201
        assert client.put(INSTALL, files=files(), headers=auth).status_code == 409
        assert client.get(CONFIG).json()['piper_catalogue'][NAME] == {
            'language': 'de_DE', 'speakers': {'0': 'Erste', '1': 'Zweite'}}
        assert ids(client, BASE + '/tts/models') == ['pocket-tts']


def test_install_german_preset_and_serve_it_by_id(tmp_path, native, monkeypatch):
    from src.tts import piper
    files_requested = []

    def offline(*args, **kwargs):
        raise ConnectionError('Hub is unreachable')

    def download(repo, *, revision, filename, token):
        assert repo == 'rhasspy/piper-voices' and revision == piper.PIPER_VOICES_REVISION and token is False
        assert filename.startswith('de/de_DE/thorsten/high/de_DE-thorsten-high.onnx')
        files_requested.append(filename)
        path = tmp_path / filename.rsplit('/', 1)[1]
        path.write_bytes(json.dumps(METADATA | {'num_speakers': 1, 'speaker_id_map': {}}).encode()
                         if filename.endswith('.json') else b'weights')
        return str(path)

    url = CONFIG + '/piper/presets/' + piper.THORSTEN_HIGH
    model = 'piper/' + piper.THORSTEN_HIGH
    app = create_compute_app(ComputeSettings(susi_api_key='operator'), config_path=tmp_path / 'config.json')
    with TestClient(app) as client:
        assert client.post(url).status_code == 401
        client.headers['Authorization'] = 'Bearer operator'
        monkeypatch.setattr(piper, 'hf_hub_download', offline)
        assert client.post(url).status_code == 503
        assert not client.get(CONFIG).json()['piper_catalogue']
        monkeypatch.setattr(piper, 'hf_hub_download', download)
        assert client.post(url).status_code == 201
        assert client.post(url).status_code == 409 and len(files_requested) == 2
        assert configure(client, piper_models={piper.THORSTEN_HIGH: 0}).status_code == 200
        card = client.get(BASE + '/tts/models/' + model).json()
        assert card['name'] == 'Piper · Thorsten High' and card['default_voice'] == '0'
        response = client.post(card['endpoints']['speech'], json={'model': model, 'input': 'München.', 'response_format': 'wav'})
        assert response.content.startswith(b'RIFF')


def test_model_selection_synthesis_and_restart(tmp_path, native):
    path = tmp_path / 'config.json'
    loads, requests = native
    body = {'input': 'Guten Morgen!', 'model': 'tts-1', 'response_format': 'pcm'}
    with TestClient(create_compute_app(config_path=path)) as client:
        assert client.put(INSTALL, files=files()).status_code == 201
        assert configure(client, default_model=MODEL).status_code == 422
        assert configure(client, piper_models={NAME: 2}).status_code == 422
        assert configure(client, piper_models={NAME: 1}, default_model=MODEL).status_code == 200
        pocket, card = client.get(BASE + '/tts/models').json()['data']
        assert pocket['id'] == 'pocket-tts' and not pocket['aliases']
        assert card['id'] == MODEL and card['engine'] == 'piper' and card['is_default']
        assert card['aliases'] == ['tts-1'] and not card['loaded']
        assert card['languages'] == {'de_DE': 'de_DE'} and card['language_mode'] == 'fixed'
        assert card['voices'] == {'0': 'Erste', '1': 'Zweite'} and card['default_voice'] == '1'
        for selector in (MODEL, MODEL.replace('/', '%2F'), 'tts-1'):
            assert client.get(BASE + '/tts/models/' + selector).json() == card
        assert set(ids(client, '/v1/models')) == {'small', 'smart'}
        assert ids(client, BASE + '/stt/models') == []
        for bad_voice in ['anna', '9', 1]:
            assert client.post('/v1/audio/speech', json=body | {'voice': bad_voice}).status_code == 400
        raw = client.post('/v1/audio/speech', json=body)
        assert raw.status_code == 200
        assert len(raw.content) == 2400 * 2 and np.frombuffer(raw.content, dtype='<i2')[500] > 8000
        assert requests[-1] == (NAME, body['input'], 1)
        wav = client.post(card['endpoints']['speech'], json=body | {'model': card['id'], 'voice': '0', 'response_format': 'wav'})
        with wave.open(io.BytesIO(wav.content)) as stream:
            assert (stream.getframerate(), stream.getnchannels(), stream.getsampwidth()) == (24000, 1, 2)
            assert stream.readframes(3000) == raw.content
        assert requests[-1] == (NAME, body['input'], 0)
        mp3 = client.post('/v1/audio/speech', json={'model': MODEL, 'input': body['input']})
        assert mp3.headers['content-type'] == 'audio/mpeg' and mp3.content.startswith(b'ID3')
        assert client.get(BASE + '/tts/models/' + MODEL).json()['loaded']
        assert len(loads) == 2  # Upload validation plus one cached inference session.
        assert client.get(BASE + '/monitoring/tts').json()['loaded_piper'] == NAME
        assert configure(client, pocket_enabled=False).status_code == 200
    with TestClient(create_compute_app(config_path=path)) as client:
        assert ids(client, BASE + '/tts/models') == [MODEL]
        assert client.post('/v1/audio/speech', json=body | {'model': 'pocket-tts'}).status_code == 400
        grant = builder_session()
        grant['session']['model'] = 'tts-1'
        result = client.post('/v1/realtime/client_secrets', json=grant)
        assert result.status_code == 200
        protocols = ['realtime', 'openai-insecure-api-key.' + result.json()['value']]
        with client.websocket_connect('/v1/realtime?model=tts-1', subprotocols=protocols) as socket:
            assert socket.receive_json()['type'] == 'session.created'
            socket.send_json(builder_narration(body['input']))
            assert socket.receive_json()['type'] == 'response.created'
            delta = socket.receive_json()
            assert delta['type'] == 'response.output_audio.delta' and base64.b64decode(delta['delta']) == raw.content
            assert socket.receive_json()['type'] == 'response.output_audio.done'
            assert socket.receive_json()['type'] == 'response.done'
        assert requests[-1] == (NAME, body['input'], 1)
        (tmp_path / 'piper-models' / NAME / (NAME + '.onnx')).unlink()
        assert ids(client, BASE + '/tts/models') == []
        assert client.get(BASE + '/tts/models/tts-1').status_code == 404
        assert client.post('/v1/audio/speech', json=body).status_code == 503


def test_switch_between_piper_models_and_default_engines(tmp_path, native):
    loads, requests = native
    other = 'en_US-test'
    app = create_compute_app(config_path=tmp_path / 'config.json')
    with TestClient(app) as client:
        for name in (NAME, other):
            assert client.put(CONFIG + '/piper/' + name, files=files(name=name)).status_code == 201
        assert configure(client, piper_models={NAME: 1, other: 0}).status_code == 200
        assert client.get(CONFIG).json()['synthesis']['default_model'] == 'pocket-tts'
        assert ids(client, BASE + '/tts/models') == ['pocket-tts', MODEL, 'piper/' + other]
        for name, speaker in ((NAME, 1), (other, 0), (NAME, 1)):
            assert configure(client, default_model='piper/' + name).status_code == 200
            body = {'input': 'Hello', 'model': 'tts-1', 'response_format': 'pcm'}
            assert client.post('/v1/audio/speech', json=body).status_code == 200
            assert requests[-1] == (name, 'Hello', speaker)
        assert [path.stem for path in loads[2:]] == [NAME, other, NAME]
        assert configure(client, default_model='pocket-tts', piper_models={}).status_code == 200
        assert ids(client, BASE + '/tts/models') == ['pocket-tts']
