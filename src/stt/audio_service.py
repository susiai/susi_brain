"""Admit bounded multipart requests to supervised local transcription workers."""

import asyncio
from tempfile import NamedTemporaryFile

from fastapi import Request
from fastapi.exceptions import RequestValidationError
from starlette.datastructures import UploadFile
from starlette.requests import ClientDisconnect

from ..performance import MovingAverage
from ..readiness import InferenceResult
from ..shared.http.errors import ServiceError
from ..shared.http.upstream import proxy_error
from . import upload
from .local import ModelFiles
from .registry import TranscriptionRegistry

FORMATS = ('json', 'text', 'verbose_json', 'srt', 'vtt')


def transcription_options(form):
    if not isinstance(form.get('file'), UploadFile):
        raise ServiceError(400, 'missing_file', 'Choose an audio file to transcribe.')
    output = form.get('response_format') or 'json'
    if output not in FORMATS:
        raise ServiceError(400, 'invalid_format', 'Choose json, text, verbose_json, srt or vtt.')
    granularities = form.getlist('timestamp_granularities[]')
    if granularities and (output != 'verbose_json' or set(granularities) - {'segment', 'word'}):
        raise ServiceError(400, 'invalid_timestamps', 'Use segment or word timestamps with verbose_json.')
    try:
        temperature = float(form.get('temperature') or 0)
        if not 0 <= temperature <= 1:
            raise ValueError
    except (ValueError, TypeError):
        raise RequestValidationError([]) from None
    options = {}
    if language := form.get('language'):
        options['language'] = language
    if prompt := form.get('prompt'):
        options['initial_prompt'] = prompt
    if temperature:
        options['temperature'] = temperature
    if 'word' in granularities:
        options['word_timestamps'] = True
    return options, output, granularities or ['segment']


async def until_disconnect(request, job):
    # The multipart parser has consumed the full body. No other task reads receive.
    async def watch_connection():
        while True:
            if (await request.receive())['type'] == 'http.disconnect':
                return

    work = asyncio.create_task(job)
    disconnect = asyncio.create_task(watch_connection())
    try:
        done, _ = await asyncio.wait((work, disconnect), return_when=asyncio.FIRST_COMPLETED)
        if work in done:
            return work.result()
        raise ClientDisconnect()
    finally:
        for task in (work, disconnect):
            if not task.done():
                task.cancel()
        await asyncio.gather(work, disconnect, return_exceptions=True)


class VoiceTranscription:
    def __init__(self, directory, settings):
        self.settings = settings
        self.registry = TranscriptionRegistry(ModelFiles(directory, settings.data_path),
                                              settings.transcription_load_timeout_seconds)
        self.lock = asyncio.Lock()
        self.admitted = 0
        self.performance = {}

    async def post(self, request: Request):
        try:
            length = request.headers.get('content-length')
            if length is not None:
                if not length.isascii() or not length.isdecimal() or len(length) > 20:
                    raise ServiceError(400, 'invalid_content_length', 'Invalid Content-Length.')
                if int(length) > upload.MAX_FILE_BYTES + upload.MAX_OVERHEAD_BYTES:
                    raise upload.too_large()
            if self.admitted >= 1 + self.settings.transcription_max_waiting:
                raise ServiceError(429, 'transcription_overloaded', 'All transcription slots are occupied. Retry later.')
            if request.headers.get('content-type', '').partition(';')[0].strip().lower() != 'multipart/form-data':
                raise ServiceError(400, 'missing_file', 'Choose an audio file to transcribe.')
            self.admitted += 1
            try:
                return await self.receive_and_run(request)
            finally:
                self.admitted -= 1
        except ClientDisconnect:
            return proxy_error(499, 'client_disconnected', 'The client disconnected.')
        except ServiceError as exc:
            response = proxy_error(exc.status, exc.code, exc.detail)
            if exc.status == 429:
                response.headers['Retry-After'] = '1'
            return response

    async def receive_and_run(self, request):
        with NamedTemporaryFile() as recording:
            try:
                async with asyncio.timeout(self.settings.transcription_upload_timeout_seconds):
                    form = await upload.RecordingParser(request, recording).parse()
            except TimeoutError:
                raise ServiceError(408, 'upload_timeout', 'The transcription upload deadline expired.') from None
            args = transcription_options(form)
            model = form.get('model')
            self.require_worker(request, model)
            request.state.compute_target = {'group': 'transcription', 'model': model}
            return await until_disconnect(request, self.run(request, model, recording.name, args))

    def require_worker(self, request, model):
        worker = self.registry.models.get(model)
        if worker is None:
            if model in request.app.state.settings.stt.root:
                raise ServiceError(503, 'model_unavailable', 'This transcription model is not ready.')
            raise ServiceError(400, 'invalid_model', 'Supply a loaded model ID from the transcription catalogue.')
        return worker

    async def run(self, request, model, path, args):
        try:
            async with asyncio.timeout(self.settings.transcription_queue_timeout_seconds):
                await self.lock.acquire()
        except TimeoutError:
            raise ServiceError(429, 'transcription_queue_timeout', 'The transcription queue deadline expired. Retry later.') from None
        try:
            # Resolve again after waiting: an operator may have unloaded the model.
            worker = self.require_worker(request, model)
            previous = self.registry.inference_results.get(model)
            if not worker.loaded and previous and previous.success:
                self.registry.inference_results.pop(model)
            try:
                async with asyncio.timeout(self.settings.transcription_timeout_seconds):
                    response = await worker.infer(path, *args, self.settings.transcription_max_audio_seconds)
            except TimeoutError:
                error = ServiceError(504, 'transcription_timeout', 'The transcription deadline expired. Retry the request.')
                self.record_failure(model, worker, error)
                raise error from None
            except ServiceError as exc:
                self.record_failure(model, worker, exc)
                raise
            if self.registry.models.get(model) is worker:
                if response.status_code < 400:
                    self.performance.setdefault(model, MovingAverage()).observe(getattr(response, 'audio_rate', None))
                    self.registry.inference_results[model] = InferenceResult(success=True)
                    self.registry.errors.pop(model, None)
                elif response.status_code >= 500:
                    self.record_failure(model, worker, ServiceError(response.status_code, 'transcription_failed',
                                                                   f'Transcription returned HTTP {response.status_code}.'))
            return response
        finally:
            self.lock.release()

    def record_failure(self, model, worker, error):
        if self.registry.models.get(model) is worker:
            self.registry.inference_results[model] = InferenceResult(success=False, code=error.code, detail=error.detail)
