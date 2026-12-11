"""Isolate application tests from the operator's configuration and request history."""

import os
import socket
from pathlib import Path

import pytest

from src import monitoring

# This acceptance test downloads or uses cached Pocket TTS weights. Run it by its explicit path.
collect_ignore = ['test_local_speech_live.py']


@pytest.fixture(autouse=True)
def isolated_service_environment(monkeypatch, tmp_path):
    for name in tuple(os.environ):
        if name.startswith(('SUSI_SERVER_', 'SUSI_COMPUTE_')) or name in {
            'OPENAI_API_KEY', 'OPENAI_BASE_URL', 'SUSI_API_KEY',
        }:
            monkeypatch.delenv(name)
    monkeypatch.setenv('SUSI_CONFIG_DIR', str(tmp_path))


@pytest.fixture(autouse=True)
def isolated_default_request_logs(monkeypatch, tmp_path_factory):
    log_type = monitoring.BufferedDailyLog
    logs = []

    def isolated(directory, **options):
        # Absolute paths let tests reopen the same archive after a restart.
        if directory is not None and not Path(directory).is_absolute():
            directory = tmp_path_factory.mktemp('request-logs') / directory
        log = log_type(directory, **options)
        logs.append(log)
        return log

    from src import terminal_capture
    capture = terminal_capture.capture_terminal

    def isolated_terminal(directory, public_data):
        if not directory.is_absolute():
            directory = tmp_path_factory.mktemp('terminal-logs') / directory
        return capture(directory, public_data)

    monkeypatch.setattr(terminal_capture, 'capture_terminal', isolated_terminal)
    monkeypatch.setattr(monitoring, 'BufferedDailyLog', isolated)
    yield
    for log in logs:
        log.close()


@pytest.fixture(scope='session')
def loopback_listener():
    """Only skip real-server tests if the OS denies opening a TCP listener."""
    with socket.socket() as listener:
        try:
            listener.bind(('127.0.0.1', 0))
        except PermissionError as error:
            pytest.skip(f'Local TCP listeners are unavailable: {error}')

@pytest.fixture
def cpu_speech_runtime(monkeypatch):
    """Keep model doubles in API tests independent of the host's accelerators."""
    for module in ('src.stt.local', 'src.stt.extensions', 'src.tts.speech_service'):
        monkeypatch.setattr(module + '.torch_candidates', lambda current=None: ['cpu'])


@pytest.fixture
def local_tts_doubles(monkeypatch):
    """Run the worker protocol with the same monkeypatched model objects as the API tests."""
    from threading import Thread
    from src.tts import configuration, piper, worker, worker_process

    def launch(supervisor, channel):
        child = channel.dup()
        engine = worker_process.engine_for(supervisor.engine, supervisor.directory, supervisor.public_data)

        def serve():
            try:
                worker_process.serve(child, engine)
            except (ConnectionResetError, BrokenPipeError):
                pass

        thread = Thread(target=serve, daemon=True)
        thread.start()

        class Handle:
            def poll(self):
                return None if thread.is_alive() else 0

            def kill(self):
                # Closing the parent's socket also releases the test server's read.
                pass

            def wait(self, timeout=None):
                thread.join(timeout)
                assert not thread.is_alive()

        return Handle()

    def check(engine, timeout, path=None):
        worker_process.validate(engine, path)

    monkeypatch.setattr(worker.SynthesisWorker, '_launch', launch)
    monkeypatch.setattr(configuration, 'check_native', check)
    monkeypatch.setattr(piper, 'check_native', check)


@pytest.fixture
def local_stt_doubles(monkeypatch):
    """Run the production socket protocol with model doubles from the parent test."""
    from threading import Thread
    from src.stt.worker import TranscriptionWorker
    from src.stt.worker_process import serve

    def launch(worker, channel):
        child = channel.dup()

        def run():
            with child:
                try:
                    model = worker.files.load(worker.name)
                except Exception:
                    return  # A load failure closes the socket before the ready frame.
                serve(child, model)

        thread = Thread(target=run, daemon=True)
        thread.start()

        class Handle:
            def poll(self):
                return None if thread.is_alive() else 0

            def wait(self, timeout):
                thread.join(timeout)
                assert not thread.is_alive()

        return Handle()

    monkeypatch.setattr(TranscriptionWorker, 'launch', launch)
    monkeypatch.setattr(TranscriptionWorker, 'kill_group', lambda self, process: None)
