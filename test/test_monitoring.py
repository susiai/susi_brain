"""Verify server-wide request lifetimes, retention, pagination and UTC histograms."""

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from fastapi.testclient import TestClient
from fastapi import Request
from fastapi.responses import Response, StreamingResponse
from jsonschema import Draft202012Validator
from pydantic import ValidationError

from src.chat.chat_access import CHAT_COMPLETIONS_PATH, CHAT_LOG_CAPACITY
from src.config import ComputeSettings
from src.main import create_compute_app
from src.monitoring import INTERVALS, MAX_BUCKETS, RequestMonitor, RequestMonitoringMiddleware
from src.monitoring_api import ACTIVE, CHAT_REQUESTS, HISTOGRAM, LOG

PREFIX = '/api/v1/compute'
MONITOR = PREFIX + '/monitoring'
CHAT_LOG = MONITOR + '/chat-requests'


class Clock:
    def __init__(self):
        self.wall, self.mono = 86400 * 20000 + 59, 10.0
    def advance(self, seconds):
        self.wall += seconds
        self.mono += seconds


def monitor_for(capacity=10000):
    clock = Clock()
    return RequestMonitor(capacity, clock=lambda: clock.mono, wall_clock=lambda: clock.wall), clock


def begin(monitor, path=PREFIX + '/health/live'):
    return monitor.begin({'method': 'GET', 'path': path, 'state': {'correlation_id': 'same-correlation'},
                          'route': SimpleNamespace(path=path)})


def finish(monitor, record, *, status=200, error=None):
    monitor.response_started(record, {'status': status})
    monitor.sent_body(record, {'body': b'ok'})
    monitor.finish(record, error)


def test_workload_tracks_each_area_without_counting_its_own_polls(tmp_path, monkeypatch):
    settings = ComputeSettings(endpoints=[], tts={'endpoints': [], 'models': []}, data_path=tmp_path / 'files')
    def unexpected(request):
        pytest.fail(f'Dashboard contacted provider {request.url.path}')

    app = create_compute_app(settings, chat_transport=httpx.MockTransport(unexpected))
    with TestClient(app, root_path='/proxy') as client:
        path = '/proxy' + MONITOR + '/workload'
        assert client.get('/proxy/dashboard.html').is_success
        assert client.post('/proxy/v1/audio/transcriptions').status_code == 400
        assert client.get('/proxy' + PREFIX + '/data/search').status_code == 404
        assert client.post('/proxy' + PREFIX + '/data/search', json={'file': 'private.jsonl', 'query': 'private-query'}).status_code == 404
        assert client.get('/proxy' + MONITOR + '/histogram').is_success
        active = begin(app.state.request_monitor, CHAT_COMPLETIONS_PATH)
        try:
            response = client.get(path)
            assert response.headers['cache-control'] == 'no-store'
            view = response.json()
            counts = view['areas']
            assert counts['interface']['finished'] == 1
            assert counts['chat']['active'] == 1
            for area in ('files', 'search', 'transcription'):
                assert counts[area] == {'active': 0, 'finished': 1, 'failed': 1}
            assert counts['monitoring'] == dict.fromkeys(('active', 'finished', 'failed'), 0)
            assert view['transcription_mode'] == 'local' and view['synthesis_mode'] == 'disabled'
            assert view['calibration_phase'] == 'idle' and view['model_reservations'] == 0
            assert 'private' not in response.text
        finally:
            finish(app.state.request_monitor, active)

        def unavailable():
            raise OSError('Host statistics unavailable')
        monkeypatch.setattr('src.workload_api.host_utilization', unavailable)
        view = client.get(path).json()
        assert view['host'] is None
        assert view['areas']['chat'] == {'active': 0, 'finished': 1, 'failed': 0}
        assert view['areas']['monitoring'] == counts['monitoring']


