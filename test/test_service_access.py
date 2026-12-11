"""Round-trip service access records through the operator API and the public inference routes."""

import json
import sqlite3
import time
from datetime import UTC, datetime, timedelta

import httpx
import pytest
from fastapi.testclient import TestClient

from src.access_archive import CHUNK
from src.config import ComputeSettings
from src.main import create_compute_app
from realtime_helpers import builder_session

BASE = '/api/v1/compute/monitoring/access/'
AUTH = {'Authorization': 'Bearer operator-key'}


def dashboard(client, service, **filters):
    result = client.get(BASE + service, params=filters, headers=AUTH)
    assert result.status_code == 200, result.text
    return result.json()


def body(client, page, row, side, **filters):
    path = BASE + '/'.join([page['service'], page['day'], row['id'], side])
    result = client.get(path, params=filters, headers=AUTH)
    assert result.status_code == 200
    assert result.headers['cache-control'] == 'no-store'
    assert result.headers['content-type'] == 'application/octet-stream'
    assert len(result.content) == int(result.headers['content-length'])
    return result.content


def test_service_days_filters_paging_and_exact_bodies_across_restart(tmp_path):
    logs = tmp_path / 'logs'
    settings = ComputeSettings(request_log_directory=logs, susi_api_key='operator-key',
                               endpoints=['provider:8080'], small=['small-model'])
    prompt = 'Grüße ' * 15000
    delta = {'choices': [{'delta': {'content': prompt}}]}
    def upstream(request):
        if request.method == 'GET':
            return httpx.Response(200, json={'data': [{'id': 'small-model'}]})
        return httpx.Response(200, text='data: ' + json.dumps(delta) + '\n\ndata: [DONE]\n\n',
                              headers={'content-type': 'text/event-stream'})
    app = create_compute_app(settings, chat_transport=httpx.MockTransport(upstream))
    with TestClient(app, client=('192.0.2.1', 3456)) as client:
        for path in ['/v1/models', '/api/v1/compute/stt/models', '/api/v1/compute/tts/models']:
            assert client.get(path).status_code == 200
        data = json.dumps({'model': 'small', 'messages': [{'role': 'user', 'content': prompt}], 'stream': True}).encode()
        response = client.post('/v1/chat/completions', content=data, headers={'content-type': 'application/json',
                               'x-forwarded-for': '203.0.113.99', 'x-request-id': 'stream-42'})
        assert response.status_code == 200 and len(response.content) > CHUNK
        bad = client.post('/v1/chat/completions', json={'model': 'missing'})
        assert bad.status_code == 400
        multipart = client.build_request('POST', '/v1/audio/transcriptions',
            files={'file': ('clip.webm', b'\x1aE\xdf\xa3' * 18000, 'audio/webm')}, data={'model': 'unavailable'})
        wire = multipart.read()
        failed_upload = client.send(multipart)
        assert failed_upload.status_code >= 400
        page = dashboard(client, 'stt')
        upload = page['operations'][0]
        assert upload['request']['complete'] and body(client, page, upload, 'request') == wire
        assert body(client, page, upload, 'response') == failed_upload.content
    with TestClient(create_compute_app(settings)) as client:
        page = dashboard(client, 'text', status=200, ip='192.0.2.1', min_seconds=0, max_seconds=100, limit=1)
        assert page['days'] == [page['day']] and page['next_before']
        row, = page['operations']
        assert row['correlation_id'] == 'stream-42' and row['outcome'] == 'completed'
        assert row['model'] == 'small-model' and row['response']['complete']
        assert body(client, page, row, 'request') == data
        assert body(client, page, row, 'response') == response.content
        assert body(client, page, row, 'response', limit_bytes=CHUNK+11) == response.content[:CHUNK+11]
        assert body(client, page, row, 'response', offset_bytes=CHUNK-5, limit_bytes=21) == response.content[CHUNK-5:CHUNK+16]
        assert body(client, page, row, 'response', offset_bytes=len(response.content)) == b''
        older = dashboard(client, 'text', status=200, before=page['next_before'])
        assert [r['path'] for r in older['operations']] == ['/v1/models']
        rejected, = dashboard(client, 'text', status=400)['operations']
        assert body(client, page, rejected, 'response') == bad.content and rejected['outcome'] == 'failed'
        assert not dashboard(client, 'text', ip='203.0.113.99')['operations']
        assert not dashboard(client, 'text', day='2000-01-01')['operations']
        for filters in ({'min_seconds': 5, 'max_seconds': 1}, {'ip': 'invalid'}, {'max_seconds': -1}):
            assert client.get(BASE + 'text', params=filters, headers=AUTH).status_code == 422
        assert client.get(BASE + f'tts/{page["day"]}/{row["id"]}/response', headers=AUTH).status_code == 404
        for service in ('text', 'stt', 'tts'):
            path = logs / service / (page['day'] + '.sqlite3')
            assert path.stat().st_mode & 0o077 == 0


