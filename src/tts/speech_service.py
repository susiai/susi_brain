"""Generate speech with local synthesis engines managed by Brain."""

import asyncio
import logging
import os
import platform
import subprocess
from contextlib import asynccontextmanager

from fastapi import Body, Request
from fastapi.responses import Response, StreamingResponse

from ..performance import MovingAverage
from ..readiness import InferenceResult
from .readiness import model_readiness
from .catalogue import MAX_INPUT_CHARACTERS, RESPONSE_FORMATS, SynthesisRoute
from .chatterbox import ChatterboxEngine, RUNTIME_MESSAGE
from .models import CHATTERBOX_MODEL, DEFAULT_MODEL_ALIAS, DEFAULT_VOICE_ALIASES, POCKET_LANGUAGE_CODES, POCKET_VOICES, ChatterboxLanguage
from .piper import THORSTEN_HIGH, PiperFiles
from .worker import SAMPLE_RATE, WAV_HEADER, SynthesisWorker, WorkerBusyTimeout
from .bundles import PocketBundles, load_bundle
from ..shared.devices import stream_on_device, torch_candidates
from ..shared.http.errors import ServiceError
from ..shared.http.upstream import proxy_error

logger = logging.getLogger(__name__)


def load_pocket(language):
    from pocket_tts import TTSModel
    return TTSModel.load_model(language=language)


class PocketEngine:
    def __init__(self, bundles):
        self.bundles = bundles
        self.device = None
        self.folder = None
        self.language = None
        self.model = None
        self.states = {}

    def prepare(self, voice, device):
        language = POCKET_VOICES[voice]
        folder = self.bundles.locate(language)
        if self.language != language or self.folder != folder or self.device != device:
            self.model = self.language = None
            self.states.clear()
            model = load_bundle(folder, language) if folder else load_pocket(language)
            if device == 'cpu' and platform.system() == 'Darwin' and platform.machine() == 'arm64':
                # Pocket sets one intra-op thread at import. Its decoder has a separate thread.
                import torch
                torch.set_num_threads(min(4, os.cpu_count() or 1))
            if device != 'cpu':
                model.to(device)
            if model.sample_rate != SAMPLE_RATE:
                raise ValueError('Expected Pocket TTS audio at 24 kHz.')
            self.model, self.language, self.folder, self.device = model, language, folder, device
            logger.info('Loaded Pocket TTS %s on %s', language, device)
        if voice not in self.states:
            source = folder / 'voices' / (voice + '.safetensors') if folder else voice
            if folder and not source.is_file():
                raise ServiceError(503, 'voice_unavailable', f'The installed {language} bundle is missing the {voice} voice embedding.')
            self.states[voice] = self.model.get_state_for_audio_prompt(source)

    def generate(self, text, voice, stop):
        current = self.device if POCKET_VOICES[voice] == self.language else None
        # Pocket 4.0.1 runs its generator and decoder on separate threads. On MPS
        # they can abort inside the Metal driver before Python can retry on CPU.
        devices = [device for device in torch_candidates(current) if device != 'mps']
        yield from stream_on_device(devices, lambda device: self._generate(text, voice, stop, device))

    def _generate(self, text, voice, stop, device):
        try:
            self.prepare(voice, device)
        except ServiceError:
            raise
        except Exception as exc:
            logger.exception('Could not prepare Pocket TTS voice %s', voice)
            raise ServiceError(503, 'voice_unavailable',
                               'Could not load the Pocket TTS weights or voice. Check the server model cache and download access.') from exc
        try:
            stream = self.model.generate_audio_stream(self.states[voice], text, stop=stop)
            try:
                for chunk in stream:
                    if stop.is_set():
                        continue
                    pcm = chunk.detach().cpu().numpy().clip(-1, 1)
                    data = (pcm * 32767).round().astype('<i2').tobytes()
                    if data:
                        yield data
            except GeneratorExit:
                # Pocket joins its decoder at the end of iteration. Drain ready
                # frames after cancellation before the next request uses the model.
                stop.set()
                for _ in stream:
                    pass
                raise
        except ServiceError:
            raise
        except Exception as exc:
            logger.exception('Pocket TTS generation failed')
            raise ServiceError(500, 'synthesis_failed', 'Pocket TTS could not finish generating speech.') from exc


