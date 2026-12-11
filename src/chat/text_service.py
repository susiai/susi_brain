"""OpenAI chat proxy with configured model groups and live model discovery."""

import asyncio
import json
import time
from contextlib import asynccontextmanager
from uuid import uuid4

import httpx
from fastapi import Body, Request
from fastapi.responses import JSONResponse, StreamingResponse

from ..shared.observability.correlation import outbound_headers
from ..shared.http.errors import ServiceError
from ..shared.http.upstream import MAX_MODELS_BYTES, MAX_RESPONSE_BYTES, bounded_body, provider_error, proxy_error
from ..readiness import InferenceResult
from ..routing import ChatRouting, endpoint_id
from .chat_access import has_output
from .stream_metadata import StreamMetadata, has_choice_error, public_completion
from . import llm_client
from .models import CHAT_MODEL_IDS


async def without_cookies(request):
    """Prevent the shared pool from sending cookies retained from earlier callers."""
    request.headers.pop("cookie", None)


async def rejects_stream_usage(response, timeout):
    if response.status_code not in (400, 422):
        return False
    try:
        body = await asyncio.wait_for(bounded_body(response, 16 * 1024), timeout)
    except (ValueError, httpx.HTTPError, TimeoutError):
        return False
    return b'stream_options' in body.lower() or b'include_usage' in body.lower()


class ChatStream(StreamingResponse):
    """Serve alias-only SSE and close upstream on every exit."""

    def __init__(self, upstream, *, alias, request_id, connection=None, access=None, record=None, started=None, measured=None, internal_usage=False):
        self.upstream = upstream
        self.connection = connection
        self.started, self.measured = started, measured
        self.ttft = self.tokens = None
        self.backpressured = False
        self.queue = asyncio.Queue(maxsize=32)
        self.annotations = StreamMetadata(alias, request_id, MAX_RESPONSE_BYTES, access, self.observe,
                                          internal_usage=internal_usage)
        self.closed = False
        self.access = access
        self.record = record
        headers = {"Cache-Control": "no-cache, no-store, must-revalidate, no-transform",
                   "Pragma": "no-cache", "Expires": "0", "X-Accel-Buffering": "no",
                   "Content-Type": upstream.headers.get("content-type", "text/event-stream")}
        if "retry-after" in upstream.headers:
            headers["Retry-After"] = upstream.headers["retry-after"]
        super().__init__(self.chunks(), media_type="text/event-stream",
                         status_code=upstream.status_code, headers=headers)

    def observe(self, value):
        if not self.measured or not isinstance(value, dict):
            return
        choices = value.get('choices')
        if self.ttft is None and not self.backpressured and isinstance(choices, list) and any(
                isinstance(choice, dict) and has_output(choice.get('delta')) for choice in choices):
            self.ttft = time.monotonic() - self.started
        usage = value.get('usage')
        tokens = usage.get('completion_tokens') if isinstance(usage, dict) else None
        if type(tokens) is int and 0 < tokens <= 2**53 - 1:
            self.tokens = tokens

    async def pump(self):
        # A slow client may fill the bounded queue. After that point its pace
        # can bias measurements, so only timings already observed are usable.
        error = None
        try:
            async for chunk in self.provider_chunks():
                if self.annotations.done:
                    finished = time.monotonic()
                    await self.close_upstream()
                    self.record_completion(finished)
                elif self.queue.full():
                    await asyncio.sleep(0)
                    self.backpressured |= self.queue.full()
                await self.queue.put(chunk)
            if not self.annotations.done:
                self.record_completion(time.monotonic())
        except Exception as exc:
            if self.record:
                self.record('upstream_stream_failed', 'The provider stream failed.')
            error = exc
        finally:
            try:
                await self.close_upstream()
            except Exception as exc:
                error = exc
        await self.queue.put(error)

    async def chunks(self):
        while (chunk := await self.queue.get()) is not None:
            if isinstance(chunk, Exception):
                raise chunk
            yield chunk

    def record_completion(self, finished):
        if self.annotations.failed:
            if self.record:
                self.record('upstream_error', 'The provider returned an error inside its stream.')
        elif self.annotations.finished_choice or (self.annotations.done and self.annotations.saw_choice):
            if self.record:
                self.record()
            if self.measured:
                elapsed = finished - self.started
                rate = self.tokens / elapsed if self.tokens and elapsed > 0 and not self.backpressured else None
                self.measured(rate, self.ttft)
        elif self.record:
            self.record('incomplete_stream', 'The provider closed its stream without a finish signal.')

    async def provider_chunks(self):
        count = 0
        try:
            async for chunk in self.upstream.aiter_bytes():
                count += len(chunk)
                if count > MAX_RESPONSE_BYTES:
                    raise ValueError("The upstream stream exceeds its size limit.")
                for output in self.annotations.feed(chunk):
                    yield output
                if self.annotations.done:
                    return
        except (httpx.ReadError, httpx.RemoteProtocolError):
            if self.access is not None:
                self.access.server_closed = True
            raise
        for output in self.annotations.feed(b'', final=True):
            yield output

    async def close_upstream(self):
        if self.closed:
            return
        self.closed = True
        try:
            await self.upstream.aclose()
        finally:
            if self.connection is not None:
                self.connection.release()

    async def __call__(self, scope, receive, send):
        producer = asyncio.create_task(self.pump())
        try:
            await super().__call__(scope, receive, send)
        finally:
            producer.cancel()
            await asyncio.gather(producer, return_exceptions=True)
            await self.close_upstream()


