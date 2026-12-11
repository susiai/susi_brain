"""Exercise fleet editing, persistent routing and live metadata through the HTTP API."""

import asyncio
import json
import stat

import httpx
import pytest
from fastapi.testclient import TestClient

from src.config import ComputeSettings
from src.main import create_compute_app

CONFIG = '/api/v1/compute/configuration'
MONITOR = '/api/v1/compute/monitoring/endpoints'
CHAT = '/v1/chat/completions'
PAYLOAD = {'model': 'small', 'messages': [{'role': 'user', 'content': 'Hello'}]}
LOCAL = 'http://ollama.test/service/v1'
CLOUD = 'https://cloud.test/api/v1'


def edit(snapshot):
    return {
        'revision': snapshot['revision'],
        'endpoints': [{k: endpoint[k] for k in ('url', 'provider')} for endpoint in snapshot['endpoints']],
        'smart': snapshot['smart'], 'small': snapshot['small'],
    }


def test_default_ollama_inventory_and_persistent_removal(tmp_path):
    path = tmp_path / 'config.json'
    def ollama(request):
        assert request.method == 'GET' and request.url.host == 'localhost' and request.url.port == 11434
        metadata = {'/v1/models': {'data': [{'id': 'local-model:latest'}]},
                    '/api/ps': {'models': []}, '/api/version': {'version': 'test'}}
        return httpx.Response(200, json=metadata[request.url.path])

    transport = httpx.MockTransport(ollama)
    with TestClient(create_compute_app(config_path=path, chat_transport=transport)) as client:
        initial = client.get(CONFIG).json()
        assert initial['endpoints'] == [{'url': 'http://localhost:11434/v1', 'provider': 'ollama', 'key_configured': False}]
        assert initial['small'] == initial['smart'] == []
        assert client.get(MONITOR).json()['endpoints'][0]['inventory'] == ['local-model:latest']
        assert not path.exists()
        assert client.put(CONFIG, json={**edit(initial), 'endpoints': []}).is_success

    with TestClient(create_compute_app(config_path=path, chat_transport=transport)) as client:
        assert client.get(CONFIG).json()['endpoints'] == []
        assert client.get(MONITOR).json()['endpoints'] == []


def test_configured_pairs_balance_persist_and_remain_private(tmp_path, monkeypatch):
    monkeypatch.setenv('FLEET_TEST_KEY', 'test-upstream-key')
    path = tmp_path / 'config.json'
    initial = {'server': {'port': 8043}, 'compute': {'endpoints': [{'url': CLOUD, 'api_key_env': 'FLEET_TEST_KEY'}],
               'speech': ['phonon'], 'susi_api_key': 'operator-key'}}
    path.write_text(json.dumps(initial))
    heard = []
    def provider(request):
        if request.url.host == 'cloud.test':
            assert request.headers['authorization'] == 'Bearer test-upstream-key'
        else:
            assert 'authorization' not in request.headers
        if request.method == 'GET':
            return httpx.Response(200, json={'data': [{'id': 'shared'}, {'id': 'other'}]})
        heard.append((request.url.host, json.loads(request.content)['model']))
        return httpx.Response(200, json={'model': heard[-1][1]})

    def app():
        return create_compute_app(config_path=path, chat_transport=httpx.MockTransport(provider))

    headers = {'Authorization': 'Bearer operator-key'}
    with TestClient(app()) as client:
        state = client.get(CONFIG).json()
        assert state['requires_key'] and state['endpoints'][0]['key_configured']
        assert 'upstream-key' not in str(state) and 'FLEET_TEST_KEY' not in str(state)
        change = edit(state)
        change['endpoints'].append({'provider': 'ollama', 'url': LOCAL.removesuffix('/v1')})
        change['small'] = [{'name': 'shared', 'endpoints': [LOCAL]}]
        change['smart'] = [{'name': 'other', 'ranking': 80}]
        assert client.put(CONFIG, json=change).status_code == 401
        assert client.put(CONFIG, json=change, headers={**headers, 'Origin': 'https://example.com'}).status_code == 403
        saved = client.put(CONFIG, json=change, headers=headers)
        assert saved.status_code == 200, saved.text
        assert saved.json()['endpoints'][1]['url'] == LOCAL
        assert 'test-upstream-key' not in saved.text
        assert client.put(CONFIG, json=change, headers=headers).status_code == 409
        assert client.post(CHAT, json=PAYLOAD).status_code == 200
        assert heard == [('ollama.test', 'shared')]
        for _ in range(4):
            assert client.post(CHAT, json={**PAYLOAD, 'model': 'smart'}).status_code == 200
        assert [host for host, _ in heard[1:]] == ['cloud.test', 'ollama.test'] * 2
    stored = json.loads(path.read_text())
    assert 'test-upstream-key' not in path.read_text() and stored['compute']['endpoints'][0]['api_key_env'] == 'FLEET_TEST_KEY'
    assert stored['server'] == initial['server'] and stored['compute']['speech'] == ['phonon']
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    with TestClient(app()) as client:
        assert client.post(CHAT, json=PAYLOAD).status_code == 200 and heard[-1][0] == 'ollama.test'
        body = edit(client.get(CONFIG).json())
        body['small'][0]['endpoints'] = []
        body['endpoints'][0]['url'] = 'https://replacement.test/v1'
        changed = client.put(CONFIG, json=body, headers=headers)
        assert changed.status_code == 200 and not changed.json()['endpoints'][0]['key_configured']
        assert client.post(CHAT, json=PAYLOAD).status_code == 503


