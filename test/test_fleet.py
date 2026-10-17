"""Exercise fleet editing, persistent routing and live metadata through the HTTP API."""

import asyncio
import json
import stat

import httpx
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


def test_audio_configuration_is_scoped_atomic_and_survives_restart(tmp_path):
    path = tmp_path / 'config.json'
    path.write_text(json.dumps({'compute': {'susi_api_key': 'operator-key', 'endpoints': [{'url': CLOUD, 'api_key': 'chat-only'}]}}))
    headers = {'Authorization': 'Bearer operator-key'}
    with TestClient(create_compute_app(config_path=path)) as client:
        stt, tts = CONFIG + '/stt', CONFIG + '/tts'
        original = client.get(tts).json()
        body = {'revision': original['revision'], 'endpoints': [{'provider': 'openai', 'url': CLOUD + '/audio/transcriptions', 'api_key': 'stt-only'}],
                'models': [{'name': 'whisper-large', 'alias': 'smart', 'endpoints': [CLOUD]}]}
        assert client.put(stt, json=body).status_code == 401
        saved = client.put(stt, json=body, headers=headers)
        assert saved.status_code == 200 and 'stt-only' not in saved.text
        assert saved.json()['endpoints'][0]['url'] == CLOUD
        assert saved.json()['endpoints'][0]['key_configured']
        assert client.put(tts, json=body, headers=headers).status_code == 409
        body.update(revision=saved.json()['revision'], endpoints=[{'provider': 'openai', 'url': CLOUD}],
                    models=[{'name': 'speak', 'alias': 'small', 'voice': 'coral'}])
        voice = client.put(tts, json=body, headers=headers).json()
        assert not voice['endpoints'][0]['key_configured']
        bad = {**body, 'revision': voice['revision'], 'models': [{'name': 'speak', 'endpoints': [LOCAL]}]}
        assert client.put(tts, json=bad, headers=headers).status_code == 422
        assert client.get(stt).json()['models'] == [{'name': 'whisper-large', 'ranking': 0, 'endpoints': [CLOUD]}]
    with TestClient(create_compute_app(config_path=path)) as client:
        assert client.get(tts).json()['models'][0]['voice'] == 'coral'
        assert client.get(stt).json()['endpoints'][0]['key_configured']
        assert client.get(CONFIG).json()['endpoints'][0]['key_configured']
    assert set(json.loads(path.read_text())['compute']) == {'susi_api_key', 'endpoints', 'stt', 'tts'}


def test_transcription_balances_concurrent_and_sequential_uploads_and_monitors_real_load(tmp_path):
    a, b, down = ['http://' + host + '.test/v1' for host in ('a', 'b', 'down')]
    fleet = {'endpoints': [{'url': url, 'api_key': 'stt-key'} for url in (a, b, down)],
             'models': [{'name': 'asr', 'alias': 'smart', 'ranking': 9},
                        {'name': 'cheap', 'alias': 'small', 'ranking': 1, 'endpoints': [a]}]}
    async def scenario():
        first, resume = asyncio.Event(), asyncio.Event()
        posts = []
        async def provider(request):
            assert request.headers['authorization'] == 'Bearer stt-key'
            if request.url.host == 'down.test':
                raise httpx.ConnectError('offline')
            if request.method == 'GET':
                return httpx.Response(200, json={'data': [{'id': 'asr'}, {'id': 'cheap'}]})
            assert request.url.path == '/v1/audio/transcriptions'
            assert b'filename="clip.webm"' in request.content and b'Content-Type: audio/webm' in request.content
            model, = [name for name in ('asr', 'cheap') if f'\r\n{name}\r\n'.encode() in request.content]
            assert b'audio-data' in request.content
            posts.append((request.url.host, model))
            if len(posts) == 1:
                first.set()
                await resume.wait()
            return httpx.Response(200, json={'text': 'recognized'})
        settings = ComputeSettings(stt=fleet, endpoints=['chat-only.test:8000'], speech=[])
        app = create_compute_app(settings, config_path=tmp_path/'config.json', chat_transport=httpx.MockTransport(provider))
        async with app.router.lifespan_context(app), httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                                                                     base_url='http://brain.test') as client:
            def post():
                return client.post('/v1/audio/transcriptions', data={'model': 'smart'}, headers={'Authorization': 'Bearer caller-key'},
                                   files={'file': ('clip.webm', b'audio-data', 'audio/webm')})
            pending = asyncio.create_task(post())
            await asyncio.wait_for(first.wait(), 2)
            status = (await client.get('/api/v1/compute/monitoring/stt')).json()['endpoints']
            assert [x['url'] for x in status] == [a, b, down]
            assert status[1]['inventory'] == ['asr', 'cheap'] and status[2]['inventory'] is None
            assert status[0]['models'][0]['active_requests'] == status[0]['active_requests'] == 1
            assert 'cheap' not in [x['name'] for x in status[1]['models']]
            assert status[2]['status'] == 'unavailable' and status[2]['models'][0]['advertised'] is None
            assert (await client.get('/api/v1/compute/chat/connections')).json()['active_connections'] == 1
            assert (await post()).json() == {'text': 'recognized'}
            resume.set()
            assert (await pending).json() == {'text': 'recognized'}
            assert (await post()).status_code == (await post()).status_code == 200
            assert posts == [('a.test', 'asr'), ('b.test', 'asr'), ('a.test', 'cheap'), ('a.test', 'asr')]
            assert (await client.get('/api/v1/compute/chat/connections')).json()['active_connections'] == 0
            rows = (await client.get('/api/v1/compute/monitoring/models')).json()['models']
            assert {(row['endpoint'], row['model']): row['routed_requests'] for row in rows} == {
                (a, 'asr'): 2, (b, 'asr'): 1, (down, 'asr'): 0, (a, 'cheap'): 1,
            }
            path = CONFIG + '/stt'
            latest = (await client.get(path)).json()
            body = {'revision': latest['revision'], 'endpoints': [{'url': url, 'provider': 'openai'} for url in (a, b, down)],
                    'models': [dict(route, endpoints=[]) for route in latest['models']]}
            updated = await client.put(path, json=body)
            assert updated.is_success
            assert (await post()).status_code == 503
            body['revision'] = updated.json()['revision']
            body['models'][1]['endpoints'] = [b]
            assert (await client.put(path, json=body)).is_success
            assert (await post()).json() == {'text': 'recognized'}
            assert posts[4:] == [('b.test', 'cheap')]
    asyncio.run(scenario())