@pytest.mark.parametrize('root_path', ['', '/proxy'])
def test_all_api_outcomes_are_logged_without_sensitive_paths_queries_or_payloads(root_path):
    app = create_compute_app(ComputeSettings())

    @app.post(PREFIX + '/echo/{document}')
    async def echo(document: str, request: Request):
        await request.body()
        return Response('ok')

    @app.get(PREFIX + '/failure')
    async def failure():
        raise RuntimeError('private-error-text')

    with TestClient(app, root_path=root_path, raise_server_exceptions=False) as client:
        assert client.post(root_path + PREFIX + '/echo/private-document?api_key=private-query',
                           content=b'private-body', headers={'Authorization': 'Bearer private-header',
                           'X-Request-ID': 'known-request'}).status_code == 200
        assert client.post(PREFIX + '/calibration', content='invalid-json', headers={'Content-Type': 'application/json'}).status_code == 422
        assert client.get(PREFIX + '/not-real/private-segment').status_code == 404
        assert client.get(PREFIX + '/failure').status_code == 500
        assert client.get(root_path + '/').status_code == 200
        records = app.state.request_monitor.log()['requests']
        assert {record['status_code'] for record in records} == {200, 404, 422, 500}
        assert any(record['path'] == '/' and record['traffic'] == 'interface' for record in records)
        echoed = next(record for record in records if record['request_id'] == 'known-request')
        assert echoed['path'] == PREFIX + '/echo/{document}'
        assert echoed['request_bytes'] == len(b'private-body') and echoed['response_bytes'] == 2
        assert next(record for record in records if record['status_code'] == 404)['path'] == '/api/{unmatched}'
        exported = json.dumps(records)
        for private in ('private-query', 'private-header', 'private-body', 'private-document', 'private-segment', 'private-error-text', '_scope'):
            assert private not in exported
        assert client.get('/outside-api').status_code == 404
        assert len(app.state.request_monitor.log()['requests']) == len(records)


def test_monitoring_apis_track_their_own_reads_and_match_swagger_schemas():
    app = create_compute_app(ComputeSettings())
    with TestClient(app) as client:
        response = client.get(MONITOR + '/active')
        active = response.json()
        assert response.headers['cache-control'] == 'no-store'
        Draft202012Validator(ACTIVE).validate(active)
        assert active['active_count'] == 1 and active['totals'] == {'received': 1, 'finished': 0, 'active': 1, 'errors': 0, 'cancelled': 0}
        assert active['requests'][0]['path'] == MONITOR + '/active'
        filtered = client.get(MONITOR + '/active?exclude_monitoring=true').json()
        assert filtered['active_count'] == 0 and filtered['totals']['active'] == 1
        logs = client.get(MONITOR + '/requests').json()
        Draft202012Validator(LOG).validate(logs)
        assert len(logs['requests']) == 2
        histogram = client.get(MONITOR + '/histogram').json()
        Draft202012Validator(HISTOGRAM).validate(histogram)
        assert histogram['totals']['requests'] == 3
        assert client.get(MONITOR + '/histogram?exclude_monitoring=true').json()['totals']['requests'] == 0
        schema = client.get(PREFIX + '/openapi.json').json()
        for suffix in ('/active', '/requests', '/histogram', '/chat-requests'):
            operation = schema['paths'][MONITOR + suffix]['get']
            assert 'application/json' in operation['responses']['200']['content']
            assert operation['responses']['422'] == {'$ref': '#/components/responses/Problem422'}
        assert 'application/problem+json' in schema['components']['responses']['Problem422']['content']


def test_cors_preflight_is_counted_even_before_correlation_or_routing():
    app = create_compute_app(ComputeSettings())
    with TestClient(app) as client:
        assert client.options(PREFIX + '/health/live', headers={
            'Origin': 'https://example.org', 'Access-Control-Request-Method': 'GET'}).status_code == 200
    row = app.state.request_monitor.log()['requests'][0]
    assert row['method'] == 'OPTIONS' and row['status_code'] == 200 and row['request_id'] is None


def test_long_stream_and_regular_request_overlap_and_finish_in_completion_order():
    async def scenario():
        entered, release = asyncio.Event(), asyncio.Event()
        app = create_compute_app(ComputeSettings())
        @app.get(PREFIX + '/slow-stream')
        async def slow_stream():
            async def chunks():
                yield b'data: first\n\n'
                entered.set()
                await release.wait()
                yield b'data: [DONE]\n\n'
            return StreamingResponse(chunks(), media_type='text/event-stream')
        async with app.router.lifespan_context(app), httpx.AsyncClient(
                transport=httpx.ASGITransport(app), base_url='http://compute') as client:
            task = asyncio.create_task(client.get(PREFIX + '/slow-stream'))
            try:
                await asyncio.wait_for(entered.wait(), 2)
                await client.get(PREFIX + '/health/live')
                active = (await client.get(MONITOR + '/active?exclude_monitoring=true')).json()
                assert active['active_count'] == 1
                row = active['requests'][0]
                assert row['path'] == PREFIX + '/slow-stream' and row['phase'] == 'streaming'
                assert row['status_code'] == 200 and row['response_bytes'] == len(b'data: first\n\n')
                assert row['finished_at'] is None and row['duration_seconds'] >= 0
                before = app.state.request_monitor.histogram(exclude_monitoring=True)['totals']['requests']
                assert before == 1
                release.set()
                await asyncio.wait_for(task, 2)
                rows = app.state.request_monitor.log(exclude_monitoring=True)['requests']
                assert rows[0]['id'] < rows[1]['id']
                assert rows[0]['completion_id'] > rows[1]['completion_id']
                assert rows[0]['state'] == 'completed'
                older = app.state.request_monitor.log(before=rows[0]['completion_id'], exclude_monitoring=True)['requests']
                assert [row['path'] for row in older] == [PREFIX + '/health/live']
            finally:
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
    asyncio.run(scenario())


