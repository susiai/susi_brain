"""Opt-in acceptance test using an installed Ollama and two real Brain processes."""

import base64
import json
import logging
import multiprocessing
import socket
import time

import httpx
import pytest
import uvicorn
from websockets.sync.client import connect

from src.config import ComputeSettings, LOCAL_OLLAMA_API, LOCAL_SPEECH_MODEL, supports_local_speech
from src.main import create_compute_app
from test_speech_proxy import builder_narration, builder_session


def serve_brain(listener, directory, request_log):
    logger = logging.getLogger('httpx')
    logger.setLevel(logging.INFO)
    with request_log.open('w') as output:
        handler = logging.StreamHandler(output)
        logger.addHandler(handler)
        try:
            app = create_compute_app(ComputeSettings(request_log_directory=directory/'logs'),
                                     config_path=directory/'config.json')
            server = uvicorn.Server(uvicorn.Config(app, access_log=False))
            server.run(sockets=[listener])
        finally:
            logger.removeHandler(handler)


def receive_narration(port):
    origin = 'null'  # Builder opened directly from disk.
    deadline = time.monotonic() + 120
    with httpx.Client(trust_env=False, timeout=10) as client:
        response = client.post(f'http://127.0.0.1:{port}/v1/realtime/client_secrets',
                               headers={'Origin': origin}, json=builder_session())
        response.raise_for_status()
        token = response.json()['value']
    protocols = ['realtime', 'openai-insecure-api-key.' + token]
    with connect(f'ws://127.0.0.1:{port}/v1/realtime?model=small', origin=origin, subprotocols=protocols) as ws:
        assert ws.subprotocol == 'realtime'
        assert json.loads(ws.recv(timeout=10))['type'] == 'session.created'
        ws.send(json.dumps(builder_narration('Guten Morgen. Dies ist ein Test der deutschen Sprachausgabe.')))
        pcm = bytearray()
        while True:
            event = json.loads(ws.recv(timeout=max(0, deadline - time.monotonic())))
            assert event['type'] != 'error', event.get('error')
            if event['type'] == 'response.output_audio.delta':
                pcm.extend(base64.b64decode(event['delta'], validate=True))
            if event['type'] == 'response.done':
                assert event['response']['status'] == 'completed'
                assert len(pcm) >= 4800 and len(pcm) % 2 == 0 and any(pcm)
                return len(pcm)


@pytest.mark.skipif(not supports_local_speech(), reason='Local Phonon requires an Apple Silicon Mac.')
def test_live_german_builder_speech_across_brain_restart(tmp_path, monkeypatch):
    monkeypatch.setenv('no_proxy', 'localhost,127.0.0.1')
    with httpx.Client(trust_env=False, timeout=5) as client:
        before = client.post(LOCAL_OLLAMA_API.removesuffix('/v1') + '/api/show', json={'model': LOCAL_SPEECH_MODEL})
        assert before.status_code in (200, 404), before.status_code
    with socket.socket() as listener:
        listener.bind(('127.0.0.1', 0))
        listener.listen()
        for generation in range(2):
            trace = tmp_path / f'ollama-{generation}.log'
            process = multiprocessing.get_context('spawn').Process(target=serve_brain, args=(listener, tmp_path, trace))
            process.start()
            try:
                size = receive_narration(listener.getsockname()[1])
            finally:
                process.terminate()
                process.join(timeout=10)
                if process.is_alive():
                    process.kill()
                    process.join()
            log = trace.read_text()
            assert '/api/show' in log and '/v1/audio/speech' in log
            pulls = log.count('/api/pull')
            assert pulls == int(generation == 0 and before.status_code == 404)
            print(f'Brain run {generation + 1}: {size} PCM bytes, {pulls} model pulls')
