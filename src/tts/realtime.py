"""OpenAI Realtime text-to-speech sessions for the SUSI Builder browser client."""

import asyncio
import base64
import json
import secrets
import time
from dataclasses import dataclass
from hmac import compare_digest
from typing import Literal
from uuid import uuid4

import httpx
from fastapi import Depends, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field

from ..shared.http.auth import bearer_header
from ..shared.http.errors import ServiceError
from ..shared.http.responses import problem_responses
from ..shared.observability.correlation import correlation_scope

from ..config import ModelAlias
from .speech_service import WaveStream
from .wav import UNKNOWN_SIZE

REALTIME = '/v1/realtime'
CLIENT_SECRETS = REALTIME + '/client_secrets'
SECRET_PROTOCOL = 'openai-insecure-api-key.'
MAX_SECRETS = 256
MAX_EVENT_BYTES = 64 * 1024
PCM_CHUNK_BYTES = 16 * 1024


class RealtimeParameters(BaseModel):
    model_config = ConfigDict(extra='forbid')


class Expiry(RealtimeParameters):
    anchor: Literal['created_at'] = 'created_at'
    seconds: int = Field(default=60, ge=1, le=60, strict=True)


class PCMFormat(RealtimeParameters):
    type: Literal['audio/pcm'] = 'audio/pcm'
    rate: Literal[24000] = 24000


class AudioInput(RealtimeParameters):
    turn_detection: None = None


class AudioOutput(RealtimeParameters):
    format: PCMFormat = Field(default_factory=PCMFormat)
    voice: str = Field(default='marin', min_length=1, max_length=256)


class Audio(RealtimeParameters):
    input: AudioInput = Field(default_factory=AudioInput)
    output: AudioOutput = Field(default_factory=AudioOutput)


class Session(RealtimeParameters):
    type: Literal['realtime'] = 'realtime'
    model: ModelAlias
    output_modalities: tuple[Literal['audio']] = ('audio',)
    tools: list = Field(default_factory=list, max_length=0)
    audio: Audio = Field(default_factory=Audio)


class ClientSecretRequest(RealtimeParameters):
    expires_after: Expiry = Field(default_factory=Expiry)
    session: Session


class ClientSecretResponse(BaseModel):
    value: str
    expires_at: int
    session: Session


class NarrationText(RealtimeParameters):
    type: Literal['input_text']
    text: str = Field(min_length=1, max_length=4096)


class NarrationMessage(RealtimeParameters):
    type: Literal['message']
    role: Literal['user']
    content: tuple[NarrationText]


class Narration(RealtimeParameters):
    conversation: Literal['none'] = 'none'
    output_modalities: tuple[Literal['audio']] = ('audio',)
    input: tuple[NarrationMessage]
    instructions: str = Field(default='', max_length=4096)


class ResponseCreate(RealtimeParameters):
    type: Literal['response.create']
    response: Narration


@dataclass(frozen=True)
class SessionGrant:
    session: Session
    origin: str | None
    deadline: float


