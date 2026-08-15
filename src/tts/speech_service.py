"""Ollama WAV synthesis through the shared authenticated HTTP pool and routing."""

import asyncio
import json
import unicodedata

import httpx
from fastapi import Body, Request
from fastapi.responses import StreamingResponse

from ..shared.http.errors import ServiceError
from ..shared.observability.correlation import outbound_headers
from ..config import MODEL_ALIASES
from ..routing import audio_target, endpoint_id
from ..shared.http.upstream import bounded_body, proxy_error, MAX_MODELS_BYTES, provider_error
from .local_ollama import LocalOllamaModel, local_error_detail
from .wav import wav_header, wav_duration, MAX_WAV_HEADER, UNKNOWN_SIZE

MAX_AUDIO_BYTES = 32 * 1024 * 1024
WAV_TYPES = {'audio/wav', 'audio/x-wav', 'audio/wave', 'audio/vnd.wave', 'application/octet-stream'}


def voice_key(value):
    return ''.join(c for c in unicodedata.normalize('NFD', value).casefold() if not unicodedata.combining(c))


class WaveStream(StreamingResponse):
    """Forward bounded audio bytes; a broken stream ends instead of appending JSON."""

    def __init__(self, upstream, iterator, prefix, info, connection):
        self.upstream, self.iterator, self.prefix, self.info = upstream, iterator, prefix, info
        self.connection = connection
        super().__init__(self.chunks(), status_code=upstream.status_code, media_type='audio/wav', headers={
            'Cache-Control': 'no-store', 'X-Accel-Buffering': 'no',
            'X-Content-Type-Options': 'nosniff',
        })

    async def chunks(self):
        size = len(self.prefix)
        yield self.prefix
        async for chunk in self.iterator:
            size += len(chunk)
            if size > MAX_AUDIO_BYTES:
                raise ValueError('The upstream audio stream exceeds its size limit.')
            yield chunk
        wav_duration(self.info, size)

    async def aclose(self):
        try:
            await self.upstream.aclose()
        finally:
            self.connection.release()

    async def __call__(self, scope, receive, send):
        try:
            await super().__call__(scope, receive, send)
        finally:
            await self.aclose()


