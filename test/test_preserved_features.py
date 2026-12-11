"""Check native routes, deployment prefixes and system compatibility."""

import subprocess

from fastapi.testclient import TestClient
import pytest

from src import share_service, system_service
from src.stt import audio_service
from src.chat import text_service
from src.config import ComputeSettings
from src.main import PREFIX, create_compute_app


def test_routes_call_bound_native_methods_without_flask_or_wsgi():
    import inspect
    app = create_compute_app()
    routes = {route.operation_id: route for route in app.routes if hasattr(route, 'operation_id')}
    for name, owner in (('chat_0', text_service.ChatCompletion), ('transcription_0', audio_service.VoiceTranscription),
                        ('search_0', share_service.SearchResource), ('file_get_0', share_service.FileResource)):
        endpoint = routes['compute__' + name].endpoint
        assert isinstance(endpoint.__self__, owner)
        assert inspect.iscoroutinefunction(endpoint) == (name in ('chat_0', 'transcription_0'))


@pytest.mark.parametrize('root_path', ['', '/proxy'])
def test_native_services_keep_deployment_prefix_headers_query_and_ready_routes(tmp_path, root_path):
    (tmp_path / 'download.txt').write_text('same file')
    settings = ComputeSettings(data_path=tmp_path)
    with TestClient(create_compute_app(settings), root_path=root_path) as client:
        result = client.get(root_path + PREFIX + '/data/download.txt?unchanged=yes', headers={'X-Request-ID': 'bridge-request'})
        assert result.content == b'same file'
        assert result.headers['x-request-id'] == 'bridge-request'
        assert client.get(root_path + PREFIX + '/system/ready.json').json() == {'health': 'ok'}
        assert 'SwaggerUIBundle' in client.get(root_path + PREFIX + '/docs').text
        assert 'paths' in client.get(root_path + PREFIX + '/openapi.json').json()
        chat = client.post(root_path + '/v1/chat/completions', json={}, headers={'X-Request-ID': 'chat-path'})
        assert chat.status_code == 400
        assert chat.json()['error']['code'] == 'invalid_model'
        assert chat.headers['x-request-id'] == 'chat-path'
        audio = client.post(root_path + '/v1/audio/transcriptions', headers={'X-Request-ID': 'audio-path'})
        assert audio.status_code == 400
        assert audio.json()['error']['code'] == 'missing_file'
        assert audio.headers['x-request-id'] == 'audio-path'
        assert client.options(root_path + '/v1/audio/transcriptions', headers={'Origin': 'null', 'Access-Control-Request-Method': 'POST'}).headers['access-control-allow-origin'] == '*'


def test_system_metrics_fields_remain_available(monkeypatch):
    monkeypatch.setattr(system_service.subprocess, 'run', lambda *args, **kwargs: subprocess.CompletedProcess(args, 0, 'one\ntwo\n', ''))
    with TestClient(create_compute_app()) as client:
        metrics = client.get(PREFIX + '/system/status.json').json()
        assert {'host_name', 'host_ip', 'cpu_count', 'cpu_load_1', 'cpu_usage_percent', 'cpu_temp_celsius', 'disk_total_gb', 'disk_free_gb', 'disk_used_gb', 'disk_percent', 'ram_total_gb', 'ram_used_gb', 'ram_available_gb', 'ram_free_gb', 'ram_percent', 'docker_images', 'docker_all_container', 'docker_running_container', '@timestamp', 'timestamp', 'unixtime', 'message', 'agent_type', 'agent_id'} <= metrics.keys()
        assert metrics['cpu_count'] > 0
        assert metrics['ram_total_gb'] > 0
        assert metrics['docker_images'] == '2'
