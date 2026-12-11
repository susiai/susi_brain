"""Capture the public service traffic at the ASGI boundary without rereading uploads."""

import asyncio
import base64
import json
import time
from datetime import UTC, datetime
from uuid import uuid4

from starlette.datastructures import Headers, QueryParams
from starlette.requests import ClientDisconnect

from .access_archive import CHUNK
from .chat.chat_access import client_address
from .monitoring import relative_path
from .tts.realtime import CLIENT_SECRETS, REALTIME


COMPUTE = '/api/v1/compute'
FLEET_CONFIGURATION = COMPUTE + '/configuration'
SERVICE_PATHS = {
    'text': ('/v1/models', '/v1/chat', COMPUTE + '/chat', COMPUTE + '/calibration',
             COMPUTE + '/monitoring/endpoints', COMPUTE + '/monitoring/models', COMPUTE + '/monitoring/chat-requests',
             COMPUTE + '/health/ready/chat'),
    'stt': ('/v1/audio/transcriptions', COMPUTE + '/stt', FLEET_CONFIGURATION + '/stt',
            COMPUTE + '/monitoring/stt', COMPUTE + '/health/ready/stt'),
    'tts': ('/v1/audio/speech', REALTIME, COMPUTE + '/speech', COMPUTE + '/tts',
            FLEET_CONFIGURATION + '/tts', COMPUTE + '/monitoring/tts', COMPUTE + '/health/ready/tts'),
}


def service_for(path):
    if path.rstrip('/') == FLEET_CONFIGURATION:
        return 'text'
    for service, prefixes in SERVICE_PATHS.items():
        if any(path == prefix or path.startswith(prefix + '/') for prefix in prefixes):
            return service
    return None


class BodyCapture:
    def __init__(self, submit, side, media):
        self.submit, self.side, self.media = submit, side, media
        self.buffer = bytearray()
        self.size = self.stored = 0
        self.gap = self.complete = self.redacted = False

    async def add(self, data):
        self.size += len(data)
        view = memoryview(data)
        while view and not self.gap:
            count = min(len(view), CHUNK - len(self.buffer))
            self.buffer.extend(view[:count])
            view = view[count:]
            if len(self.buffer) == CHUNK:
                block = self.side, self.stored, bytes(self.buffer)
                self.buffer.clear()
                if await self.submit(blocks=(block,)):
                    self.stored += len(block[2])
                else:
                    self.gap = True

    def take(self):
        block = self.side, self.stored, bytes(self.buffer)
        self.stored += len(self.buffer)
        self.buffer.clear()
        return block

    def info(self):
        return dict(content_type=self.media, bytes=self.size, stored_bytes=self.stored,
                    complete=self.complete and not self.gap, redacted=self.redacted)


