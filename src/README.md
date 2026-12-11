# SUSI Brain compute service

The service hosts the operator interface, the chat model catalogue and the inference APIs for SUSI Builder. Start with the [installation and Builder guide](../README.md). Operators can look up [configuration fields](../docs/configuration.md) and [monitoring, calibration and file operations](../docs/operations.md).

| Module | Responsibility |
| --- | --- |
| `config.py` | Validate startup settings and resolve the effective chat routes and local voice selections. |
| `fleet_config.py` | Read and save revisioned configuration edits and apply them to active routing. |
| `routing.py` | Select eligible models and reserve capacity shared by chat and calibration. |
| [chat/](chat/) | Serve Chat Completions, stream SSE chunks, and record per-request timing and outcomes. |
| [stt/](stt/) | Serve OpenAI-compatible audio transcriptions with the resident Whisper or Vosk model specified by the client. |
| [tts/](tts/) | Run local Pocket TTS, Piper and Chatterbox Multilingual models, select voices and languages and serve MP3, WAV and PCM. |
| `fleet_monitor.py` and `monitoring.py` | Report concrete targets, load, request outcomes and timing across services. |
| `calibration.py` | Run explicit capability and timing checks against provider models. |
| `share_service.py` and `file_store.py` | Serve file and search requests and manage filesystem reads, uploads and deletion history. |
| `web.py` | Render the operator interface from the packaged assets in [docs/](../docs/). |

## API contracts

The installed ASGI factory is `susi_brain.main:create_compute_app`. Route registrations own their request and response descriptions. [shared/http/openapi.py](shared/http/openapi.py) adds the correlation headers and common problem responses. The service publishes the resulting schema at `/api/v1/compute/openapi.json`. Its `servers` URL follows the deployment prefix.

After editing a route, run `python scripts/export_compute_openapi.py` from the project root to regenerate the [checked-in specification](swagger.yaml). Use `--check` to compare it with a clean application configuration. The Python suite also validates the document and exercises the published routes with injected HTTPX transports.

## Shared clients and storage

The chat proxy, calibration probes and command-line chat check all send completions through `openai_api_chat_async` in the [shared chat client](chat/llm_client.py). Routing binds the selected model and provider credentials to an `Endpoint`. A `Task` carries the full message history and request options. JSON replies use `Response`. For streaming replies, the gateway keeps the upstream connection open until forwarding finishes or the caller disconnects.

Request monitoring uses [BufferedDailyLog](shared/observability/daily_log.py) to append UTC-dated JSONL files. The context manager owns one writer directory and flushes pending entries on exit.

```python
from susi_brain.shared.observability.daily_log import BufferedDailyLog

with BufferedDailyLog("logs/example", prefix="events") as log:
    log.log({"event": "ready"})
    matches = log.search(query="ready", limit=50)
```
