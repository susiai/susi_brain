"""Live, read-only provider inventory and Ollama residency for the models dashboard."""

import asyncio
from datetime import UTC, datetime
from typing import Literal

from fastapi import Response
from fastapi.responses import StreamingResponse
from pydantic import AliasChoices, BaseModel, Field

from .shared.http.errors import ServiceError
from .shared.http.responses import problem_responses
from .performance import ChatPerformance, MovingAverage
from .routing import endpoint_id
from .readiness import ServiceReadiness, chat_readiness, service_state, transcription_readiness
from .tts.readiness import synthesis_readiness
from .stt.models import TranscriptionLoadStatus


class ResidentModel(BaseModel):
    name: str = Field(min_length=1, validation_alias=AliasChoices('name', 'model'))
    size: int | None = Field(default=None, ge=0)
    size_vram: int | None = Field(default=None, ge=0)
    expires_at: str | None = None


class EndpointStatus(BaseModel):
    id: str
    url: str
    provider: Literal['openai', 'ollama']
    status: Literal['online', 'partial', 'unavailable']
    inventory: list[str] | None
    resident: list[ResidentModel] | None
    version: str | None
    errors: dict[str, str]


class FleetStatus(BaseModel):
    readiness: ServiceReadiness
    checked_at: datetime
    endpoints: list[EndpointStatus]


class TranscriptionStatus(TranscriptionLoadStatus):
    readiness: ServiceReadiness
    checked_at: datetime
    models: list[str]
    busy: bool
    admitted: int = Field(description="Uploads, queued jobs and active transcriptions sharing the service capacity.")
    capacity: int = Field(description="Maximum admitted requests across both transcription routes.")


class SynthesisStatus(BaseModel):
    readiness: ServiceReadiness
    checked_at: datetime
    enabled: bool
    default_voice: str
    voices: list[str]
    default_model: str
    pocket_enabled: bool
    piper_models: dict[str, int]
    chatterbox_enabled: bool
    chatterbox_loaded: bool
    chatterbox_language: str
    chatterbox_voice: str
    loaded_piper: str | None
    loaded_language: str | None
    busy: bool


class ProviderPerformance(ChatPerformance):
    endpoint: str
    groups: list[str]
    active_requests: int


class PerformanceSnapshot(BaseModel):
    checked_at: datetime
    chat: list[ProviderPerformance]
    stt: dict[str, MovingAverage]
    tts: dict[str, MovingAverage]


class ModelCategory(BaseModel):
    service: Literal['chat', 'stt', 'tts']
    selector: str
    ranking: float


class ConfiguredModelStatus(BaseModel):
    model: str
    endpoint: str | None
    categories: list[ModelCategory] = Field(default_factory=list)
    active_requests: int = 0
    calibration_requests: int = 0
    routed_requests: int = 0
    last_routed_at: datetime | None = None
    endpoint_active_requests: int | None
    ttft_seconds: float | None = None
    tokens_per_second: float | None = None


class ModelOverview(BaseModel):
    checked_at: datetime
    models: list[ConfiguredModelStatus]
    other_activity: list[ConfiguredModelStatus]


def model_overview(routing):
    settings = routing.settings
    rows = {}
    endpoint_load = {url: sum(entry['count'] for entry in models.values()) for url, models in routing.active.items()}

    def row_for(url, name):
        key = (url, routing.model_keys(url, name)[0])
        if key not in rows:
            rows[key] = ConfiguredModelStatus(model=name, endpoint=url,
                endpoint_active_requests=endpoint_load.get(url, 0) if url else None)
        return rows[key]

    def add(model, endpoints, service, selector):
        targets = [e for e in endpoints if model.allows_endpoint(e)]
        for endpoint in targets or [None]:
            url = endpoint.url if endpoint else None
            row = row_for(url, model.name)
            if endpoint and service == 'chat':
                metrics = routing.expected(endpoint, model.name)
                row.ttft_seconds = metrics['ttft_seconds']
                row.tokens_per_second = metrics['tokens_per_second']
            category = ModelCategory(service=service, selector=selector, ranking=model.ranking)
            if category not in row.categories:
                row.categories.append(category)

    for group in ('smart', 'small'):
        for model in settings.chat_models(group):
            add(model, routing.endpoints, 'chat', group)
    for (url, _), calls in routing.activity.calls.items():
        row = row_for(url, calls['model'])
        row.routed_requests += calls['count']
        if row.last_routed_at is None or calls['last_routed_at'] > row.last_routed_at:
            row.last_routed_at = calls['last_routed_at']
    for url, models in routing.active.items():
        for entry in models.values():
            row = row_for(url, entry['model'])
            row.active_requests += entry['count']
            row.calibration_requests += entry['calibration']
    return ModelOverview(checked_at=datetime.now(UTC), models=[row for row in rows.values() if row.categories],
                         other_activity=[row for row in rows.values() if not row.categories])


