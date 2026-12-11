"""OpenAI Realtime text-to-speech sessions for the SUSI Builder browser client."""

import asyncio
import base64
import secrets
import time
from dataclasses import dataclass
from hmac import compare_digest
from typing import Literal
from uuid import uuid4

from fastapi import Depends, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field

from ..shared.http.auth import bearer_header
from ..shared.http.errors import ServiceError
from ..shared.http.responses import problem_responses
from ..shared.observability.correlation import correlation_scope

from .catalogue import MAX_INPUT_CHARACTERS
from .models import DEFAULT_REALTIME_VOICE, ChatterboxLanguage, SpeechModelID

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
    language: ChatterboxLanguage | None = Field(default=None, description='Chatterbox output language. Omit for the saved default.')
    voice: str = Field(default=DEFAULT_REALTIME_VOICE, min_length=1, max_length=256)


class Audio(RealtimeParameters):
    input: AudioInput = Field(default_factory=AudioInput)
    output: AudioOutput = Field(default_factory=AudioOutput)


class Session(RealtimeParameters):
    type: Literal['realtime'] = 'realtime'
    model: SpeechModelID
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
    text: str = Field(min_length=1, max_length=MAX_INPUT_CHARACTERS)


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
    model_id: str
    origin: str | None
    deadline: float


class RealtimeSpeech:
    def __init__(self, speech):
        self.speech = speech
        self.grants: dict[str, SessionGrant] = {}
        self.open_sessions = 0

    def issue(self, body: ClientSecretRequest, request: Request, authorization: str | None) -> ClientSecretResponse:
        key = self.speech.settings.susi_api_key.get_secret_value()
        if key and not compare_digest((authorization or '').encode(), ('Bearer ' + key).encode()):
            raise ServiceError(401, 'invalid_api_key', 'Provide the configured SUSI API key.')
        route = self.speech.route(body.session.model)
        route.resolve(body.session.audio.output.voice, body.session.audio.output.language)

        now = time.monotonic()
        for token, grant in list(self.grants.items()):
            if grant.deadline <= now:
                del self.grants[token]
        if len(self.grants) >= MAX_SECRETS:
            raise ServiceError(429, 'session_limit', 'Too many pending speech sessions. Try again shortly.')
        token = secrets.token_urlsafe(32)
        seconds = body.expires_after.seconds
        self.grants[token] = SessionGrant(body.session, route.id, request.headers.get('origin'), now + seconds)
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
        self.open_sessions += 1
        try:
            try:
                with correlation_scope(str(uuid4())):
                    await self.narrate(socket, grant)
            except (ValueError, RecursionError):
                await self.error(socket, 'invalid_event', 'Send one response.create event with user text.')
            except TimeoutError:
                await self.error(socket, 'speech_timeout', 'Speech output timed out.')
            await socket.close()
        except (WebSocketDisconnect, OSError):
            return
        finally:
            self.open_sessions -= 1

    async def narrate(self, socket, grant):
        session = grant.session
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
        generation = asyncio.create_task(self.stream(socket, grant, text))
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

    async def stream(self, socket, grant, text):
        output = grant.session.audio.output
        response_id = 'resp_' + uuid4().hex
        event = {'response_id': response_id, 'item_id': 'item_' + uuid4().hex, 'output_index': 0, 'content_index': 0}
        try:
            async with self.speech.open(socket.state, grant.model_id, text, output.voice, output.language) as chunks:
                await socket.send_json({'type': 'response.created', 'response': {'id': response_id, 'status': 'in_progress'}})
                async for chunk in chunks:
                    for offset in range(0, len(chunk), PCM_CHUNK_BYTES):
                        pcm = chunk[offset:offset + PCM_CHUNK_BYTES]
                        await socket.send_json({'type': 'response.output_audio.delta', **event,
                                                'delta': base64.b64encode(pcm).decode('ascii')})
            await socket.send_json({'type': 'response.output_audio.done', **event})
            await socket.send_json({'type': 'response.done', 'response': {'id': response_id, 'status': 'completed'}})
        except ServiceError as exc:
            await self.error(socket, exc.code, exc.detail)

    @staticmethod
    async def error(socket, code, message):
        await socket.send_json({'type': 'error', 'error': {'code': code, 'message': message}})


def install_realtime_routes(app, speech):
    realtime = RealtimeSpeech(speech)

    @app.post(CLIENT_SECRETS, operation_id='compute__realtime_client_secret', tags=['Services'],
              response_model=ClientSecretResponse, responses=problem_responses(400, 401, 429, 503),
              openapi_extra={'security': [{}], 'requestBody': {'content': {
                  'application/json': {'example': {'session': {'model': 'pocket-tts'}}},
              }}, 'x-websocket': {
                  'path': REALTIME, 'query': {'model': 'The model from the issued session'},
                  'subprotocols': ['realtime', SECRET_PROTOCOL + '{value}'],
                  'client-events': ['response.create'],
                  'client-event-example': {'type': 'response.create', 'response': {'input': [{
                      'type': 'message', 'role': 'user',
                      'content': [{'type': 'input_text', 'text': 'Guten Morgen.'}],
                  }]}},
                  'server-events': ['session.created', 'response.created', 'response.output_audio.delta',
                                    'response.output_audio.done', 'response.done', 'error'],
              }})
    async def client_secret(body: ClientSecretRequest, request: Request,
                            authorization: str | None = Depends(bearer_header)):
        """Issue a single-use secret for a Realtime narration session. A missing Chatterbox runtime returns 503.

        Send the configured SUSI Bearer key if one is set. Within 60 seconds, open the WebSocket
        on the same Brain process with the issued model, matching Origin and both subprotocols
        listed in `x-websocket`. After `session.created`, send one user text of up to 4,096
        characters using the example event. The session binds tts-1 to the default model at issue time. Each audio delta carries base64-encoded 24 kHz
        mono signed 16-bit little-endian PCM. Success ends with `response.done`.

        Choose an enabled synthesis model or tts-1 for the configured default. The marin voice uses its default speaker.
        Clients can request any enabled voice by name. For Chatterbox, session.audio.output.language can override the
        configured language for this narration. Model load or synthesis failures emit an error event. A worker crash
        or audio timeout ends this narration. A later session can start a new worker.
        """
        response = realtime.issue(body, request, authorization)
        return JSONResponse(response.model_dump(mode='json'), headers={'Cache-Control': 'no-store'})

    app.add_api_websocket_route(REALTIME, realtime.connect)
    return realtime
