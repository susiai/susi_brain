"""Edit the active chat fleet and publish its settings to the project configuration."""

import fcntl
import json
import os
from hmac import compare_digest
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import Generic, Literal
from uuid import uuid4

from fastapi import Depends, Request, Response
from pydantic import BaseModel, ConfigDict, Field, SecretStr, ValidationError

from .shared.config.settings import CONFIG_LIMIT, read_config
from .shared.http.errors import ServiceError
from .shared.http.responses import problem_responses
from .config import AudioModel, AudioRoute, ChatEndpoint, ChatModel, ChatRankings, ComputeSettings, SynthesisModel
from .shared.http.auth import bearer_header
from .routing import ChatRouting, endpoint_id


class EndpointAddress(BaseModel):
    model_config = ConfigDict(extra='forbid', hide_input_in_errors=True)
    url: str = Field(min_length=1, max_length=2048)
    provider: Literal['ollama', 'openai']


class EndpointEdit(EndpointAddress):
    api_key: SecretStr | None = Field(default=None, max_length=4096,
        description='Omit to retain the key at this URL. An empty string clears it.')


class EndpointView(EndpointAddress):
    key_configured: bool


class FleetRoutes(BaseModel):
    model_config = ConfigDict(extra='forbid')
    revision: str
    smart: list[ChatModel] = Field(max_length=128)
    small: list[ChatModel] = Field(max_length=128)


class FleetEdit(FleetRoutes):
    endpoints: list[EndpointEdit] = Field(max_length=32)
    rankings: ChatRankings | None = Field(default=None, description='Complete set of explicit chat rankings by model name, including unused models. Omit to use route-level ranking edits.')


class FleetView(FleetRoutes):
    endpoints: list[EndpointView]
    requires_key: bool
    rankings: ChatRankings


class AudioFleetEdit(BaseModel, Generic[AudioRoute]):
    model_config = ConfigDict(extra='forbid')
    revision: str
    endpoints: list[EndpointEdit] = Field(max_length=32)
    models: list[AudioRoute] = Field(max_length=128)


class AudioFleetView(BaseModel, Generic[AudioRoute]):
    revision: str
    endpoints: list[EndpointView]
    models: list[AudioRoute]
    requires_key: bool
    legacy: bool