class AccessCaptureMiddleware:
    def __init__(self, app, archives):
        self.app, self.archives = app, archives

    async def __call__(self, scope, receive, send):
        path = relative_path(scope)
        service = service_for(path)
        if scope['type'] not in ('http', 'websocket') or service is None:
            return await self.app(scope, receive, send)
        ws = scope['type'] == 'websocket'
        archive = self.archives[service]
        uid = uuid4().hex
        now = datetime.now(UTC)
        started = time.monotonic()
        headers = Headers(scope=scope)
        media = 'application/x-ndjson' if ws else headers.get('content-type', '')[:1024]
        async def submit(**kwargs):
            return await archive.put(now.date(), uid, **kwargs)
        incoming = BodyCapture(submit, 'request', media)
        outgoing = BodyCapture(submit, 'response', 'application/x-ndjson' if ws else '')
        incoming.complete = not ws and not headers.get('transfer-encoding') and (
            headers.get('content-length') == '0' or
            headers.get('content-length') is None and scope.get('http_version', '1.1') in ('1.0', '1.1'))
        meta = dict(id=uid, started_at=now.isoformat(), finished_at=None, duration_seconds=None,
                    ip=client_address(scope.get('client')), method='WS' if ws else scope['method'],
                    path=path[:4096], status=None, outcome='open', model=None, endpoint_id=None,
                    correlation_id=None, close_code=None, request=incoming.info(), response=outgoing.info())
        if ws or path.startswith(COMPUTE + '/health/ready/'):
            meta['query_model'] = QueryParams(scope.get('query_string', b'')).get('model', '')[:256] or None
            meta['model'] = meta['query_model']
        await submit(metadata=meta.copy())
        # Fleet edits can contain write-only provider credentials, even when invalid.
        hide_fleet_body = path.rstrip('/') == FLEET_CONFIGURATION
        disconnected = ws_error = False
        secret_body = bytearray()
        secret_size = 0
        finished_at = finished_tick = None

        def finish_connection():
            nonlocal finished_at, finished_tick
            if finished_tick is None:
                finished_tick = time.monotonic()
                finished_at = datetime.now(UTC).isoformat()

        async def frame(body, message):
            event = dict(at=datetime.now(UTC).isoformat(), type=message['type'])
            for key in ('text', 'code', 'reason'):
                if key in message:
                    event[key] = message[key]
            if message.get('bytes') is not None:
                event['base64'] = base64.b64encode(message['bytes']).decode('ascii')
            await body.add((json.dumps(event, ensure_ascii=True) + '\n').encode())

        async def observed_receive():
            nonlocal disconnected
            msg = await receive()
            kind = msg['type']
            if kind == 'http.request':
                data = msg.get('body', b'')
                if hide_fleet_body and data:
                    incoming.redacted = True
                    incoming.size += len(data)
                else:
                    await incoming.add(data)
                incoming.complete = not msg.get('more_body', False)
            elif kind in ('http.disconnect', 'websocket.disconnect'):
                disconnected = True
                finish_connection()
                if ws:
                    meta['close_code'] = msg.get('code')
                    await frame(incoming, msg)
            elif ws:
                await frame(incoming, msg)
            return msg

        async def observed_send(msg):
            nonlocal secret_size, ws_error, disconnected
            try:
                await send(msg)
            except OSError:
                disconnected = True
                finish_connection()
                raise
            kind = msg['type']
            if kind == 'http.response.start':
                meta['status'] = msg['status']
                outgoing.media = Headers(raw=msg.get('headers', [])).get('content-type', '')[:1024]
                await submit(metadata={**meta, 'request': incoming.info(), 'response': outgoing.info()})
            elif kind == 'http.response.body':
                if not msg.get('more_body'):
                    finish_connection()
                data = msg.get('body', b'')
                if path.rstrip('/') == CLIENT_SECRETS and meta['status'] == 200:
                    # Never enqueue the bearer grant, even for an interrupted response.
                    secret_size += len(data)
                    secret_body.extend(data[:max(0, 65536 - len(secret_body))])
                    outgoing.redacted = True
                    if not msg.get('more_body'):
                        safe = {'value': '[redacted]'}
                        try:
                            value = json.loads(secret_body)
                            safe.update({k: value[k] for k in ('session', 'expires_at') if k in value})
                        except (TypeError, ValueError, RecursionError):
                            pass
                        await outgoing.add(json.dumps(safe).encode())
                else:
                    await outgoing.add(data)
                outgoing.complete = not msg.get('more_body', False)
            elif ws:
                if kind == 'websocket.accept':
                    meta['status'] = 101
                    await submit(metadata=meta.copy())
                elif kind == 'websocket.close':
                    finish_connection()
                    if meta['status'] is None:
                        meta['status'] = 403
                    meta['close_code'] = msg.get('code', 1000)
                    outgoing.complete = True
                elif kind == 'websocket.send':
                    try:
                        value = json.loads(msg.get('text') or '{}')
                        ws_error |= isinstance(value, dict) and value.get('type') == 'error'
                    except (ValueError, RecursionError):
                        pass
                await frame(outgoing, msg)

        outcome = 'failed'
        try:
            await self.app(scope, observed_receive, observed_send)
            if ws:
                incoming.complete = True
            if meta['status'] == 499 or (disconnected and not outgoing.complete):
                outcome = 'disconnected'
            elif ws_error or (meta['close_code'] or 1000) not in (1000, 1001) or (meta['status'] or 500) >= 400:
                outcome = 'failed'
            else:
                outcome = 'completed' if outgoing.complete else 'incomplete'
        except (OSError, ClientDisconnect):
            outcome = 'disconnected'
            raise
        except asyncio.CancelledError:
            outcome = 'cancelled'
            raise
        finally:
            finish_connection()
            state = scope.get('state', {})
            target = state.get('compute_target', {})
            access = state.get('chat_access')
            if access and outcome in ('completed', 'incomplete', 'failed'):
                outcome = {'error': 'failed', 'server_closed': 'failed', 'client_closed': 'disconnected',
                           'aborted': 'cancelled'}.get(access.entry['outcome'], outcome)
            blocks = tuple(body.take() for body in (incoming, outgoing) if body.buffer)
            meta.update(finished_at=finished_at, duration_seconds=max(0, finished_tick - started),
                        outcome=outcome, correlation_id=state.get('correlation_id'),
                        model=target.get('model') or (access and access.entry['requested_model']) or meta['model'],
                        endpoint_id=target.get('endpoint_id'),
                        request=incoming.info(), response=outgoing.info())
            if outgoing.redacted:
                meta['response']['bytes'] = secret_size
            await submit(blocks=blocks, metadata=meta)