class ChatCompletion:
    def __init__(self, settings, *, transport=None):
        self.routing = ChatRouting(settings, settings.chat_endpoints)
        self.transport = transport
        self.no_stream_usage = set()
        self.client = None

    @property
    def settings(self):
        return self.routing.settings

    @property
    def endpoints(self):
        return self.routing.endpoints

    @asynccontextmanager
    async def lifespan(self):
        async with httpx.AsyncClient(
            transport=self.transport, trust_env=False, follow_redirects=False,
            event_hooks={"request": [without_cookies]},
            timeout=httpx.Timeout(self.settings.chat_timeout_seconds,
                                  connect=min(5, self.settings.chat_timeout_seconds)),
            limits=httpx.Limits(max_connections=64, max_keepalive_connections=32),
        ) as client:
            self.client = client
            try:
                yield
            finally:
                self.client = None

    async def read_metadata(self, endpoint, url):
        """Read one same-provider JSON metadata document with bounded time and size."""
        async def read():
            async with self.client.stream(
                "GET", url,
                headers={**outbound_headers(), **endpoint.authorization_headers()},
                timeout=self.settings.model_probe_timeout_seconds,
            ) as response:
                if response.status_code != 200:
                    raise ServiceError(503, f"inventory_http_{response.status_code}", "The model inventory is unavailable.")
                return json.loads(await bounded_body(response, MAX_MODELS_BYTES))
        try:
            return await asyncio.wait_for(read(), self.settings.model_probe_timeout_seconds)
        except (httpx.TimeoutException, asyncio.TimeoutError):
            raise ServiceError(503, "inventory_timeout", "Model discovery exceeded its deadline.") from None
        except httpx.HTTPError:
            raise ServiceError(503, "inventory_connection_failed", "The model inventory could not be reached.") from None
        except (ValueError, RecursionError):
            raise ServiceError(503, "inventory_invalid", "The model inventory is invalid or too large.") from None

    async def discover_models(self, endpoint):
        """Share authenticated bounded discovery with proxying, monitoring and calibration."""
        url = llm_client.get_openai_models_url(endpoint.completion_endpoint(""))
        payload = await self.read_metadata(endpoint, url)
        rows = payload.get("data") if isinstance(payload, dict) else None
        if not isinstance(rows, list) or any(not isinstance(row, dict)
                or not isinstance(row.get("id"), str) or not row["id"] for row in rows):
            raise ServiceError(503, "inventory_invalid", "The model inventory is invalid.")
        return [row["id"] for row in rows]

    async def models(self, endpoint):
        """Treat failed inventories as unavailable for ordinary chat selection."""
        try:
            return await self.discover_models(endpoint)
        except ServiceError:
            return []

    async def post(self, request: Request, data: dict | None = Body(default=None)):
        access = getattr(request.state, 'chat_access', None)
        if access is not None and data is not None:
            access.requested(data.get('model'), data.get('stream', False))
        if not data or data.get("model") not in CHAT_MODEL_IDS:
            return proxy_error(400, "invalid_model", "Choose model smart or small.")
        if not isinstance(data.get("messages"), list) or not data["messages"] or any(
                not isinstance(message, dict) for message in data["messages"]):
            return proxy_error(400, "invalid_messages", "Provide a nonempty messages array of objects.")
        if "stream" in data and type(data["stream"]) is not bool:
            return proxy_error(400, "invalid_stream", "stream must be a boolean.")
        routing = self.routing
        group = getattr(routing.settings, data["model"])
        if self.client is None or not routing.endpoints or not group:
            return proxy_error(503, "model_unavailable", "No configured model is available for this group.")

        inventories = await asyncio.gather(*(self.models(endpoint) for endpoint in routing.endpoints))
        try:
            target = routing.select(data['model'], inventories)
        except ServiceError as exc:
            return proxy_error(exc.status, exc.code, exc.detail)
        if target is None:
            return proxy_error(503, "model_unavailable", "No configured model is available for this group.")
        endpoint, model, connection = target
        if access is not None:
            access.selected(model, endpoint.url)
        request.state.compute_target = {'group': data['model'], 'model': model, 'endpoint_id': endpoint_id(endpoint)}
        def record(code=None, detail=None):
            routing.inference_results[endpoint.url, endpoint.model_key(model)] = InferenceResult(
                success=code is None, code=code, detail=detail)

        def failed(status, code, detail):
            record(code, detail)
            return proxy_error(status, code, detail)

        upstream = None
        try:
            provider = endpoint.completion_endpoint(model, alias=data["model"])
            task = llm_client.Task.from_payload(data, id='chatcmpl-' + uuid4().hex)
            if endpoint.provider == 'ollama':
                task.normalize_ollama_reasoning()
            options = task.options.get('stream_options', {})
            internal_usage = (data.get('stream') and isinstance(options, dict)
                              and options.get('include_usage', False) is False)
            request_usage = internal_usage and endpoint.url not in self.no_stream_usage
            if request_usage:
                task.options['stream_options'] = {**options, 'include_usage': True}
            started = time.monotonic()
            upstream = await llm_client.openai_api_chat_async(provider, task, client=self.client,
                                                              headers=outbound_headers())
            if request_usage and await rejects_stream_usage(upstream, routing.settings.model_probe_timeout_seconds):
                await upstream.aclose()
                if 'stream_options' in data:
                    task.options['stream_options'] = options
                else:
                    del task.options['stream_options']
                started = time.monotonic()
                upstream = await llm_client.openai_api_chat_async(provider, task, client=self.client,
                                                                  headers=outbound_headers())
                if upstream.is_success:
                    self.no_stream_usage.add(endpoint.url)
            if 300 <= upstream.status_code < 400:
                return failed(502, "upstream_redirect", "The selected chat server returned a redirect.")
            if not upstream.is_success:
                if upstream.status_code >= 500 or upstream.status_code in (401, 403, 404, 429):
                    record(f'upstream_http_{upstream.status_code}', f'The provider returned HTTP {upstream.status_code}.')
                return provider_error(upstream)
            if data.get("stream"):
                if upstream.headers.get("content-type", "").split(";", 1)[0].strip().lower() != "text/event-stream":
                    return failed(502, "invalid_upstream_response", "The chat server did not return an event stream.")
                if access is not None:
                    access.streaming = True
                response = ChatStream(upstream, alias=provider.store_name, request_id=task.id,
                                      connection=connection, access=access, record=record, started=started,
                                      internal_usage=internal_usage,
                                      measured=lambda rate, ttft: routing.observe(endpoint, rate, ttft))
                upstream = None  # The streaming response now owns cleanup.
                connection = None
                return response
            content = await asyncio.wait_for(bounded_body(upstream, MAX_RESPONSE_BYTES),
                                             self.settings.chat_timeout_seconds)
            completion = llm_client.Response.from_json(task, content, duration_seconds=time.monotonic() - started)
            if access is not None:
                access.observe(completion.payload)
            choices = completion.payload.get('choices')
            if 'error' in completion.payload or has_choice_error(choices) or not isinstance(choices, list) or not any(
                    isinstance(choice, dict) and isinstance(choice.get('message'), dict) for choice in choices):
                record('invalid_upstream_response', 'The provider did not return a completion message.')
            else:
                record()
                tokens = completion.completion_tokens
                elapsed = completion.duration_seconds
                rate = tokens / elapsed if type(tokens) is int and 0 < tokens <= 2**53 - 1 and elapsed > 0 else None
                routing.observe(endpoint, rate, None)
            return JSONResponse(public_completion(completion.payload, provider.store_name, completion.task.id),
                                status_code=upstream.status_code)
        except (httpx.TimeoutException, asyncio.TimeoutError):
            return failed(504, "upstream_timeout", "The selected chat server timed out.")
        except httpx.HTTPError:
            return failed(502, "upstream_unavailable", "The selected chat server could not complete the request.")
        except (ValueError, RecursionError):
            return failed(502, "invalid_upstream_response", "The chat request or upstream response is invalid or too large.")
        finally:
            try:
                if upstream is not None:
                    await upstream.aclose()
            finally:
                if connection is not None:
                    connection.release()
