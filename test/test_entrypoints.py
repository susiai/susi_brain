"""Run entrypoints outside the checkout and verify inert factory imports."""

import json
import os
from pathlib import Path
import signal
import socket
import subprocess
import sys
import time

import httpx
import pytest

ROOT = Path(__file__).resolve().parents[1]


def checkout_environment():
    return {**os.environ, "PYTHONPATH": str(ROOT)}


@pytest.mark.parametrize("command", [
    ["-m", "src", "compute", "--help"],
    ["-c", "from src.cli import compute_main; compute_main()", "--help"],
    ["-I", str(ROOT / "src/main.py"), "--help"],
])
def test_compute_cli_help_works_without_optional_dependencies(command, tmp_path):
    result = subprocess.run(
        [sys.executable, *command], cwd=tmp_path, env=checkout_environment(),
        capture_output=True, text=True, timeout=10,
    )
    assert result.returncode == 0, result.stderr
    assert "--port" in result.stdout
    assert list(tmp_path.iterdir()) == []


def test_native_factory_imports_no_flask_ml_network_or_file_creation(tmp_path):
    script = '''
import importlib.abc
import json
import sys
from unittest.mock import patch
class BlockOptional(importlib.abc.MetaPathFinder):
    def find_spec(self, fullname, path=None, target=None):
        if fullname.startswith('src.shared.contracts'):
            raise AssertionError('Removed contract layer imported: ' + fullname)
        if fullname.split('.')[0] in {'torch', 'whisper', 'vosk', 'flask', 'flask_restx', 'flask_httpauth', 'a2wsgi'}:
            raise AssertionError('Optional module imported: ' + fullname)
sys.meta_path.insert(0, BlockOptional())
with patch('socket.socket.connect', side_effect=AssertionError('Unexpected network connection')):
    from src.main import create_compute_app
    app = create_compute_app()
    assert not app.state.runtime.running
    assert {'src.main', 'src.api',
            'src.system_service'} <= sys.modules.keys()
    assert {'src.stt.audio_service', 'src.chat.text_service',
            'src.share_service'} <= sys.modules.keys()
    print(json.dumps(sorted(app.openapi()['paths'])))
'''
    result = subprocess.run(
        [sys.executable, "-c", script], cwd=tmp_path, env=checkout_environment(),
        capture_output=True, text=True, timeout=10,
    )
    assert result.returncode == 0, result.stderr
    assert "/api/v1/compute/status" in json.loads(result.stdout)
    assert list(tmp_path.iterdir()) == []


@pytest.mark.parametrize("owner", ["vault", "agency"])
def test_shared_http_server_works_without_compute_or_legacy_imports(tmp_path, owner):
    script = '''
import importlib.abc
import sys
from unittest.mock import patch

class BlockApplicationImports(importlib.abc.MetaPathFinder):
    def find_spec(self, fullname, path=None, target=None):
        if ((fullname.startswith('src.') and fullname.split('.')[1] != 'shared')
                or fullname.startswith('src.shared.contracts')):
            raise AssertionError('Application dependency in shared HTTP: ' + fullname)
        if fullname.split('.')[0] in {'flask', 'psutil', 'torch', 'whisper', 'vosk'}:
            raise AssertionError('Service dependency in shared HTTP: ' + fullname)

sys.meta_path.insert(0, BlockApplicationImports())
with patch('socket.socket.connect', side_effect=AssertionError('Unexpected network connection')):
    from fastapi.testclient import TestClient
    from src.shared.config.settings import AppSettings
    from src.shared.http.application import create_scaffold_app
    from src.shared.http.errors import ServiceError
    from src.shared.http.runtime import ApplicationRuntime
    from src.shared.observability.correlation import outbound_headers

    owner = sys.argv[1]
    prefix = '/api/v1/' + owner
    runtime = ApplicationRuntime([], 2)
    app = create_scaffold_app(owner, AppSettings(), runtime)

    @app.get(prefix + '/failure')
    def failure():
        assert outbound_headers() == {'X-Request-ID': 'shared-test'}
        raise ServiceError(429, 'busy', 'Capacity is occupied.')

    not_started = TestClient(app).get(prefix + '/health/ready')
    assert not_started.status_code == 503
    assert not_started.json()['code'] == 'not_ready'
    with TestClient(app, root_path='/proxy') as client:
        assert client.get(prefix + '/health/live').json() == {'status': 'ok'}
        assert client.get(prefix + '/health/ready').json() == {'status': 'ok'}
        status = client.get(prefix + '/status').json()
        assert status['service'] == owner
        assert status['stage'] == 'scaffold'
        assert status['ready'] is True
        assert status['implemented'] == ['health', 'status', 'offline-docs']
        assert status['pending'] == status['dependencies'] == []
        schema = client.get(prefix + '/openapi.json').json()
        assert schema['servers'] == [{'url': '/proxy'}]
        assert all(path.startswith(prefix + '/') for path in schema['paths'])
        assert 'SwaggerUIBundle' in client.get(prefix + '/docs').text
        assert client.get('/proxy' + prefix + '/docs-assets/swagger-ui.css').status_code == 200
        for legacy in ('/swagger.json', '/api/docs/', '/api/system/ready.json'):
            assert client.get(legacy).status_code == 404
        error = client.get(prefix + '/failure', headers={'X-Request-ID': 'shared-test'})
        assert error.status_code == 429
        assert error.headers['retry-after'] == '1'
        assert error.json()['correlation_id'] == error.headers['x-request-id'] == 'shared-test'
        assert error.json()['code'] == 'busy'
    assert not runtime.running
    assert runtime.values == {}
    print('shared HTTP: passed')
'''
    result = subprocess.run(
        [sys.executable, "-c", script, owner], cwd=tmp_path, env=checkout_environment(),
        capture_output=True, text=True, timeout=10,
    )
    assert result.returncode == 0, result.stderr
    assert "shared HTTP: passed" in result.stdout
    assert list(tmp_path.iterdir()) == []