def test_cancelled_request_is_removed_from_activity_and_aggregated_once():
    async def scenario():
        entered = asyncio.Event()
        app = create_compute_app(ComputeSettings())
        @app.get(PREFIX + '/waiting')
        async def waiting():
            entered.set()
            await asyncio.Event().wait()
        async with app.router.lifespan_context(app), httpx.AsyncClient(
                transport=httpx.ASGITransport(app), base_url='http://compute') as client:
            task = asyncio.create_task(client.get(PREFIX + '/waiting'))
            await asyncio.wait_for(entered.wait(), 2)
            assert app.state.request_monitor.activity()['active_count'] == 1
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        monitor = app.state.request_monitor
        assert monitor.activity()['active_count'] == 0
        assert monitor.log()['requests'][0]['state'] == 'cancelled'
        assert monitor.histogram()['totals'] == {'requests': 1, 'errors': 0, 'cancelled': 1}
    asyncio.run(scenario())


def test_client_disconnect_during_send_releases_request_activity():
    async def scenario():
        monitor, _ = monitor_for()
        async def app(scope, receive, send):
            await send({'type': 'http.response.start', 'status': 200})
            await send({'type': 'http.response.body', 'body': b'first', 'more_body': True})
        async def send(message):
            if message['type'] == 'http.response.body':
                raise OSError('private-disconnect-text')
        async def receive():
            return {'type': 'http.disconnect'}
        with pytest.raises(OSError):
            await RequestMonitoringMiddleware(app, monitor)({'type': 'http', 'method': 'GET', 'path': '/v1/chat/completions'}, receive, send)
        assert monitor.activity()['active_count'] == 0
        row = monitor.log()['requests'][0]
        assert row['state'] == 'disconnected' and row['response_bytes'] == 0
        assert 'private-disconnect-text' not in json.dumps(row)
        assert monitor.chat_requests()['requests'][0]['outcome'] == 'client_closed'
    asyncio.run(scenario())


def test_chat_access_log_detects_disconnect_when_stream_has_not_sent_output():
    async def scenario():
        monitor, _ = monitor_for()
        started = asyncio.Event()
        messages = asyncio.Queue()
        await messages.put({'type': 'http.request', 'body': b'{}', 'more_body': False})

        async def app(scope, receive, send):
            await receive()

            async def chunks():
                started.set()
                await asyncio.Event().wait()
                yield b'unreachable'

            await StreamingResponse(chunks())(scope, receive, send)

        async def send(_):
            pass

        middleware = RequestMonitoringMiddleware(app, monitor)
        task = asyncio.create_task(middleware({'type': 'http', 'method': 'POST', 'path': CHAT_COMPLETIONS_PATH,
            'asgi': {'spec_version': '2.3'}}, messages.get, send))
        try:
            await asyncio.wait_for(started.wait(), 2)
            assert monitor.chat_requests()['requests'][0]['outcome'] == 'in_progress'
            await messages.put({'type': 'http.disconnect'})
            await asyncio.wait_for(task, 2)
            assert monitor.chat_requests()['requests'][0]['outcome'] == 'client_closed'
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
    asyncio.run(scenario())


def test_chat_access_log_keeps_early_disconnect_when_final_send_returns_normally():
    async def scenario():
        monitor, _ = monitor_for()
        disconnected = asyncio.Event()

        async def app(scope, receive, send):
            await receive()
            await disconnected.wait()
            await send({'type': 'http.response.start', 'status': 200})
            await send({'type': 'http.response.body', 'body': b'ok'})

        async def send(_):
            pass

        async def input_messages():
            yield {'type': 'http.request', 'body': b'{}', 'more_body': False}
            disconnected.set()
            yield {'type': 'http.disconnect'}

        messages = input_messages()
        await asyncio.wait_for(RequestMonitoringMiddleware(app, monitor)({'type': 'http', 'method': 'POST',
            'path': CHAT_COMPLETIONS_PATH}, lambda: anext(messages), send), 2)
        assert monitor.chat_requests()['requests'][0]['outcome'] == 'client_closed'
    asyncio.run(scenario())


