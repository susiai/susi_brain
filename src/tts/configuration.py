"""Configure local speech synthesis engines and their model files."""

from tempfile import TemporaryFile

from fastapi import Depends, Request, Response
from fastapi.concurrency import run_in_threadpool
from pydantic import BaseModel
from starlette.datastructures import UploadFile
from starlette.formparsers import MultiPartException, MultiPartParser

from .models import POCKET_VOICES, PIPER_NAME, ChatterboxLanguage, SynthesisSettings
from .piper import MAX_CONFIG_BYTES, MAX_MODEL_BYTES, THORSTEN_HIGH, PiperMetadata
from ..shared.http.responses import problem_responses
from ..shared.http.errors import ServiceError
from .bundles import MAX_BUNDLE_BYTES
from .worker import WorkerBusyTimeout, check_native
from .readiness import synthesis_readiness
from ..readiness import InferenceResult, ModelReadiness, ServiceReadiness


class VoiceEdit(BaseModel, extra='forbid'):
    revision: str
    synthesis: SynthesisSettings


class SynthesisCheck(BaseModel, extra='forbid'):
    revision: str
    model: str = 'tts-1'


class VoiceView(VoiceEdit):
    readiness: ServiceReadiness
    catalogue: dict[str, str]
    installed: dict[str, list[str]]
    piper_catalogue: dict[str, PiperMetadata]
    chatterbox_installed: bool
    chatterbox_languages: dict[str, str]
    chatterbox_voices: list[str]
    requires_key: bool