class SpeechSynthesis:
    def __init__(self, chat):
        self.chat, self.settings, self.routing = chat, chat.settings, chat.routing
        self.local_model = LocalOllamaModel()

    async def describe(self, endpoint, model):
        """Read only Ollama's bounded /api/show metadata, preserving a deployment prefix."""
        if not endpoint.url.endswith('/v1'):
            raise ServiceError(503, 'speech_metadata_unavailable', 'Ollama requires an API base ending in /v1.')
        try:
            async def read():
                async with self.chat.client.stream('POST', endpoint.url[:-3] + '/api/show',
                        json={'model': model}, headers={**outbound_headers(), **endpoint.authorization_headers()},
                        timeout=self.settings.model_probe_timeout_seconds) as response:
                    if response.status_code == 404:
                        raise ServiceError(503, 'speech_model_missing', f'Ollama could not find speech model {model}.')
                    if response.status_code != 200:
                        raise ServiceError(503, 'speech_metadata_unavailable',
                                           f'Ollama /api/show returned HTTP {response.status_code}.')
                    value = json.loads(await bounded_body(response, MAX_MODELS_BYTES))
                    if not isinstance(value, dict) or not isinstance(value.get('capabilities'), list):
                        raise ValueError()
                    if 'speech' not in value['capabilities']:
                        raise ServiceError(503, 'not_speech_model', 'The model does not advertise speech synthesis.')
                    voices = value.get('voices', ['default'])
                    if (not isinstance(voices, list) or len(voices) > 1024 or any(not isinstance(voice, str)
                            or not voice.strip() or len(voice) > 256
                            or any(ord(c) < 32 or ord(c) == 127 for c in voice) for voice in voices)):
                        raise ValueError()
                    return {'voices': list(dict.fromkeys(['default', *voices])), 'formats': ['wav'],
                            'sample_rate': 24000, 'channels': 1, 'sample_width': 2}
            return await asyncio.wait_for(read(), self.settings.model_probe_timeout_seconds)
        except (httpx.TimeoutException, TimeoutError):
            raise ServiceError(503, 'speech_metadata_timeout', 'Ollama timed out reading the speech model metadata.') from None
        except httpx.HTTPError:
            raise ServiceError(503, 'speech_metadata_unavailable', 'Could not connect to Ollama to read the speech model metadata.') from None
        except (ValueError, RecursionError):
            raise ServiceError(503, 'speech_metadata_invalid', 'Ollama returned invalid speech model metadata.') from None

    async def supports_voice(self, endpoint, model, voice):
        try:
            description = await self.describe(endpoint, model)
        except ServiceError:
            return False
        return any(voice_key(name) == voice_key(voice) for name in description['voices'])

    async def post(self, request: Request, data: dict | None = Body(default=None)):
        return await self.synthesize(request.state, data)

    async def synthesize(self, state, data, *, realtime=False):
        data = data or {}
        if data.get('model') not in MODEL_ALIASES:
            return proxy_error(400, 'invalid_model', 'Choose model small or smart.')
        settings, routing = self.settings, self.routing
        routes = settings.active_audio_models('tts')
        if not routes:
            return proxy_error(503, 'speech_unavailable', 'No synthesis model is enabled.')
        if not isinstance(data.get('input'), str) or not data['input'].strip() or len(data['input']) > 4096:
            return proxy_error(400, 'invalid_input', 'Provide nonempty input of at most 4096 characters.')
        voice = data.get('voice')
        if 'voice' in data and (not isinstance(voice, str) or not voice.strip() or len(voice) > 256
                or any(ord(c) < 32 or ord(c) == 127 for c in voice)):
            return proxy_error(400, 'invalid_voice', 'Provide a nonempty voice name of at most 256 characters.')
        if (set(data) - {'model', 'input', 'voice', 'response_format', 'speed', 'stream_format'}
                or data.get('response_format', 'wav') != 'wav'
                or type(data.get('speed', 1)) not in (int, float) or data.get('speed', 1) != 1
                or data.get('stream_format', 'audio') != 'audio'):
            return proxy_error(400, 'unsupported_speech_option', 'Only WAV, speed 1 and stream_format audio are supported.')
        if self.chat.client is None:
            return proxy_error(503, 'speech_unavailable', 'The speech transport has not started.')
        automatic = settings.automatic_local_speech
        if automatic:
            endpoint, = settings.audio_endpoints('tts')
            route, = routes
            try:
                description = await self.local_model.prepare(self.chat, endpoint, self.describe)
            except ServiceError as exc:
                return proxy_error(exc.status, exc.code, f'Preparing {route.name} at {endpoint.url}: {exc.detail}')
            if not self.settings.automatic_local_speech:
                return proxy_error(503, 'speech_configuration_changed', 'TTS settings changed during model preparation. Retry with the new configuration.')
            selected = route.voice if voice is None or realtime and voice == 'marin' else voice
            if not any(voice_key(selected) == voice_key(name) for name in description['voices']):
                return proxy_error(400, 'invalid_voice', f'The local model {route.name} does not offer that voice.')
            target = routing.select_audio('tts', [(endpoint, route.name, route.ranking, selected)])
        else:
            target = await audio_target(self.chat, settings, routing, 'tts', routes, voice=voice, realtime=realtime, verify_voice=self.supports_voice)
        if target is None:
            return proxy_error(503, 'speech_unavailable', 'No configured endpoint offers the requested speech route.')
        endpoint, model, voice, connection = target
        state.compute_target = {'group': data['model'], 'model': model, 'endpoint_id': endpoint_id(endpoint)}
        upstream = None
        try:
            payload = {**data, 'model': model, 'voice': voice, 'response_format': 'wav'}
            if settings.tts is None or endpoint.provider == 'ollama':
                payload['stream_format'] = 'audio'
            else:
                payload.pop('stream_format', None)
            upstream = await self.chat.client.send(self.chat.client.build_request('POST', endpoint.url + '/audio/speech',
                json=payload,
                headers={**outbound_headers(), **endpoint.authorization_headers(), 'Accept': 'audio/wav'},
                timeout=self.settings.speech_timeout_seconds), stream=True)
            if 300 <= upstream.status_code < 400:
                return proxy_error(502, 'upstream_redirect', 'The selected speech server returned a redirect.')
            if not upstream.is_success:
                if automatic:
                    detail = await local_error_detail(upstream)
                    return proxy_error(upstream.status_code, 'local_speech_failed', f'Local Ollama could not synthesize with {model}: {detail}')
                return provider_error(upstream)
            if upstream.headers.get('content-type', '').split(';', 1)[0].strip().lower() not in WAV_TYPES:
                raise ValueError('Expected audio.')
            iterator, prefix, info = upstream.aiter_bytes(), bytearray(), None
            # Validate the header and wait for real PCM before committing the HTTP success.
            async def first_audio():
                nonlocal info
                async for chunk in iterator:
                    prefix.extend(chunk)
                    if len(prefix) > MAX_AUDIO_BYTES:
                        raise ValueError('Audio exceeds its size limit.')
                    info = wav_header(prefix)
                    if info is not None and info['data_size'] != UNKNOWN_SIZE and info['offset'] + info['data_size'] > MAX_AUDIO_BYTES:
                        raise ValueError('Declared audio exceeds its size limit.')
                    if info is not None and len(prefix) >= info['offset'] + info['bytes_per_frame']:
                        return
                    if len(prefix) > MAX_WAV_HEADER:
                        raise ValueError('Invalid WAV header.')
                raise ValueError('Empty audio.')
            await asyncio.wait_for(first_audio(), self.settings.speech_timeout_seconds)
            response = WaveStream(upstream, iterator, bytes(prefix), info, connection)
            upstream = connection = None
            return response
        except (httpx.TimeoutException, asyncio.TimeoutError):
            return proxy_error(504, 'upstream_timeout', 'The selected speech server timed out.')
        except httpx.HTTPError:
            return proxy_error(502, 'upstream_unavailable', 'The selected speech server could not complete the request.')
        except (ValueError, RecursionError):
            return proxy_error(502, 'invalid_upstream_audio', 'The speech server returned invalid or oversized WAV audio.')
        finally:
            try:
                if upstream is not None:
                    await upstream.aclose()
            finally:
                if connection is not None:
                    connection.release()