def test_shared_chat_rankings_survive_restart_and_clear_independently_of_routes(tmp_path):
    path = tmp_path / 'config.json'
    path.write_text(json.dumps({'compute': {'endpoints': [{'url': CLOUD}],
        'smart': [{'name': 'Shared', 'ranking': 9}], 'small': ['shared']}}))
    with TestClient(create_compute_app(config_path=path)) as client:
        before = client.get(CONFIG).json()
        assert before['rankings'] == {'shared': 9}
        body = dict(edit(before), rankings={'Shared': -2.5, 'Idle': 0})
        saved = client.put(CONFIG, json=body).json()
        assert saved['rankings'] == {'shared': -2.5, 'idle': 0}
        assert saved['small'][0]['ranking'] == saved['smart'][0]['ranking'] == -2.5
        rows = client.get('/api/v1/compute/monitoring/models').json()['models']
        assert all(row['model'].lower() != 'idle' for row in rows)
        assert {category['ranking'] for row in rows for category in row['categories'] if category['service'] == 'chat'} == {-2.5}

    with TestClient(create_compute_app(config_path=path)) as client:
        state = client.get(CONFIG).json()
        assert state['rankings'] == saved['rankings']
        legacy = edit(state)
        legacy['smart'][0]['ranking'] = 6
        updated = client.put(CONFIG, json=legacy).json()
        assert updated['rankings'] == {'shared': 6, 'idle': 0}
        cleared = client.put(CONFIG, json=dict(edit(updated), rankings={})).json()
        assert cleared['rankings'] == {}
        assert cleared['smart'][0]['ranking'] == cleared['small'][0]['ranking'] == 0
        assert client.put(CONFIG, json=dict(edit(cleared), rankings={'idle': 'invalid'})).status_code == 422


def test_invalid_and_external_changes_do_not_overwrite_the_configuration(tmp_path):
    path = tmp_path / 'config.json'
    with TestClient(create_compute_app(config_path=path)) as client:
        body = edit(client.get(CONFIG).json())
        body['small'] = [{'name': 'model', 'endpoints': [CLOUD]}]
        assert client.put(CONFIG, json=body).status_code == 422
        assert not path.exists()
        body['endpoints'] = [{'provider': 'openai', 'url': CLOUD, 'api_key': 'a-test-key'}]
        result = client.put(CONFIG, json=body)
        assert result.status_code == 200 and 'a-test-key' not in result.text
        body = edit(result.json())
        path.write_text('{"compute":{"small":[]}}')
        assert client.put(CONFIG, json=body).json()['code'] == 'file_changed'
        assert json.loads(path.read_text()) == {'compute': {'small': []}}


