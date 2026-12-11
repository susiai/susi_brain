"""Exercise worker loss through the HTTP and Realtime paths using disposable processes."""

import asyncio
import os
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor

import httpx
import pytest
from fastapi.testclient import TestClient

from realtime_helpers import builder_narration, builder_session
from src.config import ComputeSettings
from src.main import create_compute_app
from src.tts.worker import SynthesisWorker
from src.shared.http.errors import ServiceError


@pytest.fixture
def worker_process(monkeypatch, tmp_path):
    # Execute the real worker protocol with a small engine that can fail mid-request.
    script = """
import os, socket, sys, time
from pathlib import Path
from src.tts.worker_process import serve

class Engine:
    def generate(self, text, voice, stop):
        if text.startswith('partial'):
            yield b'first frame'
        if 'hang' in text:
            Path(sys.argv[2]).touch()
            time.sleep(60)
        if 'crash' in text:
            os._exit(7)
        yield b'complete'

serve(socket.socket(fileno=int(sys.argv[1])), Engine())
"""
    started = tmp_path / 'generating'
    processes = []

    def launch(worker, channel):
        process = subprocess.Popen([sys.executable, '-c', script, str(channel.fileno()), str(started)],
                                   pass_fds=(channel.fileno(),))
        processes.append(process)
        return process

    monkeypatch.setattr(SynthesisWorker, '_launch', launch)
    yield started, processes
    assert all(process.poll() is not None for process in processes)


def test_hung_worker_preserves_chat_and_recovers_on_next_synthesis(tmp_path, worker_process):
    started, processes = worker_process

    def upstream(request):
        if request.method == 'GET':
            return httpx.Response(200, json={'data': [{'id': 'test-chat'}]})
        return httpx.Response(200, json={'choices': [{'message': {'role': 'assistant', 'content': 'Online'}}]})

    settings = ComputeSettings(small=['test-chat'], speech_timeout_seconds=2)
    app = create_compute_app(settings, chat_transport=httpx.MockTransport(upstream), config_path=tmp_path / 'config.json')
    with TestClient(app) as client, ThreadPoolExecutor(1) as pool:
        def speak(text):
            return client.post('/v1/audio/speech', json={'model': 'tts-1', 'input': text, 'response_format': 'pcm'})

        assert speak('warm up').content == b'complete'
        failure = pool.submit(speak, 'hang')
        deadline = time.monotonic() + 2
        while not started.exists() and time.monotonic() < deadline:
            time.sleep(.01)
        assert started.exists()
        chat = client.post('/v1/chat/completions', json={'model': 'small', 'messages': [{'role': 'user', 'content': 'hi'}]})
        assert chat.json()['choices'][0]['message']['content'] == 'Online'
        assert not failure.done()
        response = failure.result(timeout=5)
        assert response.status_code == 504 and response.json()['error']['code'] == 'speech_timeout'
        assert processes[0].poll() is not None
        assert not client.get('/api/v1/compute/tts/models/tts-1').json()['loaded']
        assert speak('next').content == b'complete'
        crashed = speak('crash')
        assert crashed.status_code == 503 and crashed.json()['error']['code'] == 'speech_worker_failed'
        assert speak('next').content == b'complete'
        assert len(processes) == 3 and all(p.pid != os.getpid() for p in processes)


def test_realtime_reports_crash_after_audio_and_starts_fresh(tmp_path, worker_process):
    app = create_compute_app(ComputeSettings(), config_path=tmp_path / 'config.json')
    with TestClient(app) as client:
        for text, terminal in [('partial crash', 'error'), ('next', 'response.output_audio.done')]:
            grant = client.post('/v1/realtime/client_secrets', json=builder_session())
            protocols = ['realtime', 'openai-insecure-api-key.' + grant.json()['value']]
            with client.websocket_connect('/v1/realtime?model=pocket-tts', subprotocols=protocols) as socket:
                assert socket.receive_json()['type'] == 'session.created'
                socket.send_json(builder_narration(text))
                assert socket.receive_json()['type'] == 'response.created'
                assert socket.receive_json()['type'] == 'response.output_audio.delta'
                event = socket.receive_json()
                assert event['type'] == terminal
                if terminal == 'error':
                    assert event['error']['code'] == 'speech_worker_failed'
                else:
                    assert socket.receive_json()['type'] == 'response.done'


def test_waiter_timeout_and_early_stream_exit(tmp_path, worker_process):
    _, processes = worker_process
    worker = SynthesisWorker('pocket-tts', tmp_path, tmp_path / 'public')

    async def run():
        try:
            async with worker.stream('partial hang', 'alba', timeout=3) as chunks:
                assert await anext(chunks) == b'first frame'
                with pytest.raises(ServiceError) as waiting:
                    async with worker.stream('queued', 'anna', timeout=.05):
                        pytest.fail('A waiting request acquired the busy worker')
                assert waiting.value.status == 504 and processes[0].poll() is None
            assert processes[0].poll() is not None
            async with worker.stream('next', 'anna', timeout=3) as chunks:
                assert [chunk async for chunk in chunks] == [b'complete']
        finally:
            await worker.close()

    asyncio.run(asyncio.wait_for(run(), 8))


def test_shutdown_reaps_worker_blocked_inside_generation(tmp_path, worker_process):
    _, processes = worker_process
    worker = SynthesisWorker('pocket-tts', tmp_path, tmp_path / 'public')

    async def run():
        async with worker.stream('partial hang', 'alba', timeout=60) as chunks:
            assert await anext(chunks) == b'first frame'
            pending = asyncio.create_task(anext(chunks))
            await asyncio.sleep(0)
            await asyncio.wait_for(worker.close(), 3)
            with pytest.raises(ServiceError) as stopped:
                await asyncio.wait_for(pending, 1)
            assert stopped.value.code == 'speech_worker_failed'
        assert processes[0].poll() is not None
        assert worker.resident is None and not worker.lock.locked()

    asyncio.run(asyncio.wait_for(run(), 6))
