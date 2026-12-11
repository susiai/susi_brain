"""Exercise both STT routes under upload pressure, queue pressure and native worker loss."""

import asyncio
import functools
import io
import subprocess
import sys
import tempfile
import wave

import httpx
import psutil
import pytest
from fastapi.testclient import TestClient

from src.config import ComputeSettings
from src.main import create_compute_app
from src.stt import audio_service, upload
from src.stt.worker import TranscriptionWorker

TRANSCRIBE = '/v1/audio/transcriptions'
SCOPED = '/api/v1/compute/stt/audio/transcriptions'
MONITOR = '/api/v1/compute/monitoring/stt'


def test_upload_slot_deadline_and_streamed_limit(tmp_path, monkeypatch):
    app = create_compute_app(ComputeSettings(transcription_max_waiting=0, transcription_upload_timeout_seconds=.35))
    monkeypatch.setattr(upload, 'MAX_FILE_BYTES', 1024)
    monkeypatch.setattr(audio_service, 'NamedTemporaryFile', functools.partial(tempfile.NamedTemporaryFile, dir=tmp_path))
    parts = {'Content-Type': 'multipart/form-data; boundary=example'}
    file_header = b'--example\r\nContent-Disposition: form-data; name="file"; filename="clip"\r\n\r\n'

    async def unread():
        pytest.fail('A rejected request should never read its body')
        yield b''

    async def scenario():
        started = asyncio.Event()

        async def stalled():
            yield file_header + b'audio'
            started.set()
            await asyncio.Event().wait()

        async def oversized():
            yield file_header
            yield b'x' * 2048
            pytest.fail('The parser read past the oversized file')

        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://brain.test') as c:
            response = await c.post(TRANSCRIBE, headers=parts | {'Content-Length': '40000000'}, content=unread())
            assert response.status_code == 413
            pending = asyncio.create_task(c.post(TRANSCRIBE, headers=parts, content=stalled()))
            await asyncio.wait_for(started.wait(), 2)
            busy = await c.post(SCOPED, headers=parts, content=unread())
            assert busy.status_code == 429 and busy.headers['Retry-After'] == '1'
            assert (await pending).status_code == 408
            assert not list(tmp_path.iterdir())
            too_large = await c.post(SCOPED, headers=parts, content=oversized())
            assert too_large.status_code == 413 and too_large.json()['error']['code'] == 'audio_too_large'
            incomplete = await c.post(TRANSCRIBE, headers=parts, content=file_header + b'unterminated')
            assert incomplete.status_code == 400
            assert not list(tmp_path.iterdir())
            assert (await c.get(MONITOR)).json()['admitted'] == 0

    asyncio.run(scenario())


def test_compressed_audio_decoded_limit(monkeypatch, local_stt_doubles):
    from types import SimpleNamespace
    from src.stt.local import ModelFiles

    calls = []
    def recognize(samples, **options):
        calls.append(len(samples))
        return {'text': 'ok'}
    monkeypatch.setattr(ModelFiles, 'load', lambda *args: SimpleNamespace(transcribe=recognize))
    app = create_compute_app(ComputeSettings(transcription_max_audio_seconds=1))
    with TestClient(app) as c:
        config = '/api/v1/compute/configuration/stt'
        assert c.put(config, json={'revision': c.get(config).json()['revision'], 'models': ['tiny']}).is_success
        for samples, status in [(16001, 413), (16000, 200)]:
            wav = io.BytesIO()
            with wave.open(wav, 'wb') as audio:
                audio.setparams((1, 2, 16000, 0, 'NONE', ''))
                audio.writeframes(b'\x00\x00' * samples)
            compressed = subprocess.check_output(['ffmpeg', '-v', 'error', '-i', 'pipe:0', '-f', 'flac', 'pipe:1'],
                                                 input=wav.getvalue())
            response = c.post(SCOPED, files={'file': ('clip.flac', compressed)}, data={'model': 'tiny'})
            assert response.status_code == status
            if status == 413:
                assert response.json()['error']['code'] == 'audio_too_long'
        assert calls == [16000]


# Deliberately stall in a real subprocess with a descendant in the worker's group.
# Communicate over the same private protocol as the model worker, without weights.
BLOCKING_MODEL = """
import json, os, socket, subprocess, sys, time
from pathlib import Path
channel = socket.socket(fileno=int(sys.argv[1]))
marker = Path(sys.argv[2])
channel.sendall(b'[200,null,0]\\n')
for line in channel.makefile('rb'):
    path, options, *rest = json.loads(line)
    assert Path(path).read_bytes() == b'audio'
    if options.get('initial_prompt') == 'hang':
        child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(120)'])
        marker.write_text(str(child.pid))
        time.sleep(120)
    if options.get('initial_prompt') == 'crash':
        os._exit(23)
    body = json.dumps({'text': 'recovered'}).encode()
    channel.sendall(json.dumps([200, 'application/json', len(body)]).encode() + b'\\n' + body)
"""