class FleetConfiguration:
    def __init__(self, path, calibration):
        self.path, self.calibration = Path(path), calibration
        self.document = read_config(path) if self.path.exists() else {}
        self.revision = str(uuid4())

    def snapshot(self, service='chat'):
        chat = self.calibration.chat
        if service != 'chat':
            settings = chat.settings
            legacy = getattr(settings, service) is None
            return dict(revision=self.revision, models=settings.audio_models(service), legacy=legacy,
                requires_key=bool(settings.susi_api_key.get_secret_value()),
                endpoints=[EndpointView(url=e.url, provider='ollama' if legacy else e.provider,
                                        key_configured=bool(e.authorization_headers()))
                           for e in settings.audio_endpoints(service)])
        return FleetView(revision=self.revision, smart=chat.settings.chat_models('smart'),
            small=chat.settings.chat_models('small'), rankings=chat.settings.rankings,
            requires_key=bool(chat.settings.susi_api_key.get_secret_value()),
            endpoints=[EndpointView(url=e.url, provider=e.provider, key_configured=bool(e.authorization_headers()))
                       for e in chat.endpoints])

    def write(self, changes):
        """Compare and atomically replace under a directory lock, without a second config file."""
        directory = os.open(self.path.parent, os.O_RDONLY)
        try:
            fcntl.flock(directory, fcntl.LOCK_EX | fcntl.LOCK_NB)
            document = read_config(self.path) if self.path.exists() else {}
            if document != self.document:
                raise ServiceError(409, 'file_changed', 'config.json changed on disk. Restart Compute to load the edits.')
            document.setdefault('compute', {}).update(changes)
            content = (json.dumps(document, indent=2, ensure_ascii=False) + '\n').encode()
            if len(content) > CONFIG_LIMIT:
                raise ServiceError(422, 'configuration_too_large', 'The configuration exceeds 64 KiB.')
            with NamedTemporaryFile(dir=self.path.parent, prefix='.config-', delete=False) as temp:
                try:
                    temp.write(content)
                    temp.flush()
                    os.fsync(temp.fileno())
                    os.replace(temp.name, self.path)
                finally:
                    Path(temp.name).unlink(missing_ok=True)
            self.document = document
        finally:
            os.close(directory)

    def save(self, edit, app, service='chat'):
        if edit.revision != self.revision:
            raise ServiceError(409, 'revision_conflict', 'Another edit was saved. Reload the configuration before editing again.')
        calibration = self.calibration
        if service == 'chat' and calibration.task and not calibration.task.done():
            raise ServiceError(409, 'calibration_running', 'Finish or cancel the active calibration before changing its targets.')
        chat = calibration.chat
        if self.path.resolve().is_relative_to(chat.settings.data_path.resolve()):
            raise ServiceError(409, 'public_config_path', 'Choose a public data directory that does not contain config.json.')
        targets = chat.endpoints if service == 'chat' else chat.settings.audio_endpoints(service)
        previous = {endpoint.url: endpoint for endpoint in targets}
        endpoints = []
        canonical = {}
        try:
            for entry in edit.endpoints:
                endpoint = ChatEndpoint(url=entry.url, provider=entry.provider)
                canonical[ChatEndpoint.normalize_url(entry.url)] = endpoint.url
                data = endpoint.model_dump(exclude_none=True)
                original = previous.get(endpoint.url)
                if entry.api_key is not None:
                    if entry.api_key.get_secret_value():
                        data['api_key'] = entry.api_key.get_secret_value()
                elif original and original.api_key_env:
                    data['api_key_env'] = original.api_key_env
                elif original and original.api_key.get_secret_value():
                    data['api_key'] = original.api_key.get_secret_value()
                endpoints.append(data)
            changes = {'endpoints': endpoints}
            if service == 'chat':
                if edit.rankings is None:
                    legacy = {model.name.lower(): model.ranking for model in (*edit.small, *edit.smart)
                              if 'ranking' in model.model_fields_set
                              and chat.settings.rankings.get(model.name.lower()) != model.ranking}
                    changes['rankings'] = {**chat.settings.rankings, **legacy}
                else:
                    changes['rankings'] = edit.rankings
            for group in (('smart', 'small') if service == 'chat' else ('models',)):
                changes[group] = []
                for model in getattr(edit, group):
                    record = model.model_dump(exclude_none=True)
                    if service == 'chat':
                        record.pop('ranking')
                    if model.endpoints is not None:
                        record['endpoints'] = [canonical.get(url, url) for url in model.endpoints]
                    changes[group].append(record)
            if service != 'chat':
                changes = {service: changes}
            # Retain omission of optional routes across unrelated saves, including legacy speech.
            previous_fields = {key: getattr(chat.settings, key) for key in chat.settings.model_fields_set}
            settings = ComputeSettings(**{**previous_fields, **changes})
        except ValidationError as exc:
            # Report only the validator's diagnostic, never the submitted values or credentials.
            raise ServiceError(422, 'invalid_configuration', exc.errors(include_input=False, include_url=False)[0]['msg']) from None

        try:
            self.write(changes)
        except BlockingIOError:
            raise ServiceError(409, 'configuration_busy', 'Another process is saving the configuration. Try again.') from None
        except (OSError, ValueError):
            raise ServiceError(500, 'config_write_failed', 'Could not read or write config.json in the project directory.') from None

        if service == 'chat':
            # In-flight requests retain their generation and share outstanding reservations.
            routing = ChatRouting(settings, settings.chat_endpoints, activity=chat.routing.activity)
            routing.audio_last = chat.routing.audio_last
            routing.selections = chat.routing.selections
            routing.audio_active = chat.routing.audio_active
            calibration.endpoints = {endpoint_id(endpoint): endpoint for endpoint in routing.endpoints}
            routing.measurements = {key: records for key, records in calibration.results.items() if key in calibration.endpoints}
            calibration.results = routing.measurements
            calibration.run = None
            calibration.speech.routing = chat.routing = routing
            chat.endpoints = routing.endpoints
        else:
            chat.routing.configure(settings)
        app.state.settings = calibration.settings = calibration.speech.settings = chat.settings = settings
        urls = {e.url for pool in (chat.endpoints, settings.audio_endpoints('stt'), settings.audio_endpoints('tts')) for e in pool}
        for counters in [chat.routing.active, *chat.routing.audio_active.values()]:
            for url in list(counters):
                if url not in urls and not counters[url]:
                    del counters[url]
        for kind, history in chat.routing.audio_last.items():
            allowed = {chat.routing.audio_key(kind, e, m.name) for e in settings.audio_endpoints(kind)
                       for m in settings.active_audio_models(kind) if m.endpoints is None or e.url in m.endpoints}
            for pair in history.keys() - allowed:
                del history[pair]
        self.revision = str(uuid4())
        chat.routing.activity.changed()
        return self.snapshot(service)