class RealtimeSpeech:
    def __init__(self, speech):
        self.speech = speech
        self.grants: dict[str, SessionGrant] = {}

    def issue(self, body: ClientSecretRequest, request: Request, authorization: str | None) -> ClientSecretResponse:
        key = self.speech.settings.susi_api_key.get_secret_value()
        if key and not compare_digest((authorization or '').encode(), ('Bearer ' + key).encode()):
            raise ServiceError(401, 'invalid_api_key', 'Provide the configured SUSI API key.')
        if not self.speech.settings.active_audio_models('tts'):
            raise ServiceError(503, 'speech_unavailable', 'No synthesis model is enabled.')
        if not body.session.audio.output.voice.strip() or any(
                ord(char) < 32 or ord(char) == 127 for char in body.session.audio.output.voice):
            raise ServiceError(400, 'invalid_voice', 'Provide a valid speech voice.')

        now = time.monotonic()
        for token, grant in list(self.grants.items()):
            if grant.deadline <= now:
                del self.grants[token]
        if len(self.grants) >= MAX_SECRETS:
            raise ServiceError(429, 'session_limit', 'Too many pending speech sessions. Try again shortly.')
        token = secrets.token_urlsafe(32)
        seconds = body.expires_after.seconds
        self.grants[token] = SessionGrant(body.session, request.headers.get('origin'), now + seconds)
        return ClientSecretResponse(value=token, expires_at=int(time.time()) + seconds, session=body.session)

    async def connect(self, socket: WebSocket):
        protocols = socket.scope['subprotocols']
        tokens = [protocol.removeprefix(SECRET_PROTOCOL) for protocol in protocols
                  if protocol.startswith(SECRET_PROTOCOL)]
        token = tokens[0] if len(tokens) == 1 else ''
        grant = self.grants.get(token)
        model = socket.query_params.get('model')
        if ('realtime' not in protocols or grant is None or grant.deadline <= time.monotonic()
                or not model or model != grant.session.model
                or grant.origin != socket.headers.get('origin')):
            await socket.close(code=1008)
            return
        del self.grants[token]
        await socket.accept(subprotocol='realtime')

        try:
            try:
                with correlation_scope(str(uuid4())):
                    await self.narrate(socket, grant.session)
            except (ValueError, RecursionError):
                await self.error(socket, 'invalid_event', 'Send one response.create event with user text.')
            except TimeoutError:
                await self.error(socket, 'speech_timeout', 'Speech output timed out.')
            await socket.close()
        except (WebSocketDisconnect, OSError):
            return

    async def narrate(self, socket, session):
        await socket.send_json({'type': 'session.created', 'session': {
            'id': 'sess_' + uuid4().hex, **session.model_dump(mode='json'),
        }})
        async with asyncio.timeout(60):
            message = await socket.receive()
        if message['type'] == 'websocket.disconnect':
            raise WebSocketDisconnect()
        text_event = message.get('text')
        if text_event is None or len(text_event.encode('utf-8')) > MAX_EVENT_BYTES:
            raise ValueError('Expected a bounded JSON text event.')
        event = ResponseCreate.model_validate_json(text_event)
        text = event.response.input[0].content[0].text
        if not text.strip():
            raise ValueError('Narration requires text.')

        # Cancel upstream discovery or streaming when the browser closes its socket.
        generation = asyncio.create_task(self.stream(socket, session, text))
        received = asyncio.create_task(socket.receive())
        try:
            done, _ = await asyncio.wait((generation, received), return_when=asyncio.FIRST_COMPLETED)
            if generation in done:
                generation.result()
            elif received.result()['type'] == 'websocket.disconnect':
                raise WebSocketDisconnect()
            else:
                raise ValueError('This session accepts a single response.create event.')
        finally:
            for task in (generation, received):
                if not task.done():
                    task.cancel()
            await asyncio.gather(generation, received, return_exceptions=True)

    async def stream(self, socket, session, text):
        response_id = 'resp_' + uuid4().hex
        event = {'response_id': response_id, 'item_id': 'item_' + uuid4().hex, 'output_index': 0, 'content_index': 0}
        try:
            timeout = self.speech.settings.speech_timeout_seconds
            automatic = self.speech.settings.automatic_local_speech
            # Local preparation and opening the WAV stream have their own bounded deadlines.
            async with asyncio.timeout(None if automatic else timeout) as deadline:
                stream = await self.speech.synthesize(socket.state, {'model': session.model, 'voice': session.audio.output.voice, 'input': text}, realtime=True)
                if not isinstance(stream, WaveStream):
                    error = json.loads(stream.body)['error']
                    await self.error(socket, error['code'], error['message'])
                    return
                try:
                    if automatic:
                        deadline.reschedule(asyncio.get_running_loop().time() + timeout)
                    await socket.send_json({'type': 'response.created', 'response': {'id': response_id, 'status': 'in_progress'}})
                    await self.send_pcm(socket, stream, event)
                finally:
                    await stream.aclose()
                await socket.send_json({'type': 'response.output_audio.done', **event})
                await socket.send_json({'type': 'response.done', 'response': {'id': response_id, 'status': 'completed'}})
        except (ValueError, httpx.HTTPError):
            await self.error(socket, 'speech_stream_failed', 'The speech server returned incomplete audio.')

    @staticmethod
    async def send_pcm(socket, stream, event):
        skip, remaining = stream.info['offset'], stream.info['data_size']
        remainder = b''
        async for chunk in stream.chunks():
            if skip:
                chunk = chunk[skip:]
                skip = 0
            if remaining != UNKNOWN_SIZE:
                chunk = chunk[:remaining]
                remaining -= len(chunk)
            chunk = remainder + chunk
            length = len(chunk) & ~1
            remainder = chunk[length:]
            for start in range(0, length, PCM_CHUNK_BYTES):
                pcm = chunk[start:min(start + PCM_CHUNK_BYTES, length)]
                await socket.send_json({'type': 'response.output_audio.delta', **event,
                                        'delta': base64.b64encode(pcm).decode('ascii')})

    @staticmethod
    async def error(socket, code, message):
        await socket.send_json({'type': 'error', 'error': {'code': code, 'message': message}})


def install_realtime_routes(app, speech):
    realtime = RealtimeSpeech(speech)

    @app.post(CLIENT_SECRETS, operation_id='compute__realtime_client_secret', tags=['Services'],
              response_model=ClientSecretResponse, responses=problem_responses(400, 401, 429, 503),
              openapi_extra={'security': [{}], 'x-websocket': {
                  'path': REALTIME, 'query': {'model': 'The model from the issued session'},
                  'subprotocols': ['realtime', SECRET_PROTOCOL + '{value}'],
                  'client-events': ['response.create'],
                  'server-events': ['session.created', 'response.created', 'response.output_audio.delta',
                                    'response.output_audio.done', 'response.done', 'error'],
              }})
    async def client_secret(body: ClientSecretRequest, request: Request,
                            authorization: str | None = Depends(bearer_header)):
        """Issue a single-use client secret for the Realtime text-to-speech WebSocket at /v1/realtime. Configure a SUSI API key to require its Bearer value here. The secret expires within 60 seconds and is bound to the model and request Origin. Send the same model as the WebSocket query parameter and offer the realtime and openai-insecure-api-key.{value} subprotocols. After session.created send one response.create with a user input_text message of up to 4096 characters. The socket emits base64 audio deltas in signed 16-bit little-endian mono PCM at 24 kHz, followed by response.done on success. Both public model IDs use the same enabled synthesis pool. Realtime voice IDs can map to provider voices through realtime_voices. The default marin maps to the model's configured voice. The service uses the same synthesis fleet as WAV output to read the text verbatim and accepts text-only input and audio-only output. On Apple Silicon Macs without explicit tts or speech configuration, the first response.create checks local Ollama and prepares phonon:de. Concurrent narrations and WAV requests share any download. Setup failures emit an error event with the cause. Client secrets are process-local. Route both HTTP and WebSocket requests to the same process."""
        response = realtime.issue(body, request, authorization)
        return JSONResponse(response.model_dump(mode='json'), headers={'Cache-Control': 'no-store'})

    app.add_api_websocket_route(REALTIME, realtime.connect)