@pytest.mark.parametrize('stop', ['deadline', 'disconnect', 'crash'])
def test_worker_loss_frees_slot_and_restarts_selected_model(monkeypatch, tmp_path, stop):
    marker = tmp_path / 'descendant'
    processes = []
    def launch(self, channel):
        process = subprocess.Popen([sys.executable, '-c', BLOCKING_MODEL, str(channel.fileno()), str(marker)],
                                   pass_fds=(channel.fileno(),), start_new_session=True)
        processes.append(process)
        return process
    monkeypatch.setattr(TranscriptionWorker, 'launch', launch)
    settings = ComputeSettings(stt=['tiny'], transcription_timeout_seconds=1.5, transcription_max_waiting=1,
                               transcription_queue_timeout_seconds=.2)
    app = create_compute_app(settings, config_path=tmp_path / 'config.json')
    disconnected = asyncio.Event()

    async def transport(scope, receive, send):
        # Signal an actual ASGI disconnect after the request body has been consumed.
        if (b'x-test-disconnect', b'yes') in scope['headers']:
            consumed = False
            async def observed_receive():
                nonlocal consumed
                if consumed:
                    await disconnected.wait()
                    return {'type': 'http.disconnect'}
                message = await receive()
                consumed = not message.get('more_body', False)
                return message
            await app(scope, observed_receive, send)
        else:
            await app(scope, receive, send)

    async def scenario():
        async with app.router.lifespan_context(app), httpx.AsyncClient(
                transport=httpx.ASGITransport(app=transport), base_url='http://brain.test') as client:
            def post(route=TRANSCRIBE, **options):
                return client.post(route, files={'file': ('clip.wav', b'audio')}, data={'model': 'tiny', **options},
                                   headers={'x-test-disconnect': 'yes'} if stop == 'disconnect' and options else {})
            async with asyncio.timeout(5):
                while not (await client.get(MONITOR)).json()['loaded']:
                    await asyncio.sleep(.01)
            first = asyncio.create_task(post(prompt='crash' if stop == 'crash' else 'hang'))
            if stop != 'crash':
                async with asyncio.timeout(5):
                    while not marker.exists() or not marker.read_text():
                        await asyncio.sleep(.01)
                queued = asyncio.create_task(post(SCOPED))
                async with asyncio.timeout(2):
                    while (await client.get(MONITOR)).json()['admitted'] < 2:
                        await asyncio.sleep(.01)
                overflow = await post()
                assert overflow.status_code == 429 and overflow.json()['error']['code'] == 'transcription_overloaded'
                wait = await queued
                assert wait.status_code == 429 and wait.json()['error']['code'] == 'transcription_queue_timeout'
                assert wait.headers['Retry-After'] == '1'
                disconnected.set()
            result = await asyncio.wait_for(first, 4)
            assert result.status_code == {'crash': 503, 'deadline': 504, 'disconnect': 499}[stop]
            assert processes[0].poll() is not None
            if marker.exists():
                pid = int(marker.read_text())
                async with asyncio.timeout(2):
                    while psutil.pid_exists(pid):
                        try:
                            if psutil.Process(pid).status() == psutil.STATUS_ZOMBIE:
                                break
                        except psutil.NoSuchProcess:
                            break
                        await asyncio.sleep(.01)
            monitor = (await client.get(MONITOR)).json()
            assert monitor['loaded'] == [] and monitor['models'] == ['tiny'] and monitor['admitted'] == 0
            assert (await post(SCOPED)).json() == {'text': 'recovered'}
            assert (await client.get(MONITOR)).json()['readiness']['status'] == 'ready'
        assert len(processes) == 2 and all(process.poll() is not None for process in processes)

    asyncio.run(scenario())


def test_stalled_configuration_load_keeps_previous_model_and_revision(monkeypatch, tmp_path):
    processes = []
    def launch(self, channel):
        command = BLOCKING_MODEL if self.name == 'tiny' else 'import time; time.sleep(120)'
        process = subprocess.Popen([sys.executable, '-c', command, str(channel.fileno()), str(tmp_path / 'unused')],
                                   pass_fds=(channel.fileno(),), start_new_session=True)
        processes.append(process)
        return process
    monkeypatch.setattr(TranscriptionWorker, 'launch', launch)
    settings = ComputeSettings(transcription_load_timeout_seconds=.5)
    app = create_compute_app(settings, config_path=tmp_path / 'config.json')
    config = '/api/v1/compute/configuration/stt'
    with TestClient(app) as c:
        rev = c.get(config).json()['revision']
        selected = c.put(config, json={'revision': rev, 'models': ['tiny']}).json()
        result = c.patch(config, json={'revision': selected['revision'], 'action': 'load', 'model': 'base'})
        assert result.status_code == 504 and result.json()['code'] == 'model_load_timeout'
        snapshot = c.get(config).json()
        assert snapshot['loaded'] == snapshot['models'] == ['tiny'] and snapshot['revision'] == selected['revision']
        assert snapshot['progress'] == {} and 'base' in snapshot['errors']
        assert processes[0].poll() is None and processes[1].poll() is not None
        assert c.post(TRANSCRIBE, files={'file': b'audio'}, data={'model': 'tiny'}).json() == {'text': 'recovered'}
