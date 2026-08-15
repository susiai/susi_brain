# SUSI Brain compute service

The service hosts the operator interface, the public model catalogue and the inference APIs for SUSI Builder. See the [project guide](../README.md) for installation, Builder settings, configuration examples, monitoring and Docker.

| Module | Responsibility |
| --- | --- |
| `config.py` and `fleet_config.py` | Validate and save service endpoints, provider models, public aliases and credentials. |
| `routing.py` | Select eligible models and reserve capacity shared by chat, audio and calibration. |
| [chat/](chat/) | Serve Chat Completions, stream SSE chunks, and record per-request timing and outcomes. |
| [stt/](stt/) | Serve audio transcriptions through a configured provider or the built-in transcription policy. |
| [tts/](tts/) | Resolve model voices and serve speech as streamed WAV or Realtime PCM. |
| `fleet_monitor.py` and `monitoring.py` | Report concrete targets, load, request outcomes and timing across services. |
| `calibration.py` | Run explicit capability and timing checks against provider models. |
| `web.py` | Serve the interface from the project’s `docs/` directory. |

The installed ASGI factory is `susi_brain.main:create_compute_app`. HTTPX transport injection supports offline integration tests. The published HTTP contract is [swagger.yaml](swagger.yaml). Run `python scripts/export_compute_openapi.py --check` from the project root to verify it.

The chat proxy, calibration probes and command-line chat check all send completions through `openai_api_chat_async` in the [shared chat client](chat/llm_client.py). Routing binds the selected model and provider credentials to an `Endpoint`. A `Task` carries the full message history and request options. JSON replies use `Response`. For streaming replies, the gateway keeps the upstream connection open until forwarding finishes or the caller disconnects.