def install_synthesis_configuration(app, configuration, authorize):
    path = '/api/v1/compute/configuration/tts'

    bundles = app.state.speech.bundles
    piper = app.state.speech.piper_files

    chatterbox = app.state.speech.chatterbox

    def snapshot(response):
        response.headers['Cache-Control'] = 'no-store'
        return VoiceView(readiness=synthesis_readiness(app.state.speech), revision=configuration.revision, synthesis=app.state.settings.tts, catalogue=POCKET_VOICES,
                         chatterbox_installed=chatterbox.runtime_installed(),
                         chatterbox_languages={lang.value: lang.name for lang in ChatterboxLanguage},
                         chatterbox_voices=chatterbox.voices(), installed=bundles.inventory(), piper_catalogue=piper.inventory(),
                         requires_key=bool(app.state.settings.susi_api_key.get_secret_value()))

    @app.get(path, tags=['Configuration'], operation_id='compute__tts_configuration')
    async def current(response: Response) -> VoiceView:
        """Read enabled synthesis models, model defaults, Piper speakers, and Chatterbox installation status, languages and reference voices."""
        return snapshot(response)

    @app.post(path + '/check', tags=['Configuration'], operation_id='compute__check_tts_model',
              responses=problem_responses(400, 401, 403, 409, 503), openapi_extra={'security': [{}]})
    async def check(body: SynthesisCheck, request: Request, response: Response, authorized=Depends(authorize)) -> ModelReadiness:
        """Run one short local inference with the saved default voice and language. The model defaults to tts-1.
        This may fetch weights on first use. A completed check returns the model report, including failed checks.
        Results are process-local. Concurrent configuration edits invalidate the check."""
        configuration.check_revision(body.revision)
        speech = app.state.speech
        config = speech.settings.tts
        model = config.default_model if body.model == 'tts-1' else body.model
        if not config.enabled or model not in config.model_ids():
            speech.route(model)
        try:
            async with speech.open(request.state, model, 'Hallo.', None) as chunks:
                async for _ in chunks:
                    pass  # The shared inference path records the outcome after the last audio frame.
        except WorkerBusyTimeout as exc:
            raise ServiceError(409, 'worker_busy', 'The worker is busy. Retry the check when it is available.') from exc
        except ServiceError as exc:
            if speech.settings.tts is config:
                speech.inference_results[model] = (InferenceResult(success=False, code=exc.code, detail=exc.detail), None)
        configuration.check_revision(body.revision)
        response.headers['Cache-Control'] = 'no-store'
        return next(row for row in synthesis_readiness(speech).models if row.id == model)

    @app.put(path, tags=['Configuration'], operation_id='compute__save_tts_configuration',
             responses=problem_responses(401, 403, 409, 422, 500, 503, 504), openapi_extra={'security': [{}]})
    async def replace(edit: VoiceEdit, response: Response, authorized=Depends(authorize)) -> VoiceView:
        """Select enabled synthesis models, their speakers and the default model used for tts-1. Send the current revision. Writes require the
        configured SUSI Bearer key when enabled and same-origin browser requests. Conflicting edits return 409.
        Enabling Chatterbox checks its Python runtime in an isolated process. A failed check returns 503,
        a timed-out check returns 504, and both preserve the saved selection.
        Model weights load on the first synthesis request."""
        if (edit.synthesis.chatterbox_enabled and edit.synthesis.chatterbox_voice != 'builtin'
                and chatterbox.reference(edit.synthesis.chatterbox_voice) is None):
            raise ServiceError(422, 'invalid_voice', 'Choose an installed Chatterbox reference voice.')
        for name, speaker in edit.synthesis.piper_models.items():
            info = piper.info(name)
            if info is None or str(speaker) not in info.speakers:
                raise ServiceError(422, 'invalid_piper_model', 'Choose an installed Piper model and a valid speaker ID.')
        if edit.synthesis.chatterbox_enabled and not app.state.settings.tts.chatterbox_enabled:
            await run_in_threadpool(check_native, 'chatterbox-multilingual', app.state.settings.speech_timeout_seconds)
        changed = app.state.settings.tts != edit.synthesis
        configuration.save_local(edit.revision, app, 'tts', edit.synthesis)
        if changed:
            app.state.speech.inference_results.clear()
        return snapshot(response)

    @app.post(path + '/piper/presets/' + THORSTEN_HIGH, tags=['Configuration'],
              operation_id='compute__install_thorsten_high', status_code=201,
              responses=problem_responses(401, 403, 409, 422, 500, 503, 504), openapi_extra={'security': [{}]})
    async def install_thorsten_high(authorized=Depends(authorize)) -> dict[str, str]:
        """Install the German Piper voice Thorsten High from the rhasspy/piper-voices v1.0.0 release.
        Brain reuses cached files, validates the ONNX model and publishes it alongside installed Piper voices.
        An existing model returns 409. Save synthesis settings to enable the installed model."""
        await run_in_threadpool(piper.install_thorsten_high, app.state.settings.speech_timeout_seconds)
        return {'model': 'piper/' + THORSTEN_HIGH}

    @app.put(path + '/piper/{name}', tags=['Configuration'], operation_id='compute__install_piper_model',
             status_code=201, responses=problem_responses(400, 401, 403, 409, 413, 422, 500, 503, 504),
             openapi_extra={'security': [{}], 'requestBody': {'required': True, 'content': {
                 'multipart/form-data': {'schema': {'type': 'object', 'required': ['model', 'config'],
                     'properties': {key: {'type': 'string', 'format': 'binary'} for key in ('model', 'config')}}}}}})
    async def install_piper(name: str, request: Request, authorized=Depends(authorize)) -> dict[str, str]:
        """Validate and install paired <name>.onnx and <name>.onnx.json files atomically.
        Validation runs in an isolated process before publication. Enable the installed model with a separate synthesis settings update. Limits are 1 GiB for weights and 2 MiB for JSON. Existing models return 409."""
        if not PIPER_NAME.fullmatch(name):
            raise ServiceError(422, 'invalid_model_name', 'Choose a simple Piper model name.')
        size = 0
        async def bounded():
            nonlocal size
            async for chunk in request.stream():
                size += len(chunk)
                if size > MAX_MODEL_BYTES + MAX_CONFIG_BYTES + 65536:
                    raise MultiPartException('too_large')
                yield chunk
        try:
            form = await MultiPartParser(request.headers, bounded(), max_files=2, max_fields=0).parse()
        except MultiPartException as exc:
            if exc.message == 'too_large':
                raise ServiceError(413, 'model_too_large', 'Piper upload exceeds the size limit.') from exc
            raise ServiceError(422, 'invalid_piper_upload', 'Upload weights and configuration as multipart files.') from exc
        try:
            model, config = form.get('model'), form.get('config')
            if (not isinstance(model, UploadFile) or not isinstance(config, UploadFile)
                    or model.filename != name + '.onnx' or config.filename != name + '.onnx.json'
                    or not model.size or not config.size):
                raise ServiceError(422, 'invalid_piper_upload', 'Select matching .onnx and .onnx.json files.')
            if model.size > MAX_MODEL_BYTES or config.size > MAX_CONFIG_BYTES:
                raise ServiceError(413, 'model_too_large', 'Weights must fit within 1 GiB and configuration within 2 MiB.')
            await run_in_threadpool(piper.install, name, model.file, config.file, app.state.settings.speech_timeout_seconds)
        finally:
            await form.close()
        return {'model': 'piper/' + name}

    @app.put(path + '/bundles/{language}', tags=['Configuration'], operation_id='compute__install_pocket_bundle',
             status_code=201, responses=problem_responses(400, 401, 403, 409, 413, 422, 500),
             openapi_extra={'security': [{}], 'requestBody': {'required': True, 'content': {
                 'application/zip': {'schema': {'type': 'string', 'format': 'binary'}}}}})
    async def install(language: str, request: Request, authorized=Depends(authorize)) -> dict[str, str]:
        """Install an offline Pocket TTS bundle for a catalogue language. Send a ZIP containing model.safetensors,
        tokenizer.json and voices/<voice>.safetensors. The upload and unpacked files must each fit within 1 GiB.
        Installed language bundles take precedence on the next request. Duplicate installs return 409."""
        if language not in POCKET_VOICES.values():
            raise ServiceError(422, 'invalid_language', 'Choose a language from the voice catalogue.')
        if not bundles.private():
            raise ServiceError(409, 'public_model_path', 'Use a private configuration directory for model files.')
        if bundles.locate(language):
            raise ServiceError(409, 'bundle_exists', 'Weights for this language are already installed.')
        bundles.directory.mkdir(mode=0o700, exist_ok=True)
        with TemporaryFile(dir=bundles.directory) as upload:
            size = 0
            async for chunk in request.stream():
                size += len(chunk)
                if size > MAX_BUNDLE_BYTES:
                    raise ServiceError(413, 'bundle_too_large', 'The upload exceeds 1 GiB.')
                await run_in_threadpool(upload.write, chunk)
            upload.seek(0)
            await run_in_threadpool(bundles.install, upload, language)
        if language == POCKET_VOICES[app.state.settings.tts.default_voice]:
            app.state.speech.inference_results.pop('pocket-tts', None)
        return {'language': language}
