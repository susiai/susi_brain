# docker build -t susi-compute .
FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    HOME=/home/susi

WORKDIR /app
RUN apt-get update \
    && apt-get install -y --no-install-recommends ca-certificates grep ffmpeg libgomp1 \
    && rm -rf /var/lib/apt/lists/* \
    && groupadd --gid 10001 susi \
    && useradd --uid 10001 --gid 10001 --create-home susi \
    && mkdir -p /app/data /app/logs /home/susi/.cache \
    && chown -R susi:susi /app/data /app/logs /home/susi

COPY src/requirements.txt ./
# Install CPU-only Torch before Whisper, avoiding unnecessary CUDA libraries.
RUN pip install --no-cache-dir torch --index-url https://download.pytorch.org/whl/cpu \
    && pip install --no-cache-dir --prefer-binary -r requirements.txt && pip check
COPY src/ ./susi_brain/
COPY docs/ ./docs/
# Ship Swagger UI locally so interactive documentation also works offline.
RUN python -c "from susi_brain.shared.web.swagger import VENDOR; assert all((VENDOR / name).is_file() for name in ('swagger-ui-bundle.js', 'swagger-ui.css', 'favicon-32x32.png'))"
# Serve the SUSI Builder stylesheet, fonts and branding from the packaged allowlist.
RUN python -c "from susi_brain.shared.web.assets import PUBLIC_ASSETS; assert all(path.is_file() for path, _ in PUBLIC_ASSETS.values())"
RUN python -c "from susi_brain.web import PAGES, STATIC; assert all((STATIC / (page + '.html')).is_file() for page in PAGES); assert all((STATIC / name).is_file() for name in ('navigation.html', 'interface.css', 'compute.js', 'chat.js', 'audio.js', 'tts.js', 'swagger.css'))"
# Request history and histogram aggregation use only the standard library.
RUN python -c "from susi_brain.monitoring import RequestMonitor; m = RequestMonitor(10); r = m.begin({'method': 'GET', 'path': '/api/v1/compute/health/live', 'state': {}}); m.response_started(r, {'status': 200}); m.sent_body(r, {'body': b'ok'}); m.finish(r); assert m.activity()['totals']['finished'] == 1; assert m.histogram()['totals']['requests'] == 1"
# Daily append-only JSONL archives use POSIX file locks and no extra runtime libraries.
RUN python -c "import tempfile; from pathlib import Path; from susi_brain.shared.observability.daily_log import BufferedDailyLog; d = tempfile.TemporaryDirectory(); log = BufferedDailyLog(d.name); log.log('offline build check'); assert not list(Path(d.name).glob('*.jsonl')); log.close(); recovered = BufferedDailyLog(d.name); recovered.start(); assert recovered.search()['entries'][0]['data'] == 'offline build check'; recovered.close(); d.cleanup()"
# Configuration retains Pydantic; HTTP routes use dictionaries and no catalog.
RUN python -c "from susi_brain.config import ComputeSettings; s = ComputeSettings(endpoints=['localhost:11434'], smart=['smart-model'], small=['small-model']); assert s.endpoints == ['localhost:11434'] and s.smart == ['smart-model'] and s.small == ['small-model']"
# Check model-aware reservations and overview counters in the runtime image.
RUN python -c "from susi_brain.config import ComputeSettings; from susi_brain.routing import ChatRouting; from susi_brain.fleet_monitor import model_overview; s = ComputeSettings(endpoints=['localhost:11434'], smart=['second', 'first'], rankings={'FIRST': 90, 'unused': 100}); r = ChatRouting(s, s.chat_endpoints); inventory = [['first', 'second']]; e, model, a = r.select('smart', inventory); assert model == 'first'; _, model, b = r.select('smart', inventory); assert model == 'second' and r.count(e) == 2; a.release(); a.release(); b.release(); assert all(row.routed_requests == 1 and row.active_requests == 0 for row in model_overview(r).models)"
# Endpoint-specific Bearer secrets use existing Pydantic/HTTPX and verified TLS.
RUN python -c "import ssl; from susi_brain.config import ComputeSettings; s = ComputeSettings(endpoints=[{'url': 'https://openrouter.ai/api/v1', 'api_key': 'build-check-key'}]); e = s.chat_endpoints[0]; assert e.url + '/models' == 'https://openrouter.ai/api/v1/models'; assert e.authorization_headers() == {'Authorization': 'Bearer build-check-key'}; assert 'build-check-key' not in s.model_dump_json(); assert ssl.create_default_context().verify_mode == ssl.CERT_REQUIRED"
# Calibration ships its vision fixture and SSE parser without extra runtime libraries.
RUN python -c "from susi_brain.calibration import VISION_IMAGE; from susi_brain.shared.http.sse import SSEDecoder; assert VISION_IMAGE.read_bytes().startswith(b'\\x89PNG'); assert list(SSEDecoder().feed(b'data: [DONE]')) == ['[DONE]']"
# TTS only proxies to Ollama; PCM WAV parsing uses stdlib and loads no synthesis model.
RUN python -c "import io, wave; from susi_brain.tts.wav import wav_header, wav_duration; from susi_brain.config import ComputeSettings; b = io.BytesIO(); w = wave.open(b, 'wb'); w.setnchannels(1); w.setsampwidth(2); w.setframerate(24000); w.writeframes(bytes(480)); w.close(); assert wav_duration(wav_header(b.getvalue()), len(b.getvalue())) == .01; assert ComputeSettings(speech=['phonon']).speech_models[0].voice == 'default'"
# The shared server must also work without importing Compute or ML backends.
RUN python -c "import sys; from susi_brain.shared.config.settings import AppSettings; from susi_brain.shared.http.application import create_scaffold_app; from susi_brain.shared.http.runtime import ApplicationRuntime; app = create_scaffold_app('vault', AppSettings(), ApplicationRuntime([], 2)); assert '/api/v1/vault/health/ready' in app.openapi()['paths']; assert all(name.startswith('susi_brain.shared') for name in sys.modules if name.startswith('susi_brain.')); assert not {'flask', 'psutil', 'torch', 'whisper', 'vosk'} & sys.modules.keys()"
RUN python -c "import sys, websockets; from susi_brain.main import create_compute_app; app = create_compute_app(); assert {'/', '/api/v1/compute/health/ready', '/api/v1/compute/speech', '/v1/realtime/client_secrets', '/api/v1/compute/tts.js', '/api/v1/compute/configuration/stt', '/api/v1/compute/configuration/tts', '/api/v1/compute/monitoring/stt', '/api/v1/compute/monitoring/tts'} <= app.openapi()['paths'].keys(); assert any(route.path == '/v1/realtime' for route in app.routes); assert '/v1/audio/speech' not in app.openapi()['paths']; assert not {'flask', 'flask_restx', 'flask_httpauth', 'a2wsgi', 'torch', 'whisper', 'vosk'} & sys.modules.keys()"
# Public discovery and streamed chat expose only client aliases.
RUN python -c "from susi_brain.chat.stream_metadata import public_completion; assert public_completion({'model':'internal'}, 'small', 'id')['model'] == 'small'"
# Exercise the installed chat sender without contacting an inference service.
RUN python - <<'PY'
import asyncio
import json
from contextlib import aclosing

import httpx
from susi_brain.chat.llm_client import Endpoint, Task, openai_api_chat_async

async def check_chat():
    endpoint = Endpoint.from_api_base('https://example.org/tenant/v1', 'provider-model')
    messages = [{'role': 'user', 'content': 'Hello'}]
    task = Task.from_payload({'messages': messages, 'stream': True})

    def provider(request):
        assert request.method == 'POST' and request.url.path == '/tenant/v1/chat/completions'
        assert request.headers['accept'] == 'text/event-stream'
        assert json.loads(request.content) == {'model': 'provider-model', 'messages': messages, 'stream': True}
        return httpx.Response(200, content=b'data: [DONE]\n\n')

    async with httpx.AsyncClient(transport=httpx.MockTransport(provider)) as client:
        async with aclosing(await openai_api_chat_async(endpoint, task, client=client)) as response:
            assert await response.aread() == b'data: [DONE]\n\n'

asyncio.run(check_chat())
PY
# Managed STT multipart uploads and TTS WAV streams share the HTTPX transport with chat.
# The Linux image uses configured synthesis providers. The automatic Phonon route is Mac-only.
RUN python -c "from susi_brain.config import ComputeSettings; assert not ComputeSettings().automatic_local_speech"
RUN python -c "import multipart, werkzeug, requests, requests_toolbelt, httpx, psutil, whisper, vosk; c = httpx.AsyncClient(trust_env=False, follow_redirects=False); assert not c.is_closed" && ffmpeg -version >/dev/null

# Allow atomic publication of /app/config.json while protecting root-owned code and assets.
RUN install -d -o susi -g susi /app/state && chgrp susi /app && chmod 1775 /app
USER 10001:10001
# Exercise first save as the runtime user without shipping any provider settings.
RUN python -c "from susi_brain.main import create_compute_app; from susi_brain.fleet_config import FleetConfiguration, FleetEdit; from susi_brain.config import default_config_path; app = create_compute_app(); path = default_config_path(); assert str(path) == '/app/config.json'; fleet = FleetConfiguration(path, app.state.calibration); fleet.save(FleetEdit(revision=fleet.revision, endpoints=[], smart=[], small=[]), app); assert path.is_file(); path.unlink()"
EXPOSE 8042
HEALTHCHECK --interval=10s --timeout=3s --start-period=5s --retries=3 \
    CMD ["python", "-c", "from urllib.request import urlopen; urlopen('http://127.0.0.1:8042/api/v1/compute/health/ready', timeout=2).close()"]
CMD ["python", "-m", "susi_brain", "compute", "--host", "0.0.0.0"]