def test_live_inventory_residency_and_independent_provider_failures(tmp_path):
    calls = []
    def metadata(request):
        calls.append((request.url.host, request.url.path))
        assert request.method == 'GET'
        if request.url.host == 'down.test':
            raise httpx.ConnectError('Offline')
        if request.url.host == 'cloud.test':
            assert request.url.path == '/api/v1/models'
            return httpx.Response(200, json={'data': []})
        assert request.headers['authorization'] == 'Bearer fleet-key'
        if request.url.path.endswith('/models'):
            return httpx.Response(200, json={'data': [{'id': 'chat:latest'}, {'id': 'spare:latest'}]})
        if request.url.path == '/service/api/ps':
            return httpx.Response(200, json={'models': [{'name': 'chat:latest', 'size': 1024, 'size_vram': 768}]})
        assert request.url.path == '/service/api/version'
        return httpx.Response(502)

    settings = ComputeSettings(endpoints=[{'provider': 'ollama', 'url': LOCAL, 'api_key': 'fleet-key'},
                                          {'url': CLOUD}, {'url': 'http://down.test/v1'}])
    with TestClient(create_compute_app(settings, config_path=tmp_path/'config.json',
                                       chat_transport=httpx.MockTransport(metadata))) as client:
        result = client.get(MONITOR)
        assert result.status_code == 200 and 'fleet-key' not in result.text
        local, cloud, down = result.json()['endpoints']
        assert (local['status'], local['version'], local['errors']) == ('partial', None, {'version': 'inventory_http_502'})
        assert local['inventory'] == ['chat:latest', 'spare:latest']
        assert local['resident'][0]['size_vram'] == 768
        assert (cloud['status'], cloud['inventory'], cloud['resident']) == ('online', [], None)
        assert down['status'] == 'unavailable' and down['inventory'] is None
        assert len(calls) == 5


def test_reconfiguration_during_discovery_keeps_inventories_and_reservations_paired(tmp_path):
    async def scenario():
        started, proceed = asyncio.Event(), asyncio.Event()
        posted = []
        async def provider(request):
            if request.method == 'GET':
                if request.url.host == 'old.test':
                    started.set()
                    await proceed.wait()
                return httpx.Response(200, json={'data': [{'id': 'model'}]})
            posted.append(request.url.host)
            return httpx.Response(200, json={})

        settings = ComputeSettings(endpoints=['old.test:11434'], small=['model'])
        app = create_compute_app(settings, config_path=tmp_path/'config.json', chat_transport=httpx.MockTransport(provider))
        async with app.router.lifespan_context(app), httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                                                                     base_url='http://brain.test') as client:
            pending = asyncio.create_task(client.post(CHAT, json=PAYLOAD))
            await asyncio.wait_for(started.wait(), 2)
            change = edit((await client.get(CONFIG)).json())
            change['endpoints'] = [{'url': 'http://new.test/v1', 'provider': 'openai'}]
            assert (await client.put(CONFIG, json=change)).status_code == 200
            assert (await client.post(CHAT, json=PAYLOAD)).status_code == 200
            proceed.set()
            assert (await pending).status_code == 200
            assert posted == ['new.test', 'old.test']
            assert (await client.get('/api/v1/compute/chat/connections')).json()['active_connections'] == 0
    asyncio.run(scenario())


def test_cli_loads_saved_fleet_and_preserves_legacy_server_settings(tmp_path, monkeypatch):
    import uvicorn
    from src.cli import main

    path = tmp_path / 'config.json'
    path.write_text(json.dumps({'compute': {'endpoints': [{'url': CLOUD}], 'small': ['saved']}}))
    legacy = tmp_path / 'old.json'
    legacy.write_text(json.dumps({'server': {'port': 8123}, 'compute': {'small': ['old'], 'speech': ['voice']}}))
    starts = []
    monkeypatch.setattr(uvicorn, 'run', lambda app, **kw: starts.append((app.state.settings, kw['port'])))
    main(['compute'])
    main(['compute', '--config', str(legacy)])
    assert starts[0][0].small == ['saved'] and starts[0][0].chat_endpoints[0].url == CLOUD
    settings, port = starts[1]
    assert settings.small == ['saved'] and settings.speech == ['voice'] and port == 8123


