"""Operational readiness of configured inference services, independent of HTTP process health."""

import sys
from shutil import which
from datetime import UTC, datetime
from importlib.util import find_spec
from typing import Literal

from pydantic import BaseModel, Field

ModelState = Literal['disabled', 'unverified', 'loading', 'ready', 'unavailable']
ServiceState = Literal['disabled', 'unverified', 'loading', 'ready', 'unavailable', 'degraded']


def package_present(name):
    if name in sys.modules:
        return sys.modules[name] is not None
    return find_spec(name) is not None


class InferenceResult(BaseModel):
    checked_at: datetime = Field(default_factory=lambda: datetime.now(UTC))
    success: bool
    code: str | None = None
    detail: str | None = None


class ModelReadiness(BaseModel):
    id: str
    status: ModelState
    configured: bool = True
    runtime: Literal['unknown', 'detected', 'missing', 'verified'] = 'unknown'
    files: Literal['unknown', 'present', 'missing'] = 'unknown'
    loaded: bool | None = None
    endpoint: str | None = None
    aliases: list[str] = Field(default_factory=list)
    detail: str
    last_inference: InferenceResult | None = None


class ServiceReadiness(BaseModel):
    service: Literal['chat', 'stt', 'tts']
    status: ServiceState
    models: list[ModelReadiness]
    selectors: dict[str, ServiceState] = Field(default_factory=dict)
    default_model: str | None = None


def service_state(states):
    states = set(states) - {'disabled'}
    if not states:
        return 'disabled'
    if len(states) == 1:
        return states.pop()
    return 'degraded'


def chat_readiness(routing, snapshots):
    """Report each configured target once, using the same eligibility rules as routing."""
    by_url = {snapshot.url: snapshot for snapshot in snapshots}
    advertised, resident = {}, {}
    for endpoint in routing.endpoints:
        snapshot = by_url.get(endpoint.url)
        if snapshot:
            advertised[endpoint.url] = {endpoint.model_key(name) for name in snapshot.inventory or []}
            resident[endpoint.url] = {endpoint.model_key(row.name) for row in snapshot.resident or []}
    rows, selectors = {}, {}
    for group in ('small', 'smart'):
        candidates = set()
        configured = False
        for model in routing.settings.chat_models(group):
            configured = True
            for endpoint in [e for e in routing.endpoints if model.allows_endpoint(e)] or [None]:
                url = endpoint.url if endpoint else None
                key = (url, endpoint.model_key(model.name) if endpoint else model.name)
                if key not in rows:
                    snapshot = by_url.get(url)
                    last = routing.inference_results.get(key)
                    status, loaded = 'unavailable', None
                    detail = 'Provider transport has not started.' if endpoint else 'No eligible provider is configured.'
                    if snapshot is not None:
                        if snapshot.resident is not None:
                            loaded = key[1] in resident[url]
                        if snapshot.inventory is None:
                            detail = 'Provider inventory unavailable: ' + snapshot.errors.get('inventory', 'unknown')
                        elif key[1] not in advertised[url]:
                            detail = 'The provider does not advertise this model.'
                        elif last is None:
                            status, detail = 'unverified', 'Advertised by the provider. Inference has not been verified.'
                        elif last.success:
                            status, detail = 'ready', 'Advertised and previously served a completed chat request.'
                        else:
                            detail = last.detail
                    rows[key] = ModelReadiness(id=model.name, endpoint=url, status=status, detail=detail,
                                               loaded=loaded, last_inference=last)
                if group not in rows[key].aliases:
                    rows[key].aliases.append(group)
                if key[1] in advertised.get(url, ()):
                    candidates.add(rows[key].status)
        selectors[group] = service_state(candidates) if candidates else 'unavailable' if configured else 'disabled'
    return ServiceReadiness(service='chat', status=service_state(selectors.values()),
                            models=list(rows.values()), selectors=selectors)


def transcription_readiness(registry, configured):
    rows = []
    decoder = which('ffmpeg') is not None and package_present('whisper')
    names = dict.fromkeys([*configured, *registry.models, *registry.progress, *registry.errors])
    checkpoints = set(registry.files.checkpoints()) if any('/' not in n and n.endswith('.pt') for n in names) else set()
    vosk = set(registry.files.vosk_models()) if any(n.startswith('vosk/') for n in names) else set()
    resident = registry.loaded
    for model in names:
        loaded = model in resident
        result = registry.inference_results.get(model)
        runtime = 'verified' if loaded else 'unknown'
        if not loaded and '/' not in model and decoder:
            runtime = 'detected'
        files = 'present' if loaded else 'unknown'
        if '/' not in model and model.endswith('.pt'):
            files = 'present' if model in checkpoints else 'missing'
        elif model.startswith('vosk/'):
            files = 'present' if model in vosk else 'missing'
        if not decoder:
            runtime, status, detail = 'missing', 'unavailable', 'The audio decoder requires Whisper and FFmpeg.'
        elif model.startswith('vosk/') and not package_present('vosk'):
            runtime, status, detail = 'missing', 'unavailable', 'The Vosk runtime is missing.'
        elif model in registry.errors:
            status, detail = 'unavailable', registry.errors[model]
        elif model in registry.progress:
            status, detail = 'loading', registry.progress[model]
        elif files == 'missing':
            status, detail = 'unavailable', 'Configured model files are missing.'
        elif result and not result.success:
            status, detail = 'unavailable', result.detail
        elif loaded and result:
            status, detail = 'ready', 'The loaded model completed a transcription.'
        elif loaded:
            status, detail = 'unverified', 'Model loaded. Waiting for the first successful transcription.'
        elif model in registry.models:
            status, detail = 'unavailable', 'Worker stopped. The next transcription will reload this model.'
        else:
            status, detail = 'unverified', 'Waiting for model restoration.'
        rows.append(ModelReadiness(id=model, configured=model in configured, loaded=loaded, files=files,
                                   runtime=runtime, status=status, detail=detail, last_inference=result))
    return ServiceReadiness(service='stt', status=service_state(row.status for row in rows if row.configured), models=rows)