def test_configured_stt_route_never_falls_back_to_local_or_cloud_on_failure(tmp_path):
    calls = []
    def handler(request):
        calls.append(request.method)
        return httpx.Response(200, json={'data': []})
    fleet = {'endpoints': [{'url': CLOUD}], 'models': [{'name': 'not-installed', 'alias': 'tiny'}]}
    app = create_compute_app(ComputeSettings(stt=fleet), config_path=tmp_path/'config.json', chat_transport=httpx.MockTransport(handler))
    with TestClient(app) as client:
        result = client.post('/v1/audio/transcriptions', files={'file': ('clip.wav', b'bytes')}, data={'model': 'small'})
        assert result.status_code == 503 and calls == ['GET']
        snapshot = client.get('/api/v1/compute/monitoring/stt').json()
        assert snapshot['endpoints'][0]['models'][0]['advertised'] is False


def test_calibration_honors_managed_tts_service_credentials_and_assignments(tmp_path):
    urls = ['http://one.test/v1', 'http://two.test/v1', 'http://three.test/v1']
    shared = [{'provider': 'ollama', 'url': url} for url in urls]
    tts = {'endpoints': [shared[0], {**shared[1], 'api_key': 'tts-only'}, shared[2]],
           'models': [{'name': 'voice', 'voice': 'marin', 'endpoints': urls[:2]}]}
    settings = ComputeSettings(endpoints=shared, speech=['old-voice'], tts=tts)
    with TestClient(create_compute_app(settings, config_path=tmp_path/'config.json')) as client:
        result = client.get('/api/v1/compute/calibration').json()
        assert result['speech_models'] == [{'name': 'voice', 'voice': 'marin', 'endpoints': urls[:1]}]
        assert 'tts-only' not in str(result)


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
        assert calls == [] and set(rows) == {'unused', 'echo', 'reader'}
        assert rows['unused']['endpoint'] is None and rows['unused']['endpoint_active_requests'] is None
        assert rows['reader']['categories'] == [{'service': 'tts', 'selector': 'on', 'ranking': 0}]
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


def test_model_load_precedes_host_load_and_is_shared_between_service_aliases():
    from src.fleet_monitor import model_overview
    from src.routing import ChatRouting

    settings = ComputeSettings(endpoints=[{'url': LOCAL, 'provider': 'ollama'}, {'url': CLOUD}],
        speech=[], smart=[{'name': 'echo', 'endpoints': [LOCAL]}, {'name': 'busy', 'endpoints': [CLOUD]}],
        stt={'endpoints': [{'url': LOCAL}, {'url': CLOUD}], 'models': [
            {'name': 'echo:latest', 'alias': 'dictate', 'endpoints': [LOCAL]},
            {'name': 'busy', 'alias': 'dictate', 'ranking': 100, 'endpoints': [CLOUD]}]})
    routing = ChatRouting(settings, settings.chat_endpoints)
    local, cloud = routing.endpoints
    routing.reserve(local, 'other', 'chat')
    routing.reserve(local, 'other', 'chat')
    routing.reserve(cloud, 'busy', 'chat')
    inventories = [['Echo'], ['busy']]
    endpoint, model, lease = routing.select('smart', inventories)
    assert (endpoint.url, model) == (LOCAL, 'Echo')
    # Both models now have one request. The less busy host wins the audio assignment.
    remote = settings.audio_endpoints('stt')
    choices = [(remote[0], 'echo:latest', 0, None), (remote[1], 'busy', 100, None)]
    assert routing.select_audio('stt', choices)[0].url == CLOUD
    lease.release()
    assert routing.select_audio('stt', choices)[0].url == LOCAL
    rows = {row.endpoint: row for row in model_overview(routing).models}
    assert len(model_overview(routing).models) == 2
    assert {route.selector for route in rows[LOCAL].categories} == {'smart', 'on'}
    assert (rows[LOCAL].active_requests, rows[LOCAL].routed_requests) == (1, 2)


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
                call = chat.routing.reserve(endpoint, 'echo:latest', 'stt')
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