def test_pagination_and_filters_survive_concurrent_new_completions_and_duplicate_trace_ids():
    monitor, _ = monitor_for()
    for status in (200, 404, 200, 503, 200):
        finish(monitor, begin(monitor), status=status)
    page = monitor.log(limit=2)
    assert [row['completion_id'] for row in page['requests']] == [5, 4]
    finish(monitor, begin(monitor))
    older = monitor.log(limit=2, before=page['next_before'])
    assert [row['completion_id'] for row in older['requests']] == [3, 2]
    assert [row['completion_id'] for row in monitor.log(before=older['next_before'])['requests']] == [1]
    assert len({row['request_id'] for row in monitor.log()['requests']}) == 1
    assert len({row['id'] for row in monitor.log()['requests']}) == 6
    assert len(monitor.log(status_code=200, method='GET')['requests']) == 4
    assert monitor.log(path='/wrong-route')['requests'] == []


@pytest.mark.parametrize('interval,width,default', [(name, *values) for name, values in INTERVALS.items()])
def test_histograms_are_zero_filled_utc_aligned_and_independent_of_log_eviction(interval, width, default):
    monitor, clock = monitor_for(capacity=2)
    for status in (200, 500, 200, 404, 200):
        finish(monitor, begin(monitor), status=status)
        clock.advance(61)
    result = monitor.histogram(interval)
    assert len(result['buckets']) == default and result['bucket_seconds'] == width
    assert result['totals'] == {'requests': 5, 'errors': 2, 'cancelled': 0}
    assert result['retained_requests'] == 2 and result['evicted_requests'] == 3
    assert any(not bucket['observed'] for bucket in result['buckets'])
    assert result['buckets'][-1]['partial'] is True
    for row in result['buckets']:
        from datetime import datetime
        assert datetime.fromisoformat(row['start']).timestamp() % width == 0
    Draft202012Validator(HISTOGRAM).validate(result)


def test_bucket_boundaries_use_completion_time_and_durations_use_monotonic_time():
    monitor, clock = monitor_for()
    record = begin(monitor)
    clock.advance(2)
    finish(monitor, record)
    histogram = monitor.histogram(buckets=2)
    assert [row['requests'] for row in histogram['buckets']] == [0, 1]
    record = begin(monitor)
    clock.wall -= 10
    clock.mono += 3
    finish(monitor, record)
    assert monitor.log()['requests'][0]['duration_seconds'] == 3


def test_aggregate_retention_is_bounded_even_when_wall_clock_moves_backwards():
    monitor, clock = monitor_for(capacity=1)
    for _ in range(MAX_BUCKETS + 2):
        finish(monitor, begin(monitor))
        clock.advance(60)
    assert len(monitor.buckets['minute']) == MAX_BUCKETS
    assert monitor.histogram(buckets=MAX_BUCKETS)['totals']['requests'] == MAX_BUCKETS - 1
    clock.wall -= 1000000
    finish(monitor, begin(monitor))
    assert len(monitor.buckets['minute']) <= MAX_BUCKETS
    assert monitor.activity()['totals']['finished'] == MAX_BUCKETS + 3


def test_active_row_limit_reports_omissions_without_losing_total_counts():
    monitor, _ = monitor_for()
    records = [begin(monitor) for _ in range(3)]
    assert monitor.activity(limit=1)['active_count'] == 3
    assert monitor.activity(limit=1)['truncated'] is True
    assert len(monitor.activity(limit=1)['requests']) == 1
    for record in records:
        finish(monitor, record)
    monitor.finish(records[0])
    assert monitor.activity()['totals']['finished'] == 3


@pytest.mark.parametrize('query', ['limit=0', 'limit=1001', 'exclude_monitoring=invalid'])
def test_invalid_active_parameters_return_native_422(query):
    with TestClient(create_compute_app(ComputeSettings())) as client:
        assert client.get(MONITOR + '/active?' + query).status_code == 422


@pytest.mark.parametrize('suffix', ['/requests?before=0', '/requests?limit=501', '/requests?method=get',
                                   '/requests?status_code=600', '/histogram?interval=week', '/histogram?buckets=1441'])
def test_invalid_log_or_histogram_parameters_return_native_422(suffix):
    with TestClient(create_compute_app(ComputeSettings())) as client:
        assert client.get(MONITOR + suffix).status_code == 422


