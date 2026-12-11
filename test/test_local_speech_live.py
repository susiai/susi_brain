"""Opt-in acceptance tests with real local speech models. Run explicitly by path."""

import io
import base64
import wave
from array import array
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

from fastapi.testclient import TestClient

from src.config import ComputeSettings
from src.main import create_compute_app
from realtime_helpers import builder_narration, builder_session


def test_pocket_tts_produces_audible_german_and_english(tmp_path):
    app = create_compute_app(ComputeSettings(), config_path=tmp_path / 'config.json')
    with TestClient(app) as client:
        for voice, text in [('juergen', 'Willkommen bei SUSI.'), ('alba', 'Welcome to SUSI.')]:
            response = client.post('/v1/audio/speech', json={'model': 'pocket-tts', 'voice': voice,
                                   'input': text, 'response_format': 'wav'})
            assert response.status_code == 200, response.text[:200] if not response.is_success else ''
            with wave.open(io.BytesIO(response.content)) as wav:
                assert (wav.getframerate(), wav.getnchannels(), wav.getsampwidth()) == (24000, 1, 2)
                samples = memoryview(wav.readframes(240000)).cast('h')
                assert len(samples) > 4000 and max(samples) - min(samples) > 256


def test_pocket_concurrent_realtime_sessions(tmp_path):
    app = create_compute_app(ComputeSettings(), config_path=tmp_path / 'config.json')
    connected = Barrier(2, timeout=30)
    with TestClient(app) as client:
        def narrate(voice, text):
            grant = client.post('/v1/realtime/client_secrets', json=builder_session(voice))
            grant.raise_for_status()
            protocols = ['realtime', 'openai-insecure-api-key.' + grant.json()['value']]
            with client.websocket_connect('/v1/realtime?model=pocket-tts', subprotocols=protocols) as socket:
                assert socket.receive_json()['type'] == 'session.created'
                connected.wait()
                socket.send_json(builder_narration(text))
                samples = array('h')
                while True:
                    event = socket.receive_json()
                    assert event['type'] != 'error', event
                    if event['type'] == 'response.done':
                        break
                    if event['type'] == 'response.output_audio.delta':
                        samples.frombytes(base64.b64decode(event['delta']))
                assert len(samples) > 4000 and max(samples) - min(samples) > 256
        with ThreadPoolExecutor(2) as pool:
            sessions = [pool.submit(narrate, 'alba', 'Welcome to the audio test.'),
                        pool.submit(narrate, 'juergen', 'Der nächste Zug fährt nach München.')]
            for session in sessions:
                session.result()


def test_real_piper_voice(tmp_path):
    """Run with PIPER_TEST_MODEL pointing to a German .onnx with its adjacent .onnx.json."""
    import os
    from pathlib import Path

    import pytest

    source = os.environ.get('PIPER_TEST_MODEL')
    if not source:
        pytest.skip('Set PIPER_TEST_MODEL to a local Piper voice.')
    model = Path(source)
    config = model.with_suffix('.onnx.json')
    settings = '/api/v1/compute/configuration/tts'
    app = create_compute_app(ComputeSettings(), config_path=tmp_path / 'config.json')
    with TestClient(app) as client:
        with model.open('rb') as weights, config.open('rb') as metadata:
            installed = client.put(settings + '/piper/' + model.stem, files={
                'model': (model.name, weights), 'config': (config.name, metadata)})
        assert installed.status_code == 201, installed.text
        snapshot = client.get(settings).json()
        selected = snapshot['synthesis'] | {'default_model': installed.json()['model'], 'piper_models': {model.stem: 0}}
        assert client.put(settings, json={'revision': snapshot['revision'], 'synthesis': selected}).status_code == 200
        response = client.post('/v1/audio/speech', json={'model': 'tts-1', 'input': 'Willkommen bei SUSI.', 'response_format': 'wav'})
        assert response.status_code == 200
        with wave.open(io.BytesIO(response.content)) as wav:
            assert (wav.getframerate(), wav.getnchannels(), wav.getsampwidth()) == (24000, 1, 2)
            samples = memoryview(wav.readframes(240000)).cast('h')
            assert len(samples) > 4000 and max(samples) - min(samples) > 256


def test_real_chatterbox_multilingual(tmp_path):
    settings = ComputeSettings(tts={'chatterbox_enabled': True}, speech_timeout_seconds=600)
    with TestClient(create_compute_app(settings, config_path=tmp_path / 'config.json')) as client:
        for language, text in [('de', 'Willkommen bei SUSI.'), ('en', 'Welcome to SUSI.')]:
            result = client.post('/v1/audio/speech', json={'model': 'chatterbox-multilingual', 'input': text,
                                 'language': language, 'response_format': 'wav'})
            assert result.status_code == 200, result.text[:200] if not result.is_success else ''
            with wave.open(io.BytesIO(result.content)) as wav:
                assert (wav.getframerate(), wav.getnchannels(), wav.getsampwidth()) == (24000, 1, 2)
                samples = memoryview(wav.readframes(240000)).cast('h')
                assert len(samples) > 4000 and max(samples) - min(samples) > 256