@pytest.mark.parametrize("entrypoint", ["module", "file"])
@pytest.mark.usefixtures("loopback_listener")
def test_standalone_native_server_serves_outside_checkout_and_stops_cleanly(tmp_path, entrypoint):
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        port = listener.getsockname()[1]
    if entrypoint == "file":
        command = [sys.executable, "-I", str(ROOT / "src/main.py"), "--port", str(port)]
        environment = dict(os.environ)
        environment.pop("PYTHONPATH", None)
    else:
        command = [sys.executable, "-m", "src", "compute", "--port", str(port)]
        environment = checkout_environment()
    process = subprocess.Popen(
        command, cwd=tmp_path, env=environment, stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT, text=True,
    )
    base = f"http://127.0.0.1:{port}/api/v1/compute"
    try:
        with httpx.Client(trust_env=False, timeout=1) as client:
            deadline = time.monotonic() + 10
            while True:
                if process.poll() is not None:
                    pytest.fail(process.stdout.read())
                try:
                    response = client.get(base + "/health/ready")
                    if response.status_code == 200:
                        break
                except httpx.TransportError:
                    pass
                if time.monotonic() > deadline:
                    pytest.fail("Native server did not become ready.")
                time.sleep(0.025)
            assert response.json() == {"status": "ok"}
            assert client.get(base + "/status").json()["stage"] == "migration-step-1"
            assert client.get(base + "/capabilities").json() == {"tasks": ["chat", "transcription", "speech"]}
            assert client.get(base + "/docs").status_code == 200
            checks = [
                [sys.executable, str(ROOT / "test/bin/offline_whisper.py"), "status"],
                [sys.executable, str(ROOT / "test/bin/offline_whisper.py"), "openapi"],
            ]
            for check in checks:
                result = subprocess.run(
                    [*check, "--base-url", f"http://127.0.0.1:{port}"], cwd=tmp_path,
                    env={**checkout_environment(), "COMPUTE_PYTHON": sys.executable},
                    capture_output=True, text=True, timeout=10,
                )
                assert result.returncode == 0, result.stderr
                assert "passed" in result.stdout
        process.send_signal(signal.SIGINT)
        output, _ = process.communicate(timeout=5)
        assert process.returncode == 0, output
        assert "Application shutdown complete" in output
        assert f"Open {base}/docs for Swagger UI." in output
        for path in ("health/ready", "status", "capabilities"):
            assert f"curl '{base}/{path}'" in output
        assert {path.name for path in tmp_path.iterdir()} == {'logs'}
        archives = list((tmp_path / 'logs' / 'compute').glob('requests-*.jsonl'))
        assert len(archives) == 1
        entries = [json.loads(line) for line in archives[0].read_text().splitlines()]
        assert any(entry['data']['path'] == '/api/v1/compute/health/ready' for entry in entries)
    finally:
        if process.poll() is None:
            process.terminate()
            try:
                process.communicate(timeout=5)
            except subprocess.TimeoutExpired:
                process.kill()
                process.communicate(timeout=5)