def test_selected_proxy_model_is_visible_without_logging_messages_or_keys():
    def upstream(request):
        if request.method == 'GET':
            return httpx.Response(200, json={'data': [{'id': 'Concrete-Model'}]})
        return httpx.Response(200, json={'choices': []})
    app = create_compute_app(ComputeSettings(
        endpoints=[{'url': 'https://provider.example/v1', 'api_key': 'private-api-key'}], small=['concrete-model']),
        chat_transport=httpx.MockTransport(upstream))
    with TestClient(app) as client:
        assert client.post('/v1/chat/completions', json={
            'model': 'small', 'messages': [{'role': 'user', 'content': 'private-prompt'}]}).status_code == 200
        record = client.get(MONITOR + '/requests?exclude_monitoring=true').json()['requests'][0]
        assert record['model'] == 'Concrete-Model' and record['model_group'] == 'small'
        assert record['endpoint_id'].startswith('ep-')
        assert 'private-' not in json.dumps(record)


def test_chat_access_log_tracks_model_ip_server_timings_and_http_failures(tmp_path):
    clock = Clock()

    class TimedStream(httpx.AsyncByteStream):
        async def __aiter__(self):
            clock.advance(.25)
            yield b'data: {"choices":[{"delta":{"role":"assistant"}}]}\r\n\r\n'
            clock.advance(.25)
            yield b'data: {"choices":[{"delta":{"reasoning_content":"private-reasoning"}}]}\n\n'
            clock.advance(1)
            yield b'data: {"choices":[{"finish_reason":"stop"}]}\n\n'
            yield b'data: {"choices":[],"usage":{"prompt_tokens":48,"completion_tokens":10}}\n\ndata: [DONE]\n\n'

    def upstream(request):
        if request.method == 'GET':
            clock.advance(.5)
            return httpx.Response(200, json={'data': [{'id': 'Concrete-Model'}]})
        body = json.loads(request.content)
        if body.get('stream'):
            return httpx.Response(200, stream=TimedStream(), headers={'Content-Type': 'text/event-stream'})
        clock.advance(1.5)
        return httpx.Response(200, json={'choices': [], 'usage': {'completion_tokens': 6}})

    settings = ComputeSettings(request_log_directory=tmp_path / 'logs',
        endpoints=[{'url': 'https://provider.example/prefix/v1', 'api_key': 'provider-private-key'}], small=['concrete-model'])
    app = create_compute_app(settings, chat_transport=httpx.MockTransport(upstream))
    app.state.request_monitor.clock = lambda: clock.mono
    app.state.request_monitor.wall_clock = lambda: clock.wall
    payload = {'model': 'small', 'messages': [{'role': 'user', 'content': 'caller-private-prompt'}]}
    path = '/proxy' + CHAT_COMPLETIONS_PATH
    with TestClient(app, root_path='/proxy', client=('2001:db8::13', 55200)) as client:
        assert client.post(path, json={**payload, 'stream': True}, headers={
            'X-Forwarded-For': '192.0.2.22', 'X-Request-ID': 'chat-correlation-1',
            'User-Agent': 'chat-test/1.0 ' + 'x' * 300}).status_code == 200
        assert client.post(path, json=payload).status_code == 200
        assert client.post(path, json={**payload, 'model': 'unconfigured'}).status_code == 400
        assert client.post(path, content=b'{', headers={'Content-Type': 'application/json'}).status_code == 422
        assert client.get(path).status_code == 405
        result = client.get('/proxy' + CHAT_LOG)
        assert result.headers['cache-control'] == 'no-store'
        history = result.json()
        Draft202012Validator(CHAT_REQUESTS).validate(history)
        assert history['capacity'] == 1000
        bad_method, invalid, unsupported, regular, stream = history['requests']
        assert [row['outcome'] for row in history['requests']] == ['http_error'] * 3 + ['ok'] * 2
        assert [row['status_code'] for row in history['requests']] == [405, 422, 400, 200, 200]
        assert bad_method['method'] == 'GET' and invalid['requested_model'] is None
        assert unsupported['requested_model'] == 'unconfigured' and unsupported['target_endpoint'] is None
        assert all(row['client_ip'] == '2001:db8::13' for row in history['requests'])
        assert stream['requested_model'] == 'small' and stream['target_model'] == 'Concrete-Model'
        assert stream['target_endpoint'] == 'https://provider.example/prefix/v1'
        assert stream['ttft_seconds'] == pytest.approx(1) and stream['tokens_per_second'] == pytest.approx(5)
        assert regular['ttft_seconds'] is None and regular['tokens_per_second'] == pytest.approx(3)
        assert stream['started_at'] < regular['started_at']
        assert stream['mode'] == 'stream' and regular['mode'] == 'json' and invalid['mode'] is None
        assert stream['id'] < regular['id'] and stream['request_id'] == 'chat-correlation-1'
        assert stream['user_agent'] == ('chat-test/1.0 ' + 'x' * 300)[:256]
        assert stream['request_bytes'] == len(httpx.Request('POST', 'http://test', json={**payload, 'stream': True}).content)
        assert invalid['request_bytes'] == 1 and bad_method['request_bytes'] == 0
        assert stream['time_to_target_seconds'] == pytest.approx(.5) and invalid['time_to_target_seconds'] is None
        assert stream['duration_seconds'] == pytest.approx(2)
        assert (stream['prompt_tokens'], stream['completion_tokens']) == (48, 10)
        assert regular['prompt_tokens'] is None and regular['completion_tokens'] == 6
        assert 'private-' not in result.text
    archive = next(settings.request_log_directory.glob('requests-*.jsonl')).read_text()
    assert '2001:db8::13' not in archive and 'ttft_seconds' not in archive and 'tokens_per_second' not in archive
    assert 'chat-test/1.0' not in archive and 'prompt_tokens' not in archive and 'time_to_target_seconds' not in archive
    with TestClient(create_compute_app(settings)) as client:
        empty = client.get(CHAT_LOG).json()
        Draft202012Validator(CHAT_REQUESTS).validate(empty)
        assert empty['capacity'] == 1000 and empty['requests'] == []