def test_websocket_and_grant_redaction():
    app = create_compute_app(ComputeSettings(susi_api_key='operator-key'))
    with TestClient(app) as client:
        issued = client.post('/v1/realtime/client_secrets', headers=AUTH, json=builder_session())
        assert issued.status_code == 200
        token = issued.json()['value']
        with client.websocket_connect('/v1/realtime?model=pocket-tts',
                subprotocols=['realtime', 'openai-insecure-api-key.' + token]) as ws:
            assert ws.receive_json()['type'] == 'session.created'
            ws.send_text('bad event')
            error = ws.receive_json()
            assert error['type'] == 'error'
            assert ws.receive()['type'] == 'websocket.close'
        page = dashboard(client, 'tts')
        session, grant = page['operations']
        assert session['method'] == 'WS' and session['status'] == 101 and session['close_code'] == 1000
        assert session['outcome'] == 'failed'
        events = [json.loads(line) for line in body(client, page, session, 'response').splitlines()]
        assert json.loads(events[-2]['text']) == error
        assert b'bad event' in body(client, page, session, 'request')
        safe = body(client, page, grant, 'response')
        assert grant['response']['redacted'] and json.loads(safe)['value'] == '[redacted]'
        assert json.loads(safe)['session'] == issued.json()['session']
        file, = app.state.access_archives['tts'].directory.glob('*.sqlite3')
        for credential in (token.encode(), b'operator-key'):
            assert credential not in file.read_bytes()


def test_bearer_and_loopback_rules_for_metadata_and_body():
    guarded = create_compute_app(ComputeSettings(susi_api_key='operator-key'))
    with TestClient(guarded, base_url='http://localhost', client=('127.0.0.1', 1234)) as client:
        path = BASE + 'text/2026-01-01/00000000000000000000000000000000/request'
        for url in (BASE + 'text', path):
            assert client.get(url).status_code == 401
            assert client.get(url, headers={'Authorization': 'Bearer wrong'}).status_code == 401
            assert client.get(url, headers={**AUTH, 'Origin': 'http://other.example'}).status_code == 403
        assert client.get(BASE + 'text', headers=AUTH).status_code == 200
    with TestClient(create_compute_app(), base_url='http://localhost', client=('127.0.0.1', 1234)) as client:
        assert client.get(BASE + 'text').status_code == 200
        for headers in ({'Host': 'other.example'}, {'X-Forwarded-For': '127.0.0.1'}):
            assert client.get(BASE + 'text', headers=headers).status_code == 403
    with TestClient(create_compute_app(), base_url='http://localhost', client=('192.0.2.12', 1234)) as client:
        assert client.get(BASE + 'text', headers=AUTH).status_code == 403