class AudioStream(StreamingResponse):
    """Own the model lease even if the client disconnects before the first send."""

    def __init__(self, lease, chunks, output):
        self.lease = lease
        async def body():
            if output == 'wav':
                yield WAV_HEADER
            async for chunk in chunks:
                yield chunk
        super().__init__(body(), media_type='audio/wav' if output == 'wav' else 'audio/pcm',
                         headers={'Cache-Control': 'no-store', 'X-Accel-Buffering': 'no'})

    async def __call__(self, scope, receive, send):
        try:
            await super().__call__(scope, receive, send)
        except BaseException as exc:
            await self.lease.__aexit__(type(exc), exc, exc.__traceback__)
            raise
        else:
            await self.lease.__aexit__(None, None, None)


class SpeechSynthesis:
    def __init__(self, app, directory):
        self.app = app
        self.inference_results = {}
        self.performance = {}
        data_path = app.state.settings.data_path
        self.bundles = PocketBundles(directory / 'pocket-models', data_path)
        self.piper_files = PiperFiles(directory / 'piper-models', data_path)
        self.chatterbox = ChatterboxEngine(directory / 'chatterbox-voices', data_path)
        self.chatterbox_worker = SynthesisWorker(CHATTERBOX_MODEL, directory, data_path)
        self.pocket_worker = SynthesisWorker('pocket-tts', directory, data_path)
        self.piper_worker = SynthesisWorker('piper', directory, data_path)

    async def close(self):
        await asyncio.gather(self.pocket_worker.close(), self.piper_worker.close(), self.chatterbox_worker.close())

    @property
    def settings(self):
        return self.app.state.settings

    def _route(self, model, config):
        if model == 'pocket-tts':
            voices, languages, voice_languages, missing = {}, {}, {}, set()
            for voice in config.voices:
                language = POCKET_VOICES[voice]
                folder = self.bundles.locate(language)
                if folder and not (folder / 'voices' / (voice + '.safetensors')).is_file():
                    missing.add(voice)
                    continue
                code = POCKET_LANGUAGE_CODES[language]
                voices[voice] = voice
                languages[code] = language.title()
                voice_languages[voice] = code
            return SynthesisRoute(
                id=model, name='Pocket TTS', engine='pocket-tts', worker=self.pocket_worker, voices=voices,
                default_voice=config.default_voice, languages=languages, language_mode='voice',
                default_language=voice_languages.get(config.default_voice), voice_languages=voice_languages,
                loaded=self.pocket_worker.resident is not None, loaded_language=POCKET_LANGUAGE_CODES.get(self.pocket_worker.resident),
                missing_voices=missing)
        if model == CHATTERBOX_MODEL:
            return SynthesisRoute(
                id=model, name='Chatterbox Multilingual', engine=CHATTERBOX_MODEL, worker=self.chatterbox_worker,
                voices={v: 'Built-in voice' if v == 'builtin' else v for v in self.chatterbox.voices()},
                default_voice=config.chatterbox_voice, languages={lang.value: lang.name for lang in ChatterboxLanguage},
                language_mode='request', default_language=config.chatterbox_language.value,
                loaded=self.chatterbox_worker.resident is not None)
        name = model.removeprefix('piper/')
        info = self.piper_files.info(name)
        if info is None:
            return None
        return SynthesisRoute(
            id=model, name='Piper · Thorsten High' if name == THORSTEN_HIGH else name,
            engine='piper', worker=self.piper_worker, voices=info.speakers,
            default_voice=str(config.piper_models[name]), languages={info.language: info.language},
            language_mode='fixed', default_language=info.language, loaded=self.piper_worker.resident == name)

    def catalogue(self, endpoints):
        config = self.settings.tts
        if not config.enabled:
            return []
        return [self.model_card(route, endpoints) for model in config.model_ids()
                if (route := self._route(model, config)) and route.voices]

    def model_card(self, route, endpoints):
        return route.card(self.settings.tts.default_model, endpoints, model_readiness(self, route.id, route))

    def configured_route(self, model):
        config = self.settings.tts
        if not config.enabled:
            raise ServiceError(503, 'speech_unavailable', 'Local speech synthesis is disabled.')
        if model == DEFAULT_MODEL_ALIAS:
            model = config.default_model
        if model not in config.model_ids():
            raise ServiceError(400, 'invalid_model', 'Choose a model from the speech synthesis catalogue.')
        route = self._route(model, config)
        if route is None:
            raise ServiceError(503, 'model_unavailable', 'The selected model files are missing or invalid.')
        return route

    def route(self, model):
        route = self.configured_route(model)
        if route.id == CHATTERBOX_MODEL and not self.chatterbox.runtime_installed():
            raise ServiceError(503, 'chatterbox_unavailable', RUNTIME_MESSAGE)
        return route

    @asynccontextmanager
    async def open(self, state, model, text, requested, language=None):
        if not isinstance(text, str) or not text.strip() or len(text) > MAX_INPUT_CHARACTERS:
            raise ServiceError(400, 'invalid_input', 'Provide 1–4096 characters of text.')
        config = self.settings.tts
        route = self.route(model)
        worker, selection, target = route.resolve(requested, language)
        state.compute_target = {'group': 'speech', 'model': target}
        is_default_voice = (requested is None or requested in (*DEFAULT_VOICE_ALIASES, route.default_voice)) and (
            language is None or language == route.default_language)
        def measured(rate):
            self.performance.setdefault(route.id, MovingAverage()).observe(rate)

        try:
            async with worker.stream(text, selection, self.settings.speech_timeout_seconds, on_complete=measured) as chunks:
                async def observe():
                    audible = False
                    async for chunk in chunks:
                        if is_default_voice and not audible:
                            audible = chunk.count(0) < len(chunk)
                        yield chunk
                    if is_default_voice and self.settings.tts is config:
                        result = InferenceResult(success=True) if audible else InferenceResult(
                            success=False, code='silent_audio', detail='Synthesis produced only silent audio.')
                        self.inference_results[route.id] = (result, worker.process)
                yield observe()
        except WorkerBusyTimeout:
            raise
        except ServiceError as exc:
            if is_default_voice and exc.status >= 500 and self.settings.tts is config:
                self.inference_results[route.id] = (InferenceResult(success=False, code=exc.code, detail=exc.detail), None)
            raise

    async def post(self, request: Request, data: dict | None = Body(default=None)):
        data = data or {}
        legacy = request.scope['route'].path == '/api/v1/compute/speech'
        output = data.get('response_format', 'wav' if legacy else RESPONSE_FORMATS[0])
        if (set(data) - {'model', 'input', 'voice', 'response_format', 'speed', 'stream_format', 'language'}
                or output not in (('wav',) if legacy else RESPONSE_FORMATS)
                or type(data.get('speed', 1)) not in (int, float) or data.get('speed', 1) != 1
                or data.get('stream_format', 'audio') != 'audio'):
            return proxy_error(400, 'unsupported_speech_option', 'Unsupported output format, speed or streaming option.')
        try:
            lease = self.open(request.state, data.get('model'), data.get('input'), data.get('voice'), data.get('language'))
            if output != 'mp3':
                return AudioStream(lease, await lease.__aenter__(), output)
            async with lease as chunks:
                pcm = bytearray()
                async for chunk in chunks:
                    pcm.extend(chunk)
            result = await asyncio.to_thread(subprocess.run, [
                'ffmpeg', '-nostdin', '-loglevel', 'error', '-f', 's16le', '-ar', str(SAMPLE_RATE),
                '-ac', '1', '-i', 'pipe:0', '-codec:a', 'libmp3lame', '-f', 'mp3', 'pipe:1',
            ], input=pcm, capture_output=True, check=True, timeout=self.settings.speech_timeout_seconds)
            return Response(result.stdout, media_type='audio/mpeg', headers={'Cache-Control': 'no-store'})
        except ServiceError as exc:
            return proxy_error(exc.status, exc.code, exc.detail)
        except (OSError, subprocess.SubprocessError):
            return proxy_error(503, 'encoding_failed', 'FFmpeg could not encode the generated speech as MP3.')