def test_audio_configuration_is_scoped_atomic_and_survives_restart(tmp_path, monkeypatch, local_stt_doubles):
    monkeypatch.setattr('src.stt.local.ModelFiles.load', lambda self, name: object())
    path = tmp_path / 'config.json'
    path.write_text(json.dumps({'compute': {'susi_api_key': 'operator-key', 'endpoints': [{'url': CLOUD, 'api_key': 'chat-only'}]}}))
    headers = {'Authorization': 'Bearer operator-key'}
    with TestClient(create_compute_app(config_path=path)) as client:
        stt, tts = CONFIG + '/stt', CONFIG + '/tts'
        original = client.get(tts).json()
        body = {'revision': original['revision'], 'models': ['tiny.en', 'medium']}
        assert client.put(stt, json=body).status_code == 401
        saved = client.put(stt, json=body, headers=headers)
        assert saved.status_code == 200 and saved.json()['models'] == body['models']
        body = {'revision': original['revision'], 'synthesis': {'voices': ['anna'], 'default_voice': 'anna'}}
        assert client.put(tts, json=body, headers=headers).status_code == 409
        body['revision'] = saved.json()['revision']
        voice = client.put(tts, json=body, headers=headers).json()
        assert voice['synthesis']['default_voice'] == 'anna'
        bad = {**body, 'revision': voice['revision'], 'synthesis': {'voices': ['fake'], 'default_voice': 'fake'}}
        assert client.put(tts, json=bad, headers=headers).status_code == 422
        assert client.get(stt).json()['models'] == ['tiny.en', 'medium']
    with TestClient(create_compute_app(config_path=path)) as client:
        assert client.get(tts).json()['synthesis']['default_voice'] == 'anna'
        assert client.get(stt).json()['models'] == ['tiny.en', 'medium']
        assert client.get(CONFIG).json()['endpoints'][0]['key_configured']
    assert set(json.loads(path.read_text())['compute']) == {'susi_api_key', 'endpoints', 'stt', 'tts'}


def test_overview_uses_configured_pairs_normalized_counts_and_survives_edits(tmp_path):
    calls = []
    def provider(request):
        calls.append(request.method)
        if request.method == 'GET':
            return httpx.Response(200, json={'data': [{'id': 'Echo:latest'}, {'id': 'other'}]})
        return httpx.Response(429)

    endpoint = {'url': LOCAL, 'provider': 'ollama', 'api_key': 'hidden-key'}
    settings = ComputeSettings(endpoints=[endpoint, {'url': CLOUD}],
        small=[{'name': 'echo', 'endpoints': [LOCAL]}], smart=[{'name': 'unused', 'endpoints': []}],
        tts={'endpoints': [endpoint], 'models': [{'name': 'reader', 'alias': 'narrator'}]})
    app = create_compute_app(settings, config_path=tmp_path/'config.json', chat_transport=httpx.MockTransport(provider))
    with TestClient(app) as client:
        path = '/api/v1/compute/monitoring/models'
        def snapshot():
            response = client.get(path)
            assert response.status_code == 200 and response.headers['cache-control'] == 'no-store'
            assert 'hidden-key' not in response.text
            return {row['model']: row for row in response.json()['models']}
        rows = snapshot()
        assert calls == [] and set(rows) == {'unused', 'echo'}
        assert rows['unused']['endpoint'] is None and rows['unused']['endpoint_active_requests'] is None
        assert rows['echo']['endpoint'] == LOCAL and rows['echo']['tokens_per_second'] is None
        assert client.post(CHAT, json=PAYLOAD).status_code == 429
        calibration = app.state.calibration
        lease = calibration.chat.routing.reserve(calibration.chat.endpoints[0], 'ECHO:latest')
        try:
            assert client.put(CONFIG, json=edit(client.get(CONFIG).json())).status_code == 200
            row = snapshot()['echo']
            assert row['active_requests'] == row['endpoint_active_requests'] == row['routed_requests'] == 1
        finally:
            lease.release()
        assert snapshot()['echo']['active_requests'] == 0
        assert sorted(calls) == ['GET', 'GET', 'POST']


