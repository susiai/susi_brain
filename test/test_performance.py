"""Verify live provider measurements, idle-only dispatch and downstream backpressure."""

import asyncio
import json
from types import SimpleNamespace

import httpx
import pytest
from fastapi.testclient import TestClient

from src.chat import text_service
from src.config import ComputeSettings
from src.main import create_compute_app

REPORT = '/api/v1/compute/monitoring/performance'
CHAT = '/v1/chat/completions'
BODY = {'model': 'small', 'messages': [{'role': 'user', 'content': 'Hello'}]}


def event(payload):
    return b'data: ' + json.dumps(payload).encode() + b'\n\n'


def delta(text):
    return event({'choices': [{'delta': {'content': text}}]})


def test_live_averages_dispatch_the_fastest_eligible_provider(monkeypatch):
    now = [0.]
    monkeypatch.setattr(text_service, 'time', SimpleNamespace(monotonic=lambda: now[0]))
    calls = []
    measurements = iter([(1, 10, 100), (2, 5, 200), (1, 10, 200)])
    class Stream(httpx.AsyncByteStream):
        async def __aiter__(self):
            first, total, tokens = next(measurements)
            yield event({'choices': [{'delta': {'role': 'assistant'}}]})
            now[0] += first
            yield delta('hello')
            now[0] += total - first
            yield event({'choices': [], 'usage': {'completion_tokens': tokens, 'prompt_tokens': 1000}})
            yield b'data: [DONE]\n\n'

    def provider(req):
        if req.method == 'GET':
            return httpx.Response(200, json={'data': [{'id': 'chat'}]})
        calls.append(req.url.host)
        if len(calls) <= 3:
            return httpx.Response(200, headers={'content-type': 'text/event-stream'}, stream=Stream())
        if len(calls) == 4:
            now[0] += 2
            return httpx.Response(200, json={'choices': [{'message': {'content': 'ok'}}], 'usage': {'completion_tokens': 100}})
        return httpx.Response(500)

    settings = ComputeSettings(endpoints=['alpha:80', 'beta:80'], small=['chat'])
    with TestClient(create_compute_app(settings, chat_transport=httpx.MockTransport(provider))) as c:
        for i in range(3):
            assert c.post(CHAT, json=BODY | {'stream': True}).is_success
        assert calls == ['alpha', 'beta', 'beta']
        rows = c.get(REPORT).json()['chat']
        assert [p['tokens_per_second']['value'] for p in rows] == [10, 38]
        assert [p['ttft_seconds']['value'] for p in rows] == pytest.approx([1, 1.9])
        assert c.post(CHAT, json=BODY).is_success
        assert c.post(CHAT, json=BODY).status_code == 500
        beta = c.get(REPORT).json()['chat'][1]
        assert beta['tokens_per_second']['samples'] == 3 and beta['tokens_per_second']['value'] == pytest.approx(39.2)
        assert beta['ttft_seconds']['samples'] == 2 and beta['active_requests'] == 0


@pytest.mark.parametrize('chunks,expected_samples', [(3, 1), (80, 0)])
def test_slow_downstream_does_not_contaminate_rate(chunks, expected_samples):
    async def scenario():
        sent_headers, produced, resume = asyncio.Event(), asyncio.Event(), asyncio.Event()
        measured = []
        class Stream(httpx.AsyncByteStream):
            async def __aiter__(self):
                await sent_headers.wait()
                for _ in range(chunks):
                    yield delta('x')
                yield event({'choices': [], 'usage': {'completion_tokens': 10}})
                yield b'data: [DONE]\n\n'

        response = text_service.ChatStream(httpx.Response(200, stream=Stream()), alias='small', request_id='id',
            started=text_service.time.monotonic(), measured=lambda rate, ttft: (measured.append((rate, ttft)), produced.set()))
        async def send(message):
            sent_headers.set()
            await resume.wait()
        async def receive():
            await asyncio.Event().wait()
        task = asyncio.create_task(response({'type': 'http', 'asgi': {'spec_version': '2.4'}}, receive, send))
        try:
            if expected_samples:
                await asyncio.wait_for(produced.wait(), 2)  # Provider finished before headers reached the client.
            else:
                async with asyncio.timeout(2):
                    while not response.backpressured:
                        await asyncio.sleep(.001)
        finally:
            resume.set()
            await asyncio.wait_for(task, 2)
        (rate, ttft), = measured
        assert (rate is not None) == bool(expected_samples)
        assert ttft >= 0
    asyncio.run(scenario())


def test_usage_incompatible_provider_remains_routable():
    attempts = []
    def handler(req):
        if req.method == 'GET':
            return httpx.Response(200, json={'data': [{'id': 'chat'}]})
        body = json.loads(req.content)
        attempts.append(body.get('stream_options'))
        if 'stream_options' in body:
            return httpx.Response(400, json={'error': {'param': 'stream_options', 'message': 'unsupported'}})
        return httpx.Response(200, headers={'content-type': 'text/event-stream'}, content=delta('hello') + b'data: [DONE]\n\n')
    with TestClient(create_compute_app(ComputeSettings(small=['chat']), chat_transport=httpx.MockTransport(handler))) as c:
        for _ in range(2):
            assert c.post(CHAT, json=BODY | {'stream': True}).is_success
        row, = c.get(REPORT).json()['chat']
        assert row['ttft_seconds']['samples'] == 2 and row['tokens_per_second']['samples'] == 0
        assert attempts == [{'include_usage': True}, None, None]


def test_failed_stream_and_partial_answer_do_not_train_provider():
    endings = iter([
        event({'choices': [{'finish_reason': 'error', 'error': {'message': 'failed'}}]}) + b'data: [DONE]\n\n',
        b'',  # Premature EOF before any finish signal.
        b'data: [DONE]\n\n',
    ])

    def handler(req):
        if req.method == 'GET':
            return httpx.Response(200, json={'data': [{'id': 'chat'}]})
        assert json.loads(req.content)['stream_options'] == {'include_usage': True}
        body = delta('partial') + event({'choices': [], 'usage': {'completion_tokens': 10}}) + next(endings)
        return httpx.Response(200, headers={'content-type': 'text/event-stream'}, content=body)

    with TestClient(create_compute_app(ComputeSettings(small=['chat']), chat_transport=httpx.MockTransport(handler))) as c:
        for expected in [0, 0, 1]:
            response = c.post(CHAT, json=BODY | {'stream': True, 'stream_options': {'include_usage': False}})
            assert response.is_success and b'"usage"' not in response.content
            row, = c.get(REPORT).json()['chat']
            assert row['tokens_per_second']['samples'] == row['ttft_seconds']['samples'] == expected
