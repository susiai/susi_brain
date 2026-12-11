"""Process-local model load, request counts and routing for chat and speech services."""

import hashlib
import math
from datetime import UTC, datetime

from .config import speech_model_key
from .performance import ChatPerformance
from .shared.http.errors import ServiceError


def endpoint_id(endpoint):
    return 'ep-' + hashlib.sha256(endpoint.url.encode()).hexdigest()[:16]


class RoutingActivity:
    """Keep reservation and dispatch history across live configuration changes."""

    def __init__(self):
        self.active = {}
        self.calls = {}
        self.performance = {}
        self.listeners = set()

    def changed(self):
        for event in self.listeners:
            event.set()


class Connection:
    """Release one reservation exactly once, including when cleanup raises."""

    def __init__(self, models, model, service_models, *, calibration, changed):
        self.counters = (models,) if service_models is None else (models, service_models)
        self.key, self.released = model.casefold(), False
        self.calibration, self.changed = calibration, changed
        for counter in self.counters:
            entry = counter.setdefault(self.key, {'model': model, 'count': 0, 'calibration': 0})
            entry['count'] += 1
            entry['calibration'] += calibration
        changed()

    def release(self):
        if not self.released:
            self.released = True
            for counter in self.counters:
                entry = counter[self.key]
                entry['count'] -= 1
                entry['calibration'] -= self.calibration
                if entry['count'] == 0:
                    del counter[self.key]
            self.changed()


class ChatRouting:
    def __init__(self, settings, endpoints, *, activity=None):
        self.endpoints = endpoints
        self.configure(settings)
        self.activity = activity or RoutingActivity()
        self.active = self.activity.active
        self.measurements = {}
        self.inference_results = {}
        self.last_selected = {}
        self.selections = 0

    def configure(self, settings):
        self.settings = settings
        self.ollama_urls = {e.url for e in self.endpoints if e.provider == 'ollama'}

    def snapshot(self):
        configured = {endpoint.url: endpoint for endpoint in self.endpoints}
        endpoints = [{
            'id': endpoint_id(endpoint), 'url': endpoint.url,
            'active_connections': self.count(endpoint),
            'models': {entry['model']: entry['count'] for entry in self.active.get(endpoint.url, {}).values()},
        } for endpoint in configured.values()]
        return {'storage': 'process-local',
                'active_connections': sum(endpoint['active_connections'] for endpoint in endpoints),
                'endpoints': endpoints}

    def count(self, endpoint):
        return sum(entry['count'] for entry in self.active.get(endpoint.url, {}).values())

    def model_keys(self, url, model):
        """Keep literal provider IDs in counters so in-flight leases survive provider edits."""
        if url in self.ollama_urls:
            key = speech_model_key(model)
            if key.endswith(':latest'):
                return (key, key.removesuffix(':latest'))
        return (model.casefold(),)

    def reserve(self, endpoint, model, service=None):
        """Calibration occupies capacity. Only client assignments increment routed totals."""
        if service is not None:
            calls = self.activity.calls.setdefault((endpoint.url, model.casefold()), {'model': model, 'count': 0})
            calls['count'] += 1
            calls['last_routed_at'] = datetime.now(UTC)
        return Connection(self.active.setdefault(endpoint.url, {}), model, None,
                          calibration=service is None, changed=self.activity.changed)

    def measurement(self, endpoint, model):
        records = self.measurements.get(endpoint_id(endpoint), {})
        if model in records:
            return records[model]
        key = endpoint.model_key(model)
        return next((value for name, value in records.items() if endpoint.model_key(name) == key), {})

    def expected(self, endpoint, model):
        """Copy valid calibration metrics for this exact endpoint/model pair."""
        metrics = self.measurement(endpoint, model).get('metrics') or {}

        def measured(name, *, positive=False):
            value = metrics.get(name)
            return (value if type(value) in (int, float) and math.isfinite(value)
                    and (value > 0 if positive else value >= 0) else None)

        rate = measured('tokens_per_second', positive=True)
        ttft = measured('ttft_seconds')
        return {'tokens_per_second': rate, 'ttft_seconds': ttft}

    def observe(self, endpoint, rate, ttft):
        profile = self.activity.performance.setdefault(endpoint.url, ChatPerformance())
        profile.tokens_per_second.observe(rate)
        profile.ttft_seconds.observe(ttft)
        self.activity.changed()

    def _speed(self, endpoint, metrics):
        rate, ttft = metrics['tokens_per_second'], metrics['ttft_seconds']
        live = self.activity.performance.get(endpoint.url)
        if live:
            if live.tokens_per_second.value is not None:
                rate = live.tokens_per_second.value
            if live.ttft_seconds.value is not None:
                ttft = live.ttft_seconds.value
        return (rate is None, -rate if rate is not None else 0,
                ttft is None, ttft if ttft is not None else 0)

    def select(self, group, inventories):
        """Select and reserve without awaiting, so concurrent requests see the reservation."""
        candidates, untried = [], []
        calibrated = False
        busy = False
        configured_models = self.settings.chat_models(group)
        for endpoint_index, (endpoint, inventory) in enumerate(zip(self.endpoints, inventories)):
            advertised = {endpoint.model_key(name): name for name in reversed(inventory)}
            models = [(index, model, advertised[endpoint.model_key(model.name)])
                      for index, model in enumerate(configured_models)
                      if model.allows_endpoint(endpoint)
                      and endpoint.model_key(model.name) in advertised]
            if models and self.count(endpoint):
                busy = True
                continue
            for model_index, configured, model in models:
                baseline = self.expected(endpoint, model)
                calibrated |= any(value is not None for value in baseline.values())
                key = (*self._speed(endpoint, baseline), -configured.ranking if group == 'smart' else 0,
                       self.last_selected.get(endpoint.url, 0), model_index, endpoint_index)
                candidate = (key, endpoint, model)
                candidates.append(candidate)
                if endpoint.url not in self.last_selected and endpoint.url not in self.activity.performance:
                    untried.append(candidate)
        if not candidates:
            if busy:
                raise ServiceError(503, 'providers_busy', 'All providers for this model group are busy. Retry later.')
            return None
        # Without calibration each free provider gets an initial real request.
        pool = untried if untried and not calibrated else candidates
        _, endpoint, model = min(pool, key=lambda item: item[0])
        self.selections += 1
        self.last_selected[endpoint.url] = self.selections
        return endpoint, model, self.reserve(endpoint, model, 'chat')
