"""Process-local model load, request counts and routing for chat and speech services."""

import asyncio
import hashlib
import math
from datetime import UTC, datetime

from .config import speech_model_key


def endpoint_id(endpoint):
    return 'ep-' + hashlib.sha256(endpoint.url.encode()).hexdigest()[:16]


class RoutingActivity:
    """Keep reservation and dispatch history across live configuration changes."""

    def __init__(self):
        self.active = {}
        self.calls = {}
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
        self.last_selected = {}
        self.audio_active = {'stt': {}, 'tts': {}}
        self.audio_last = {'stt': {}, 'tts': {}}
        self.selections = 0

    def configure(self, settings):
        self.settings = settings
        pools = (self.endpoints, settings.audio_endpoints('stt'), settings.audio_endpoints('tts'))
        self.ollama_urls = {e.url for pool in pools for e in pool if e.provider == 'ollama'}
        if settings.tts is None:
            self.ollama_urls.update(e.url for e in settings.audio_endpoints('tts'))

    def snapshot(self):
        configured = {endpoint.url: endpoint for endpoint in self.endpoints}
        for service in ('stt', 'tts'):
            for endpoint in self.settings.audio_endpoints(service):
                configured.setdefault(endpoint.url, endpoint)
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

    def model_load(self, endpoint, model):
        active = self.active.get(endpoint.url, {})
        return sum(active.get(key, {}).get('count', 0) for key in self.model_keys(endpoint.url, model))

    def reserve(self, endpoint, model, service=None):
        """Calibration occupies capacity. Only client assignments increment routed totals."""
        if service is not None:
            calls = self.activity.calls.setdefault((endpoint.url, model.casefold()), {'model': model, 'count': 0})
            calls['count'] += 1
            calls['last_routed_at'] = datetime.now(UTC)
        service_counts = self.audio_active[service].setdefault(endpoint.url, {}) if service in self.audio_active else None
        return Connection(self.active.setdefault(endpoint.url, {}), model, service_counts,
                          calibration=service is None, changed=self.activity.changed)

    def measurement(self, endpoint, model):
        records = self.measurements.get(endpoint_id(endpoint), {})
        if model in records:
            return records[model]
        key = endpoint.model_key(model)
        return next((value for name, value in records.items() if endpoint.model_key(name) == key), {})

    def speech_expected(self, endpoint, model, voice):
        record = self.measurement(endpoint, model)
        metrics = record.get('metrics') or {}
        if record.get('task') != 'speech' or record.get('voice') != voice:
            metrics = {}
        return {name: (value if type(value := metrics.get(name)) in (int, float)
                      and math.isfinite(value) and value >= 0 else None)
                for name in ('ttfa_seconds', 'real_time_factor')}

    def audio_key(self, service, endpoint, model):
        name = speech_model_key(model) if service == 'tts' and self.settings.tts is None else endpoint.model_key(model)
        return endpoint.url, name

    def select_audio(self, service, candidates):
        """Rotate equally loaded model/endpoint pairs. Rank and measured speed break initial ties."""
        def key(item):
            endpoint, model, ranking, voice = item
            speed = ()
            if service == 'tts':
                metrics = self.speech_expected(endpoint, model, voice)
                rtf, ttfa = metrics['real_time_factor'], metrics['ttfa_seconds']
                speed = (rtf is None, rtf or 0, ttfa is None, ttfa or 0)
            last_used = self.audio_last[service].get(self.audio_key(service, endpoint, model), 0)
            return (self.model_load(endpoint, model), self.count(endpoint), last_used, -ranking, *speed)
        if not candidates:
            return None
        endpoint, model, _, voice = min(candidates, key=key)
        self.selections += 1
        self.audio_last[service][self.audio_key(service, endpoint, model)] = self.selections
        return endpoint, model, voice, self.reserve(endpoint, model, service)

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

    def _speed(self, endpoint, model):
        metrics = self.expected(endpoint, model)
        rate, ttft = metrics['tokens_per_second'], metrics['ttft_seconds']
        return (rate is None, -rate if rate is not None else 0,
                ttft is None, ttft if ttft is not None else 0)

    def select(self, group, inventories):
        """Select and reserve without awaiting, so concurrent requests see the reservation."""
        candidates = []
        configured_models = self.settings.chat_models(group)
        for endpoint_index, (endpoint, inventory) in enumerate(zip(self.endpoints, inventories)):
            advertised = {endpoint.model_key(name): name for name in reversed(inventory)}
            models = [(index, model, advertised[endpoint.model_key(model.name)])
                      for index, model in enumerate(configured_models)
                      if (model.endpoints is None or endpoint.url in model.endpoints)
                      and endpoint.model_key(model.name) in advertised]
            load = self.count(endpoint)
            for model_index, configured, model in models:
                key = (self.model_load(endpoint, model), load, -configured.ranking if group == 'smart' else 0,
                       *self._speed(endpoint, model), model_index, self.last_selected.get(endpoint.url, 0), endpoint_index)
                candidates.append((key, endpoint, model))
        if not candidates:
            return None
        _, endpoint, model = min(candidates, key=lambda item: item[0])
        self.selections += 1
        self.last_selected[endpoint.url] = self.selections
        return endpoint, model, self.reserve(endpoint, model, 'chat')


async def audio_target(chat, settings, routing, service, routes, *, voice=None, realtime=False, verify_voice=None):
    legacy = service == 'tts' and settings.tts is None

    async def candidates(endpoint):
        allowed = [route for route in routes if route.endpoints is None or endpoint.url in route.endpoints]
        if not allowed:
            return []
        key = speech_model_key if legacy else endpoint.model_key
        names = {key(name): name for name in await chat.models(endpoint)}
        found = []
        for route in allowed:
            model = names.get(key(route.name))
            if model is None:
                continue
            selected_voice = None
            if service == 'tts':
                selected_voice = voice or route.voice
                if realtime:
                    selected_voice = route.realtime_voices.get(voice, route.voice if voice == 'marin' else voice)
                if (legacy or endpoint.provider == 'ollama') and not await verify_voice(endpoint, model, selected_voice):
                    continue
            found.append((endpoint, model, route.ranking, selected_voice))
        return found

    choices = await asyncio.gather(*(candidates(e) for e in settings.audio_endpoints(service)))
    return routing.select_audio(service, [item for endpoint in choices for item in endpoint])
