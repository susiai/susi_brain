"""Configure resident transcription models and install local Whisper checkpoints."""

import os
from tempfile import NamedTemporaryFile
from typing import Annotated, Literal

from fastapi import Depends, Request, Response
from fastapi.concurrency import run_in_threadpool
from pydantic import AfterValidator, BaseModel

from .models import CHECKPOINT_NAME, VOSK_NAME, TranscriptionLoadStatus, TranscriptionModels, model_id
from .vosk_archive import install_vosk
from ..shared.http.errors import ServiceError
from ..shared.http.responses import problem_responses

MAX_CHECKPOINT_BYTES = 4 * 1024**3


class TranscriptionEdit(BaseModel, extra='forbid'):
    revision: str
    models: TranscriptionModels


class TranscriptionAction(BaseModel, extra='forbid'):
    revision: str
    model: Annotated[str, AfterValidator(model_id)]
    action: Literal['load', 'unload']


class TranscriptionView(TranscriptionEdit, TranscriptionLoadStatus):
    requires_key: bool
    presets: list[str]
    checkpoints: list[str]
    vosk_models: list[str]
    engine_models: dict[str, list[str]]


def install_transcription_configuration(app, configuration, authorize):
    path = '/api/v1/compute/configuration/stt'
    registry = app.state.transcription.registry
    engine = registry.files

    async def snapshot():
        sources = await run_in_threadpool(engine.available)
        settings = app.state.settings
        return TranscriptionView(
            revision=configuration.revision, models=settings.stt, **sources, **registry.status(),
            requires_key=bool(settings.susi_api_key.get_secret_value()),
        )

    async def available_ids():
        sources = await run_in_threadpool(engine.available)
        ids = set(sources['presets'] + sources['checkpoints'] + sources['vosk_models'])
        for group in sources['engine_models'].values():
            ids.update(group)
        return ids | registry.models.keys()

    @app.get(path, tags=['Configuration'], operation_id='compute__stt_configuration')
    async def current(response: Response) -> TranscriptionView:
        """Read the saved selection, live model loading progress, last load errors and available weights."""
        response.headers['Cache-Control'] = 'no-store'
        return await snapshot()

    @app.put(path, tags=['Configuration'], operation_id='compute__save_stt_configuration',
             responses=problem_responses(401, 403, 409, 422, 500, 503, 504), openapi_extra={'security': [{}]})
    async def replace(edit: TranscriptionEdit, response: Response, authorized=Depends(authorize)) -> TranscriptionView:
        """Load the given models and unload omitted models. Failed loads preserve the previous catalogue. Send the revision from GET and the SUSI Bearer key
        when configured. Browser writes must be same-origin. A stale revision or external config edit returns 409."""
        configuration.check_revision(edit.revision)
        if set(edit.models.root) - await available_ids():
            raise ServiceError(422, 'missing_checkpoint', 'Install the selected checkpoint before saving.')
        await registry.replace(edit.models.root, lambda: configuration.save_local(edit.revision, app, 'stt', edit.models))
        response.headers['Cache-Control'] = 'no-store'
        return await snapshot()

    @app.patch(path, tags=['Configuration'], operation_id='compute__change_stt_model',
               responses=problem_responses(401, 403, 409, 422, 500, 503, 504), openapi_extra={'security': [{}]})
    async def change(edit: TranscriptionAction, response: Response, authorized=Depends(authorize)) -> TranscriptionView:
        """Load or unload one model and persist its startup selection. Other models retain their state.
        Use the revision from GET and the same authorization as PUT. An active model change or restore,
        a stale revision or an external configuration edit returns 409. A failed load preserves the selection."""
        configuration.check_revision(edit.revision)
        load = edit.action == 'load'

        def persist():
            saved = list(app.state.settings.stt.root)
            if load and edit.model not in saved:
                saved.append(edit.model)
            if not load and edit.model in saved:
                saved.remove(edit.model)
            configuration.save_local(edit.revision, app, 'stt', TranscriptionModels(saved))

        if load and edit.model not in await available_ids():
            raise ServiceError(422, 'missing_checkpoint', 'Install the selected model before loading it.')
        await registry.change_one(edit.model, load, persist)
        response.headers['Cache-Control'] = 'no-store'
        return await snapshot()

    @app.put(path + '/vosk/{filename}', tags=['Configuration'], operation_id='compute__install_vosk',
             status_code=201, responses=problem_responses(400, 401, 403, 409, 413, 422, 500),
             openapi_extra={'security': [{}], 'requestBody': {'required': True, 'content': {
                 'application/zip': {'schema': {'type': 'string', 'format': 'binary'}}}}})
    async def upload_vosk(filename: str, request: Request, authorized=Depends(authorize)) -> dict[str, str]:
        """Install one Vosk model ZIP under vosk/<filename>. Supply its directory name without the .zip extension.
        Upload and unpacked weights must each fit within 4 GiB. Maximum 20,000 entries. The model becomes
        selectable after installation. Duplicate names return 409. Same authorization as configuration edits."""
        if not VOSK_NAME.fullmatch('vosk/' + filename):
            raise ServiceError(422, 'invalid_filename', 'Choose a simple model directory name.')
        directory = engine.vosk_directory
        target = directory / filename
        if not engine.private_directory(directory):
            raise ServiceError(409, 'checkpoint_directory', 'Use a private Vosk directory outside the public file service.')
        directory.mkdir(mode=0o700, exist_ok=True)
        if target.exists() or target.is_symlink():
            raise ServiceError(409, 'checkpoint_exists', 'This model directory already exists.')
        with NamedTemporaryFile(dir=directory) as temp:
            await receive_weights(request, temp)
            await run_in_threadpool(install_vosk, temp, target, MAX_CHECKPOINT_BYTES)
        return {'model': 'vosk/' + filename}

    @app.put(path + '/checkpoints/{filename}', tags=['Configuration'], operation_id='compute__install_checkpoint',
             status_code=201, responses=problem_responses(400, 401, 403, 409, 413, 422, 500),
             openapi_extra={'security': [{}], 'requestBody': {'required': True, 'content': {
                 'application/octet-stream': {'schema': {'type': 'string', 'format': 'binary'}}}}})
    async def install_checkpoint(filename: str, request: Request, authorized=Depends(authorize)) -> dict[str, str]:
        """Install a Whisper .pt checkpoint up to 4 GiB. Upload raw bytes using a new filename.
        The model becomes selectable after upload and is served after loading from the configuration page. Requires the same
        authorization as configuration edits. An existing filename returns 409."""
        if not CHECKPOINT_NAME.fullmatch(filename):
            raise ServiceError(422, 'invalid_filename', 'Use a .pt filename containing letters, digits, dots, underscores or hyphens.')
        if not engine.private_directory():
            raise ServiceError(409, 'checkpoint_directory', 'Place the checkpoint directory outside the public file service.')
        directory = engine.directory
        directory.mkdir(mode=0o700, exist_ok=True)
        target = directory / filename
        if target.exists():
            raise ServiceError(409, 'checkpoint_exists', 'A checkpoint with that filename already exists.')
        with NamedTemporaryFile(dir=directory) as temp:
            await receive_weights(request, temp)
            await run_in_threadpool(os.fsync, temp.fileno())
            try:
                os.link(temp.name, target)
            except FileExistsError:
                raise ServiceError(409, 'checkpoint_exists', 'A checkpoint with that filename already exists.') from None
        return {'filename': filename}


async def receive_weights(request, temp):
    size = 0
    async for chunk in request.stream():
        size += len(chunk)
        if size > MAX_CHECKPOINT_BYTES:
            raise ServiceError(413, 'checkpoint_too_large', 'The model exceeds 4 GiB.')
        await run_in_threadpool(temp.write, chunk)
    if not size:
        raise ServiceError(400, 'empty_checkpoint', 'Choose a non-empty model file.')
    temp.flush()
