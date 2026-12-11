"""Verify the public completion envelope across streaming and chunk boundaries."""

import asyncio
import json

import httpx
import pytest
from fastapi.testclient import TestClient

from src.chat import stream_metadata
from src.config import ComputeSettings
from src.main import create_compute_app
from src.chat.text_service import ChatStream

METADATA = {'modelname': 'Mödel', 'compute_group': 'smart', 'compute_hostname': 'inference.example', 'request_bytes': 1234}
FIRST = b'data: {"choices":[{"delta":{"role":"assistant"},"finish_reason":null}]}\n'
MIDDLE = b'data: { "choices": [ { "delta": { "content": "<think>raw</think> answer", "tool_calls": [] }, "finish_reason": null } ] }\r\n'
TERMINAL = b'data: {"choices":[{"delta":{},"finish_reason":"stop"}]}\n'
USAGE = b'data: {"choices":[],"usage":{"completion_tokens":7}}\n'


def payloads(output):
    return [json.loads(line[5:]) for line in output.splitlines() if line.startswith(b'data: {')]


@pytest.mark.parametrize('split', [1, 2, 7, 10000])
@pytest.mark.parametrize('newline', [b'\n', b'\r', b'\r\n'])
def test_every_chunk_uses_the_alias_and_preserves_choices_and_usage(split, newline):
    events = [json.loads(line[5:]) for line in (FIRST, MIDDLE, TERMINAL, USAGE)]
    source = b''.join(b'data: ' + json.dumps(dict(value, model='private', **METADATA)).encode() + newline * 2
                      for value in events) + b'data: [DONE]'
    decoder = stream_metadata.StreamMetadata('small', 'chatcmpl-test', 8192)
    result = b''.join(part for i in range(0, len(source), split) for part in decoder.feed(source[i:i+split]))
    assert decoder.done and b'private' not in result and b'compute_hostname' not in result
    rows = payloads(result)
    assert [row['choices'] for row in rows] == [value['choices'] for value in events]
    assert rows[-1]['usage'] == events[-1]['usage']
    assert all(row['model'] == 'small' and row['id'] == 'chatcmpl-test' for row in rows)


@pytest.mark.parametrize('invalid', [b'{broken}', b'null', b'[]'])
def test_invalid_provider_data_never_reaches_the_client(invalid):
    decoder = stream_metadata.StreamMetadata('smart', 'id', 200)
    with pytest.raises(ValueError):
        list(decoder.feed(b'data: ' + invalid + b'\n\n'))


@pytest.mark.parametrize('done', [b'data: [DONE]\n\n', b'data: [DONE]'])
def test_done_closes_upstream_and_releases_reservation_without_waiting_for_eof(done):
    async def scenario():
        class Held(httpx.AsyncByteStream):
            closed = False
            async def __aiter__(self):
                yield FIRST + b'\n' + TERMINAL + b'\n' + done
                await asyncio.Event().wait()
            async def aclose(self):
                self.closed = True
        class Connection:
            releases = 0
            def release(self):
                self.releases += 1
        upstream, connection, bodies = Held(), Connection(), []
        response = ChatStream(httpx.Response(200, stream=upstream), alias='smart', request_id='id', connection=connection)
        async def send(message):
            if message['type'] == 'http.response.body':
                bodies.append(message.get('body', b''))
        async def receive():
            return {'type': 'http.disconnect'}
        await asyncio.wait_for(response({'type': 'http', 'asgi': {'spec_version': '2.4'}}, receive, send), 1)
        assert upstream.closed and connection.releases == 1
        assert b''.join(bodies).endswith(b'data: [DONE]\n\n')
    asyncio.run(scenario())


def test_proxy_metadata_uses_selected_target_and_exact_incoming_utf8_body_not_headers_or_reserialization():
    received = []
    class Chunks(httpx.AsyncByteStream):
        async def __aiter__(self):
            def forged(source):
                value = json.loads(source[5:])
                value.update(model='provider-alias', modelname='wrong-model', compute_group='wrong-group',
                             compute_hostname='wrong-host', request_bytes=999999)
                return b'data: ' + json.dumps(value).encode() + b'\n\n'
            yield forged(FIRST) + MIDDLE + b'\r\n' + forged(TERMINAL) + USAGE + b'\ndata: [DONE]\n\n'
        async def aclose(self):
            pass
    def handler(request):
        assert request.url.host == 'llm.example'
        assert request.headers['authorization'] == 'Bearer endpoint-secret'
        if request.method == 'GET':
            return httpx.Response(200, json={'data': [{'id': 'MÖDEL'}]})
        received.append(json.loads(request.content))
        return httpx.Response(200, stream=Chunks(), headers={'Content-Type': 'text/event-stream'})
    app = create_compute_app(ComputeSettings(endpoints=[{'url': 'https://llm.example:8443/tenant/v1', 'api_key': 'endpoint-secret'}],
        smart=['mödel']), chat_transport=httpx.MockTransport(handler))
    raw = '{\n "model" : "smart", "stream": true, "messages" : [{"role":"user", "content":"Grüße"}]\n}'.encode()
    with TestClient(app, root_path='/proxy') as client:
        response = client.post('/proxy/v1/chat/completions', content=raw, headers={'Content-Type': 'application/json'})
        assert response.status_code == 200
        first, middle, last = payloads(response.content)
        assert b'"usage"' not in response.content
        assert all(event['model'] == 'smart' for event in (first, middle, last))
        assert all(key not in response.text for key in METADATA)
        assert received[0]['model'] == 'MÖDEL' and received[0]['stream_options'] == {'include_usage': True}
        assert 'endpoint-secret' not in response.text and ':8443' not in response.text
        assert 'x-compute-target' not in response.headers
        log = client.get('/proxy/api/v1/compute/monitoring/chat-requests').json()['requests'][0]
        assert log['target_model'] == 'MÖDEL' and log['request_bytes'] == len(raw)
        assert client.get('/proxy/api/v1/compute/chat/connections').json()['active_connections'] == 0