def test_busy_calibration_reservation_excludes_all_models_of_that_provider():
    from src.shared.http.errors import ServiceError
    from src.routing import ChatRouting

    settings = ComputeSettings(endpoints=[{'url': LOCAL, 'provider': 'ollama'}, {'url': CLOUD}],
        speech=[], smart=[{'name': 'echo', 'endpoints': [LOCAL]}, {'name': 'busy', 'endpoints': [CLOUD]}],
        tts={'endpoints': [{'url': LOCAL}, {'url': CLOUD}], 'models': [
            {'name': 'echo:latest', 'alias': 'dictate', 'endpoints': [LOCAL]},
            {'name': 'busy', 'alias': 'dictate', 'ranking': 100, 'endpoints': [CLOUD]}]})
    routing = ChatRouting(settings, settings.chat_endpoints)
    local, cloud = routing.endpoints
    routing.reserve(local, 'other', 'chat')
    routing.reserve(local, 'other', 'chat')
    calibration = routing.reserve(cloud, 'busy')
    inventories = [['Echo'], ['busy']]
    with pytest.raises(ServiceError, match='busy'):
        routing.select('smart', inventories)
    calibration.release()
    endpoint, model, lease = routing.select('smart', inventories)
    assert (endpoint.url, model) == (CLOUD, 'busy')
    lease.release()


def test_live_balancing_feed_tracks_short_calls_calibration_and_removed_targets(tmp_path):
    from src.fleet_monitor import model_events

    async def scenario():
        settings = ComputeSettings(endpoints=[{'url': LOCAL, 'provider': 'ollama'}], small=['echo'], speech=[])
        app = create_compute_app(settings, config_path=tmp_path/'config.json')
        chat = app.state.calibration.chat
        first, second = model_events(chat), model_events(chat)

        async def frame(feed):
            data = await asyncio.wait_for(anext(feed), timeout=2)
            assert data.endswith('\n\n')
            return json.loads(next(line[6:] for line in data.splitlines() if line.startswith('data: ')))

        async with httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url='http://brain') as client:
            try:
                await asyncio.gather(frame(first), frame(second))
                endpoint = chat.endpoints[0]
                short = chat.routing.reserve(endpoint, 'Echo', 'chat')
                short.release()
                short.release()
                call = chat.routing.reserve(endpoint, 'echo:latest', 'tts')
                probe = chat.routing.reserve(endpoint, 'echo')
                a, b = await asyncio.gather(frame(first), frame(second))
                row, = a['models']
                assert b['models'] == [row]
                assert (row['active_requests'], row['calibration_requests'], row['routed_requests']) == (2, 1, 2)
                assert row['last_routed_at'] and a['other_activity'] == []
                current = edit((await client.get(CONFIG)).json())
                assert (await client.put(CONFIG, json={**current, 'small': []})).is_success
                updated = await frame(second)
                assert updated['models'] == []
                live, = updated['other_activity']
                assert live['endpoint'] == LOCAL and live['active_requests'] == 2
                call.release()
                probe.release()
                retired, = (await frame(first))['other_activity']
                assert (retired['active_requests'], retired['calibration_requests'], retired['routed_requests']) == (0, 0, 2)
                assert retired['last_routed_at'] == row['last_routed_at']
                await second.aclose()
                second = model_events(chat)
                assert (await frame(second))['other_activity'] == [retired]
            finally:
                await first.aclose()
                await second.aclose()
                assert not chat.routing.activity.listeners

    asyncio.run(scenario())