async def model_events(chat):
    """Coalesce bursts without queuing stale frames for slow subscribers."""
    changed = asyncio.Event()
    listeners = chat.routing.activity.listeners
    listeners.add(changed)
    # A browser renews the stream automatically. Bound its lifetime so an open tab
    # cannot hold an ASGI worker in graceful shutdown indefinitely.
    clock = asyncio.get_running_loop().time
    deadline = clock() + 60
    try:
        while clock() < deadline:
            changed.clear()
            yield 'retry: 250\ndata: ' + model_overview(chat.routing).model_dump_json() + '\n\n'
            await asyncio.sleep(.25)
            try:
                await asyncio.wait_for(changed.wait(), timeout=min(15, deadline - clock()))
            except TimeoutError:
                pass  # Send a fresh snapshot even when the fleet is idle.
    finally:
        listeners.discard(changed)


async def probe_endpoint(chat, endpoint):
    async def inventory():
        return await chat.discover_models(endpoint)

    async def native(path):
        return await chat.read_metadata(endpoint, endpoint.url.removesuffix('/v1') + '/api/' + path)

    async def resident():
        payload = await native('ps')
        if not isinstance(payload, dict) or not isinstance(payload.get('models'), list):
            raise ValueError()
        return [ResidentModel.model_validate(row) for row in payload['models']]

    async def version():
        payload = await native('version')
        if not isinstance(payload, dict) or not isinstance(payload.get('version'), str) or not payload['version']:
            raise ValueError()
        return payload['version']

    errors = {}

    async def probe(name, read):
        try:
            return await read()
        except ServiceError as exc:
            errors[name] = exc.code
        except ValueError:
            errors[name] = 'invalid_metadata'
        return None

    names, loaded, release = None, None, None
    if endpoint.provider == 'ollama':
        names, loaded, release = await asyncio.gather(probe('inventory', inventory), probe('resident', resident),
                                                    probe('version', version))
    else:
        names = await probe('inventory', inventory)
    status = 'online'
    if errors:
        status = 'partial' if any(value is not None for value in (names, loaded, release)) else 'unavailable'
    return EndpointStatus(id=endpoint_id(endpoint), url=endpoint.url, provider=endpoint.provider,
                          status=status, inventory=names, resident=loaded, version=release, errors=errors)