def install_configuration_routes(app, configuration):
    route = '/api/v1/compute/configuration'

    def authorize(request: Request, authorization: str | None = Depends(bearer_header)):
        key = request.app.state.settings.susi_api_key.get_secret_value()
        if key and not compare_digest((authorization or '').encode(), ('Bearer ' + key).encode()):
            raise ServiceError(401, 'invalid_api_key', 'Provide the configured SUSI API key.')
        origin = request.headers.get('origin')
        if origin and origin != f'{request.url.scheme}://{request.url.netloc}':
            raise ServiceError(403, 'invalid_origin', 'Open the configuration editor on the Compute origin.')

    @app.get(route, operation_id='compute__configuration', tags=['Configuration'])
    async def current(response: Response) -> FleetView:
        """Read endpoints, credential presence, route assignments and optional shared rankings for chat model names.
        With no configured endpoint list, Brain uses local Ollama at http://localhost:11434 (API base /v1).
        An explicitly empty endpoint list disables chat endpoints.
        The rankings map includes unused models. A route without an explicit rank has an effective ranking of zero."""
        response.headers['Cache-Control'] = 'no-store'
        return configuration.snapshot()

    @app.put(route, operation_id='compute__save_configuration', tags=['Configuration'],
             responses=problem_responses(401, 403, 409, 422, 500), openapi_extra={'security': [{}]})
    async def replace(edit: FleetEdit, response: Response,
                      authorized=Depends(authorize)) -> FleetView:
        """Save endpoints and smart/small routes together in root config.json and apply them to new requests.
        Send the revision from GET. The optional rankings map replaces all explicit rankings, independent of
        endpoint assignments. Names are case-insensitive. Omit a name from the map to clear its ranking.
        When the map is omitted, explicit route ranks update the shared rankings. A stale revision, external
        file edit or active calibration returns 409.
        Keys are write-only and retained only at the same normalized API base URL. Requires a Bearer token
        when SUSI_API_KEY is configured. Browser writes must be same-origin. Other file settings are preserved."""
        result = configuration.save(edit, app)
        response.headers['Cache-Control'] = 'no-store'
        return result

    def register_audio(service, model):
        path = route + '/' + service

        @app.get(path, operation_id='compute__' + service + '_configuration', tags=['Configuration'])
        async def audio_configuration(response: Response) -> AudioFleetView[model]:
            """Read this speech service's endpoints, enabled model/endpoint pairs, and rankings.
            Legacy mode shows the existing synthesis targets or the built-in transcription policy.
            On Apple Silicon Macs with no TTS or legacy speech setting, the default synthesis route
            is phonon:de on local Ollama. Reading configuration never downloads the model."""
            response.headers['Cache-Control'] = 'no-store'
            return configuration.snapshot(service)

        @app.put(path, operation_id='compute__save_' + service + '_configuration', tags=['Configuration'],
                 responses=problem_responses(401, 403, 409, 422, 500), openapi_extra={'security': [{}]})
        async def save_audio(edit: AudioFleetEdit[model], response: Response, authorized=Depends(authorize)) -> AudioFleetView[model]:
            """Replace this service's endpoints and model routes in root config.json. Changes apply to
            new requests. Both public model IDs share the service's enabled pool. Omit a route's endpoints for
            all matching endpoints, list specific endpoints to enable them, or use [] to turn the route off.
            Older alias fields are accepted and ignored. Send the current revision. A stale revision or external file edit returns 409.
            Requires the configured SUSI Bearer key when enabled. Audio operation URLs are normalized to API bases. Provider keys are write-only and scoped
            to the service and URL. Other services retain their settings."""
            result = configuration.save(edit, app, service)
            response.headers['Cache-Control'] = 'no-store'
            return result

    register_audio('stt', AudioModel)
    register_audio('tts', SynthesisModel)
