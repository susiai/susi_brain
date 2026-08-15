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
from ..routing import ChatRouting, endpoint_id
from .stream_metadata import StreamMetadata, public_completion
from . import llm_client
from ..config import MODEL_ALIASES


async def without_cookies(request):
    """Prevent the shared pool from sending cookies retained from earlier callers."""
    request.headers.pop("cookie", None)


class ChatStream(StreamingResponse):
    """Serve alias-only SSE and close upstream on every exit."""

    def __init__(self, upstream, *, alias, request_id, connection=None, access=None):
        self.upstream = upstream
        self.connection = connection
        self.annotations, self.closed = StreamMetadata(alias, request_id, MAX_RESPONSE_BYTES, access), False
        self.access = access
        headers = {"Cache-Control": "no-cache, no-store, must-revalidate, no-transform",
                   "Pragma": "no-cache", "Expires": "0", "X-Accel-Buffering": "no",
                   "Content-Type": upstream.headers.get("content-type", "text/event-stream")}
        if "retry-after" in upstream.headers:
            headers["Retry-After"] = upstream.headers["retry-after"]
        super().__init__(self.chunks(), media_type="text/event-stream",
                         status_code=upstream.status_code, headers=headers)

    async def chunks(self):
        """Release the reservation as soon as the provider finishes."""
        count = 0
        try:
            async for chunk in self.upstream.aiter_bytes():
                count += len(chunk)
                if count > MAX_RESPONSE_BYTES:
                    raise ValueError("The upstream stream exceeds its size limit.")
                for output in self.annotations.feed(chunk):
                    if self.annotations.done:
                        await self.close_upstream()
                    yield output
                if self.annotations.done:
                    return
        except (httpx.ReadError, httpx.RemoteProtocolError):
            if self.access is not None:
                self.access.server_closed = True
            raise
        for output in self.annotations.feed(b'', final=True):
            if self.annotations.done:
                await self.close_upstream()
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
        try:
            await super().__call__(scope, receive, send)
        finally:
            await self.close_upstream()


class ChatCompletion:
    def __init__(self, settings, *, transport=None):
        self.settings = settings
        self.endpoints = settings.chat_endpoints
        self.routing = ChatRouting(settings, self.endpoints)
        self.transport = transport
        self.client = None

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
        if not data or data.get("model") not in MODEL_ALIASES:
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
        target = routing.select(data['model'], inventories)
        if target is None:
            return proxy_error(503, "model_unavailable", "No configured model is available for this group.")
        endpoint, model, connection = target
        if access is not None:
            access.selected(model, endpoint.url)
        request.state.compute_target = {'group': data['model'], 'model': model, 'endpoint_id': endpoint_id(endpoint)}
        upstream = None
        try:
            provider = endpoint.completion_endpoint(model, alias=data["model"])
            task = llm_client.Task.from_payload(data, id='chatcmpl-' + uuid4().hex)
            started = time.monotonic()
            upstream = await llm_client.openai_api_chat_async(provider, task, client=self.client,
                                                              headers=outbound_headers())
            if 300 <= upstream.status_code < 400:
                return proxy_error(502, "upstream_redirect", "The selected chat server returned a redirect.")
            if not upstream.is_success:
                return provider_error(upstream)
            if data.get("stream"):
                if upstream.headers.get("content-type", "").split(";", 1)[0].strip().lower() != "text/event-stream":
                    return proxy_error(502, "invalid_upstream_response", "The chat server did not return an event stream.")
                if access is not None:
                    access.streaming = True
                response = ChatStream(upstream, alias=provider.store_name, request_id=task.id,
                                      connection=connection, access=access)
                upstream = None  # The streaming response now owns cleanup.
                connection = None
                return response
            content = await asyncio.wait_for(bounded_body(upstream, MAX_RESPONSE_BYTES),
                                             self.settings.chat_timeout_seconds)
            completion = llm_client.Response.from_json(task, content, duration_seconds=time.monotonic() - started)
            if access is not None:
                access.observe(completion.payload)
            return JSONResponse(public_completion(completion.payload, provider.store_name, completion.task.id),
                                status_code=upstream.status_code)
        except (httpx.TimeoutException, asyncio.TimeoutError):
            return proxy_error(504, "upstream_timeout", "The selected chat server timed out.")
        except httpx.HTTPError:
            return proxy_error(502, "upstream_unavailable", "The selected chat server could not complete the request.")
        except (ValueError, RecursionError):
            return proxy_error(502, "invalid_upstream_response", "The chat request or upstream response is invalid or too large.")
        finally:
            try:
                if upstream is not None:
                    await upstream.aclose()
            finally:
                if connection is not None:
                    connection.release()