def test_rotation_and_failed_writer_recovery(tmp_path, monkeypatch):
    from src import access_capture
    now = datetime.now(UTC)
    class Clock(datetime):
        @classmethod
        def now(cls, tz):
            return now
    monkeypatch.setattr(access_capture, 'datetime', Clock)
    with TestClient(create_compute_app(ComputeSettings(susi_api_key='operator-key',
                    request_log_directory=tmp_path / 'logs'))) as client:
        archive = client.app.state.access_archives['text']
        write = archive._write
        def unavailable(batch):
            raise sqlite3.OperationalError('unavailable')
        monkeypatch.setattr(archive, '_write', unavailable)
        response = client.get('/v1/models')
        assert response.status_code == 200
        assert dashboard(client, 'text')['storage']['error'] == 'write_failed'
        first = now.date().isoformat()
        now += timedelta(days=1)
        assert client.get('/v1/models').status_code == 200
        monkeypatch.setattr(archive, '_write', write)
        deadline = time.monotonic() + 4
        while archive.status()['pending'] and time.monotonic() < deadline:
            time.sleep(.02)
        page = dashboard(client, 'text', day=first)
        assert page['days'] == [now.date().isoformat(), first]
        assert page['storage'] == {'pending': 0, 'dropped_writes': 0, 'error': None}
        assert body(client, page, page['operations'][0], 'response') == response.content


def test_configuration_requests_are_routed_and_fleet_credentials_are_withheld():
    app = create_compute_app(ComputeSettings(susi_api_key='operator-key'))
    with TestClient(app) as client:
        path = '/api/v1/compute/configuration'
        for service in ('stt', 'tts'):
            endpoint = path + '/' + service
            response = client.get(endpoint)
            assert response.status_code == 200
            page = dashboard(client, service)
            row, = page['operations']
            assert row['path'] == endpoint and body(client, page, row, 'response') == response.content
        edit = b'{"endpoints":[{"api_key":"never-archive-this-credential"}]}'
        assert client.put(path, content=edit, headers=AUTH).status_code == 422
        page = dashboard(client, 'text')
        row, = page['operations']
        assert row['request']['redacted'] and row['request']['bytes'] == len(edit)
        assert not body(client, page, row, 'request')
        file, = app.state.access_archives['text'].directory.glob('*.sqlite3')
        assert b'never-archive-this-credential' not in file.read_bytes()


def test_interrupted_stream_exposes_only_bytes_observed_on_each_side(tmp_path):
    import asyncio
    from src.access_archive import ServiceArchive
    from src.access_capture import AccessCaptureMiddleware

    archive = ServiceArchive(tmp_path / 'text', tmp_path / 'public')
    day = datetime.now(UTC).date()
    prefix = b'x' * (CHUNK + 100)
    async def stream(scope, receive, send):
        await receive()
        await send({'type': 'http.response.start', 'status': 200, 'headers': [(b'content-type', b'text/event-stream')]})
        await send({'type': 'http.response.body', 'body': prefix, 'more_body': True})
        rows, _ = await asyncio.to_thread(archive.search, day, None, None, None, None, None, 5)
        opened, = rows
        assert opened['outcome'] == 'open' and opened['status'] == 200
        assert opened['response']['stored_bytes'] == CHUNK and not opened['response']['complete']
        assert b''.join(archive.chunks(day, opened['id'], 'response', CHUNK)) == prefix[:CHUNK]
        await send({'type': 'http.response.body', 'body': b'undelivered'})
    async def send(msg):
        if msg.get('body') == b'undelivered':
            raise BrokenPipeError()
    async def receive():
        return {'type': 'http.request', 'body': b'partial upload', 'more_body': True}
    try:
        scope = {'path': '/v1/chat/completions', 'method': 'POST', 'type': 'http',
                 'headers': [(b'content-length', b'8000')]}
        with pytest.raises(BrokenPipeError):
            asyncio.run(AccessCaptureMiddleware(stream, {'text': archive})(scope, receive, send))
        rows, _ = archive.search(day, None, None, None, None, None, 5)
        row, = rows
        assert row['outcome'] == 'disconnected'
        assert not row['response']['complete'] and not row['request']['complete']
        for side, expected in [('request', b'partial upload'), ('response', prefix)]:
            assert b''.join(archive.chunks(day, row['id'], side, row[side]['stored_bytes'])) == expected
    finally:
        archive.close()