@pytest.mark.parametrize(('events', 'transport_error', 'outcome'), [
    (b'data: {"error":{"message":"private-upstream"}}\n\n', False, 'error'),
    (b'data: {"choices":[{"delta":{"content":"partial"}}]}\n\n', False, 'server_closed'),
    (b'data: {"choices":[{"delta":{"content":"partial"}}]}\n\n', True, 'server_closed'),
    (b'data: {"choices":[{"finish_reason":"tool_calls"}]}\n\n', False, 'ok'),
])
def test_chat_access_log_distinguishes_stream_outcomes(events, transport_error, outcome):
    class Stream(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield events
            if transport_error:
                raise httpx.ReadError('private-upstream')

    def upstream(request):
        if request.method == 'GET':
            return httpx.Response(200, json={'data': [{'id': 'model'}]})
        return httpx.Response(200, stream=Stream(), headers={'Content-Type': 'text/event-stream'})

    app = create_compute_app(ComputeSettings(endpoints=['first:11434'], small=['model']),
                             chat_transport=httpx.MockTransport(upstream))
    with TestClient(app, raise_server_exceptions=False) as client:
        client.post(CHAT_COMPLETIONS_PATH, json={'model': 'small', 'stream': True, 'messages': [{'role': 'user'}]})
        entry = client.get(CHAT_LOG).json()['requests'][0]
    assert entry['outcome'] == outcome and entry['status_code'] == 200
    assert entry['tokens_per_second'] is None and 'private-upstream' not in json.dumps(entry)


def test_chat_access_retention_orders_by_arrival_with_late_and_aborted_requests():
    monitor, clock = monitor_for(capacity=2)
    oldest = begin(monitor, CHAT_COMPLETIONS_PATH)
    for i in range(CHAT_LOG_CAPACITY):
        clock.advance(1)
        record = begin(monitor, CHAT_COMPLETIONS_PATH)
        record['_chat_access'].requested(f'model-{i}')
        finish(monitor, record, error=asyncio.CancelledError() if i == CHAT_LOG_CAPACITY - 1 else None)
    finish(monitor, oldest)
    requests = monitor.chat_requests()['requests']
    assert len(requests) == CHAT_LOG_CAPACITY
    assert requests[0]['requested_model'] == 'model-999' and requests[0]['outcome'] == 'aborted'
    assert requests[-1]['requested_model'] == 'model-0'


def test_live_chat_log_samples_elapsed_time_and_body_bytes_then_freezes_on_completion():
    monitor, clock = monitor_for()
    record = begin(monitor, CHAT_COMPLETIONS_PATH)
    record['_scope']['state']['correlation_id'] = 'live-request'
    monitor.received_body(record, {'type': 'http.request', 'body': b'abc', 'more_body': True})
    clock.advance(.25)
    row = monitor.chat_requests()['requests'][0]
    assert (row['request_id'], row['request_bytes'], row['duration_seconds']) == ('live-request', 3, .25)
    assert row['outcome'] == 'in_progress' and row['status_code'] is None
    monitor.received_body(record, {'type': 'http.request', 'body': b'def'})
    clock.advance(.5)
    finish(monitor, record)
    clock.advance(3)
    row = monitor.chat_requests()['requests'][0]
    assert (row['outcome'], row['status_code'], row['request_bytes'], row['duration_seconds']) == ('ok', 200, 6, .75)


def test_daily_request_log_and_histogram_survive_restart_beyond_the_ram_cache(tmp_path):
    settings = ComputeSettings(request_log_directory=tmp_path / 'logs', request_log_capacity=2)
    app = create_compute_app(settings)
    assert not settings.request_log_directory.exists()
    with TestClient(app) as client:
        for _ in range(5):
            assert client.get(PREFIX + '/health/live').status_code == 200
        first = app.state.request_monitor.log(limit=2)
        assert first['storage'] == 'daily-jsonl' and first['retained_requests'] == 5
        assert first['cached_requests'] == 2 and first['evicted_requests'] == 0
        assert first['log_status']['buffered_entries'] == 5
        assert not list(settings.request_log_directory.glob('*.jsonl'))
        old_instance = first['requests'][0]['instance_id']
    assert len(list(settings.request_log_directory.glob('requests-*.jsonl'))) == 1
    next_app = create_compute_app(settings)
    with TestClient(next_app) as client:
        monitor = next_app.state.request_monitor
        assert monitor.activity()['totals']['received'] == 0
        assert monitor.histogram()['totals']['requests'] == 5
        restored = client.get(MONITOR + '/requests', params={'before': first['next_before']}).json()
        Draft202012Validator(LOG).validate(restored)
        assert [row['completion_id'] for row in restored['requests']] == [3, 2, 1]
        assert {row['instance_id'] for row in restored['requests']} == {old_instance}
        assert restored['instance_id'] != old_instance
        assert restored['retained_requests'] == 5
        assert client.get(PREFIX + '/health/live').status_code == 200
        assert monitor.log()['requests'][0]['completion_id'] == 7
        assert monitor.histogram()['totals']['requests'] == 7


def test_request_search_filters_old_archives_and_current_buffer_in_the_api(tmp_path):
    settings = ComputeSettings(request_log_directory=tmp_path / 'logs', request_log_capacity=1)
    with TestClient(create_compute_app(settings)) as client:
        client.get(PREFIX + '/health/live', headers={'X-Request-ID': 'search-one'})
        client.get(PREFIX + '/unknown/private-document?key=private-query')
    app = create_compute_app(settings)
    with TestClient(app) as client:
        client.get(PREFIX + '/status', headers={'X-Request-ID': 'search-two'})
        values = client.get(MONITOR + '/requests', params={'q': 'SEARCH-', 'exclude_monitoring': True,
            'since': '2020-01-01T00:00:00Z', 'until': '2100-01-01T00:00:00Z'}).json()
        assert [row['request_id'] for row in values['requests']] == ['search-two', 'search-one']
        old = client.get(MONITOR + '/requests', params={'status_code': 404, 'method': 'GET', 'path': '/api/{unmatched}'}).json()
        assert len(old['requests']) == 1 and old['requests'][0]['status_code'] == 404
        assert client.get(MONITOR + '/requests', params={'until': '2020-01-01T00:00:00Z'}).json()['requests'] == []
    disk = ''.join(path.read_text() for path in settings.request_log_directory.glob('*.jsonl'))
    assert 'private-document' not in disk and 'private-query' not in disk and '_scope' not in disk


@pytest.mark.parametrize('query', [
    {'since': '2026-10-25T12:00:00'}, {'until': '2026-10-25T12:00:00'},
    {'since': '2026-10-26T00:00:00Z', 'until': '2026-10-25T00:00:00Z'}, {'q': 'x' * 257},
])
def test_invalid_archive_search_ranges_and_queries_return_422(query):
    with TestClient(create_compute_app(ComputeSettings())) as client:
        response = client.get(MONITOR + '/requests', params=query)
        assert response.status_code == 422
        assert response.headers['content-type'].startswith('application/problem+json')


def test_log_directory_configuration_and_public_data_separation(monkeypatch, tmp_path):
    target = tmp_path / 'private-logs'
    monkeypatch.setenv('SUSI_COMPUTE_REQUEST_LOG_DIRECTORY', str(target))
    assert ComputeSettings.from_env().request_log_directory == target
    assert ComputeSettings().request_log_directory == Path('logs/compute')
    with pytest.raises(ValidationError, match='outside the public'):
        ComputeSettings(data_path=tmp_path, request_log_directory=tmp_path / 'nested-logs')


def test_flush_failure_is_visible_without_failing_api_requests_and_shutdown_retries(tmp_path, monkeypatch):
    app = create_compute_app(ComputeSettings(request_log_directory=tmp_path / 'logs'))
    store = app.state.request_monitor.log_store
    append = store._append
    with TestClient(app) as client:
        assert client.get(PREFIX + '/health/live').status_code == 200
        def failed(*_):
            raise OSError('private-filesystem-error')
        monkeypatch.setattr(store, '_append', failed)
        with pytest.raises(OSError):
            store.flush()
        response = client.get(MONITOR + '/requests')
        assert response.status_code == 200
        assert response.json()['log_status']['error'] == 'append_failed'
        assert response.json()['log_status']['buffered_entries'] == 1
        assert 'private-filesystem-error' not in response.text
        monkeypatch.setattr(store, '_append', append)
    assert store.metadata()['buffered_entries'] == 0


def test_time_search_boundaries_match_the_displayed_completion_timestamp():
    app = create_compute_app(ComputeSettings())
    with TestClient(app) as client:
        client.get(PREFIX + '/health/live', headers={'X-Request-ID': 'boundary-request'})
        row = app.state.request_monitor.log()['requests'][0]
        params = {'q': 'boundary-request', 'since': row['finished_at']}
        assert len(client.get(MONITOR + '/requests', params=params).json()['requests']) == 1
        params = {'q': 'boundary-request', 'until': row['finished_at']}
        assert client.get(MONITOR + '/requests', params=params).json()['requests'] == []


def test_monitoring_serves_through_persistent_disk_error_and_shutdown(tmp_path, monkeypatch, caplog):
    import errno

    directory = tmp_path / 'unavailable'
    directory.write_text('The configured log directory cannot be opened.')
    settings = ComputeSettings(request_log_directory=directory, request_log_capacity=2)
    app = create_compute_app(settings)
    store = app.state.request_monitor.log_store
    with TestClient(app) as client:
        for _ in range(4):
            assert client.get(PREFIX + '/health/live').is_success
        report = client.get(MONITOR + '/requests').json()
        assert report['partial'] and report['storage'] == 'process-local'
        assert report['log_status']['error'] == 'archive_unavailable'
        assert report['retained_requests'] == 4 and len(report['requests']) == 4
        assert app.state.request_monitor.activity()['totals']['active'] == 0
        directory.unlink()
        store.flush()
        assert store.metadata()['error'] is None and store.metadata()['storage'] == 'daily-jsonl'
        def full(*_):
            raise OSError(errno.ENOSPC, 'private disk detail')
        monkeypatch.setattr(store, '_append', full)
        assert client.get(PREFIX + '/health/live').is_success
    assert 'Final daily log flush failed' in caplog.text and 'private disk detail' not in caplog.text
    assert store.metadata()['error'] == 'append_failed'
    assert store.metadata()['buffered_entries'] == 1 and not store.thread.is_alive()
    with TestClient(create_compute_app(settings)) as client:
        assert client.get(MONITOR + '/histogram').json()['totals']['requests'] == 5


def test_read_failure_returns_partial_history_and_live_histogram(tmp_path, monkeypatch):
    app = create_compute_app(ComputeSettings(request_log_directory=tmp_path / 'logs', request_log_capacity=2))
    store = app.state.request_monitor.log_store
    with TestClient(app) as client:
        for i in range(4):
            client.get(PREFIX + '/health/live', headers={'X-Request-ID': f'sample-{i}'})
        store.flush()
        with monkeypatch.context() as patch:
            def failed(*_):
                raise OSError('internal device path')
            patch.setattr(store, '_reverse', failed)
            response = client.get(MONITOR + '/requests', params={'q': 'sample'})
            assert response.status_code == 200 and 'internal device path' not in response.text
            page = response.json()
            assert page['partial'] and page['log_status']['read_error']
            assert [r['request_id'] for r in page['requests']] == ['sample-3', 'sample-2']
            assert client.get(MONITOR + '/histogram').json()['totals']['requests'] == 5
        page = client.get(MONITOR + '/requests', params={'q': 'sample'}).json()
        assert not page['partial'] and not page['log_status']['read_error']
        assert len(page['requests']) == 4


def test_stalled_archive_restore_allows_live_requests_and_shutdown(tmp_path, monkeypatch):
    from threading import Event
    from src.shared.observability import daily_log

    monkeypatch.setattr(daily_log, 'STARTUP_TIMEOUT', .1)
    monkeypatch.setattr(daily_log, 'CLOSE_TIMEOUT', .1)
    app = create_compute_app(ComputeSettings(request_log_directory=tmp_path / 'logs'))
    store = app.state.request_monitor.log_store
    original = store._paths
    entered, release = Event(), Event()
    def stalled():
        entered.set()
        assert release.wait(5)
        return original()
    monkeypatch.setattr(store, '_paths', stalled)
    try:
        with TestClient(app) as client:
            assert entered.is_set()
            assert client.get(PREFIX + '/health/live').is_success
            assert client.get(MONITOR + '/requests').json()['partial']
            assert app.state.request_monitor.histogram()['totals']['requests'] == 2
        assert store.thread.is_alive()
    finally:
        release.set()
        store.thread.join(3)
    assert not store.thread.is_alive() and store.metadata()['buffered_entries'] == 0