def install_fleet_monitor(app, chat):
    @app.get('/api/v1/compute/monitoring/performance', operation_id='compute__inference_performance', tags=['Monitoring'])
    async def performance(response: Response) -> PerformanceSnapshot:
        """Read process-local measurements from successful provider and speech worker executions.
        Each metric starts with its first sample and gives each later sample a weight of 10%.
        Chat throughput uses reported output tokens divided by provider response time. TTFT uses the first
        streamed output delta. Missing or backpressured timings are omitted from the corresponding average.
        Groups are configured assignments. Dispatch also checks live model inventories and reservations.
        STT and TTS report audio seconds per processing second for each configured model. Null means
        no measurement. Each metric includes its sample count and last update. Reading starts no inference."""
        routing = chat.routing
        rows = []
        for endpoint in routing.endpoints:
            groups = [group for group in ('small', 'smart')
                      if any(m.allows_endpoint(endpoint) for m in routing.settings.chat_models(group))]
            profile = routing.activity.performance.get(endpoint.url) or ChatPerformance()
            rows.append(ProviderPerformance(endpoint=endpoint.url, groups=groups,
                                           active_requests=routing.count(endpoint), **profile.model_dump()))
        settings = app.state.settings
        response.headers['Cache-Control'] = 'no-store'
        return PerformanceSnapshot(checked_at=datetime.now(UTC), chat=rows,
            stt={model: app.state.transcription.performance.get(model, MovingAverage()) for model in settings.stt.root},
            tts={model: app.state.speech.performance.get(model, MovingAverage())
                 for model in settings.tts.model_ids() if settings.tts.enabled})

    @app.get('/api/v1/compute/monitoring/models', operation_id='compute__model_overview', tags=['Monitoring'])
    async def configured_models(response: Response) -> ModelOverview:
        """List configured chat models by endpoint with their routing selectors
        and rankings. Unassigned routes have a null endpoint. Categories sharing a model at the same endpoint
        share one row and its counters. Active requests include calibration_requests. Routed requests count client
        assignments, including failed or cancelled calls after selection, since this process started.
        Counts are local to this worker and survive live configuration edits. Client assignments require a free endpoint and prefer the fastest eligible provider. Optional chat TTFT (seconds) and
        tokens per second come from calibration. last_routed_at is the latest client assignment time in UTC,
        or null before the first call. other_activity lists additional model/endpoint pairs with a past
        dispatch or a current reservation, including removed routes. Reading this snapshot does not probe providers."""
        response.headers['Cache-Control'] = 'no-store'
        return model_overview(chat.routing)

    @app.get('/api/v1/compute/monitoring/models/events', operation_id='compute__model_overview_events',
             tags=['Monitoring'], response_class=StreamingResponse, responses={200: {
                 'description': 'Server-sent events containing complete ModelOverview snapshots.',
                 'content': {'text/event-stream': {'schema': {'type': 'string'}}}}})
    async def live_models():
        """Stream a process-local ModelOverview JSON object in each SSE data event. A connection or
        reconnection starts with the current snapshot. Reservations, releases and route edits trigger
        updates, coalesced during bursts to at most four per second. An idle connection receives a
        fresh snapshot about every 15 seconds. The stream renews after one minute with a 250 ms reconnect
        delay. Dispatch counts include calls completed between frames.
        The stream reads routing state in memory and makes no provider calls."""
        return StreamingResponse(model_events(chat), media_type='text/event-stream',
            headers={'Cache-Control': 'no-store, no-transform', 'X-Accel-Buffering': 'no'})

    async def fleet_status():
        routing = chat.routing
        if chat.client is None:
            raise ServiceError(503, 'not_ready', 'The provider transport has not started.')
        snapshots = await asyncio.gather(*(probe_endpoint(chat, endpoint) for endpoint in routing.endpoints))
        return FleetStatus(checked_at=datetime.now(UTC), endpoints=snapshots, readiness=chat_readiness(routing, snapshots))

    @app.get('/api/v1/compute/health/ready/{service}', operation_id='compute__service_readiness', tags=['Monitoring'],
             responses={**problem_responses(404), 503: {'model': ServiceReadiness, 'description': 'The configured service is not fully ready.'}})
    async def service_ready(service: Literal['chat', 'stt', 'tts'], response: Response, model: str | None = None) -> ServiceReadiness:
        """Check model readiness independently of process health. HTTP 200 means all configured selectors
        (chat) or models (STT and TTS) are ready. Other states return 503 with the same diagnostic report.
        Use model to check one exact model ID or routing alias independently. Unknown IDs return 404.
        Chat reads provider metadata. Audio checks inspect local state. No inference or download starts here."""
        if service == 'chat':
            report = (await fleet_status()).readiness if chat.client is not None else chat_readiness(chat.routing, [])
        elif service == 'stt':
            report = transcription_readiness(app.state.transcription.registry, app.state.settings.stt.root)
        else:
            report = synthesis_readiness(app.state.speech)
        if model is not None:
            if model in report.selectors:
                rows = [row for row in report.models if model in row.aliases]
                status = report.selectors[model]
            else:
                rows = [row for row in report.models if row.id == model]
                if not rows:
                    raise ServiceError(404, 'model_not_found', 'No model with this ID is configured for this service.')
                status = service_state(row.status for row in rows)
            report = report.model_copy(update={'models': rows, 'status': status,
                                               'selectors': {model: status} if model in report.selectors else {}})
        response.status_code = 200 if report.status == 'ready' else 503
        response.headers['Cache-Control'] = 'no-store'
        return report

    @app.get('/api/v1/compute/monitoring/endpoints', operation_id='compute__endpoint_status',
             tags=['Monitoring'], responses=problem_responses(503))
    async def endpoints(response: Response) -> FleetStatus:
        """Probe the active configuration concurrently. All providers use the same authenticated /models
        inventory as chat routing. Ollama also reports resident models, RAM/VRAM allocation, expiry and
        server version from /api/ps and /api/version. Null means unavailable or unsupported.
        Each metadata read uses the configured discovery deadline and 1 MiB limit. No inference is started."""
        response.headers['Cache-Control'] = 'no-store'
        return await fleet_status()

    @app.get('/api/v1/compute/monitoring/stt', operation_id='compute__stt_status', tags=['Monitoring'])
    async def transcription_status(response: Response) -> TranscriptionStatus:
        """Read configured and resident transcription models, load failures and worker activity."""
        service = app.state.transcription
        registry = service.registry
        response.headers['Cache-Control'] = 'no-store'
        return TranscriptionStatus(checked_at=datetime.now(UTC), models=app.state.settings.stt.root,
                             readiness=transcription_readiness(registry, app.state.settings.stt.root), **registry.status(), busy=service.lock.locked(),
                             admitted=service.admitted, capacity=1 + service.settings.transcription_max_waiting)

    @app.get('/api/v1/compute/monitoring/tts', operation_id='compute__tts_status', tags=['Monitoring'])
    async def synthesis_status(response: Response) -> SynthesisStatus:
        """Read local synthesis configuration, resident synthesis models and worker activity."""
        config = app.state.settings.tts
        speech = app.state.speech
        response.headers['Cache-Control'] = 'no-store'
        return SynthesisStatus(readiness=synthesis_readiness(speech), checked_at=datetime.now(UTC), **config.model_dump(), loaded_language=speech.pocket_worker.resident,
                               loaded_piper=speech.piper_worker.resident, chatterbox_loaded=speech.chatterbox_worker.resident is not None,
                               busy=any(worker.lock.locked() for worker in (speech.pocket_worker, speech.piper_worker, speech.chatterbox_worker)))
