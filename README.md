# SUSI Brain

SUSI Brain is the self-hosted compute backend for SUSI Builder. Run Brain on a workstation or server, connect your inference services, and give Builder a single host. Chat uses the routing groups **small** and **smart**. Transcription serves loaded models by exact ID. Speech synthesis runs Pocket TTS, Piper and Chatterbox Multilingual locally.

## Run on your machine

Install Python 3.12 and FFmpeg on the host. From this checkout run

```sh
python3.12 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt -e .
./run.sh
```

The root `requirements.txt` installs the complete runtime for chat, Whisper, Vosk, Pocket TTS, Piper and Chatterbox Multilingual. Choose models and voices in the interface after installation. Model weights are downloaded on first use or supplied locally.

Open [SUSI Brain](http://127.0.0.1:8042/). The default listener is loopback on port 8042. The installed commands `susi-compute` and `python -m susi_brain compute` accept the same arguments as `./run.sh`.

## Configure a route

For chat, open **Configuration → Chat Configuration**. Brain starts with local Ollama at `localhost:11434`. Assign an advertised model to **small** or **smart**, then try that alias in **Playground → Chat**. To use another provider, add its API base URL and any provider credential in Brain.

For transcription, open **Configuration → Speech-to-text Configuration** and click **Load** or **Unload** beside the desired Whisper preset, installed checkpoint, Vosk model or extension model. The action starts immediately. The status beside each model updates as Brain loads it. Each loaded model appears by its own ID in **Playground → Speech to text**. A new installation starts with an empty STT catalogue. [Configuration reference](docs/configuration.md)

## Connect SUSI Builder

In Builder, open **Models**. The Brain home page shows the values for its current host and deployment prefix. These examples assume the browser and Brain run on the same computer.

| Builder setting | Provider option | Address to enter | Model ID |
| --- | --- | --- | --- |
| Chat model · API host | API endpoint | `http://127.0.0.1:8042` | `small` or `smart` |
| Speech to text · Endpoint URL | Via API | `http://127.0.0.1:8042/v1/audio/transcriptions` | A loaded STT ID, e.g. `tiny` |
| Speech output · Realtime endpoint URL | Via API | `http://127.0.0.1:8042/v1/realtime` | `tts-1` (configured default) |

In Chat, **Check connection** reads `small` and `smart` from `GET /v1/models`. For speech output, choose **Use SUSI Brain** and **Marin** in Builder. Leave the key blank for anonymous loopback access. If Brain requires a `SUSI_API_KEY`, enter it in Builder. Provider keys belong in Brain's endpoint configuration.

Whisper and Chatterbox automatically try NVIDIA CUDA, Apple Metal (PyTorch MPS), then CPU. Pocket TTS uses CUDA when available and CPU on Apple Silicon. Its threaded decoder can terminate the process on Metal. Piper uses the CUDA, Core ML and CPU providers available in ONNX Runtime. The standard Vosk package runs on CPU. Model load logs show the selected backend. [PyTorch MPS](https://docs.pytorch.org/docs/stable/notes/mps.html) · [ONNX Runtime Core ML](https://onnxruntime.ai/docs/execution-providers/CoreML-ExecutionProvider.html) · [Vosk installation](https://alphacephei.com/vosk/install)

On macOS, the native PyTorch wheel exposes MPS on supported hardware. CUDA execution depends on the host driver and the providers in the installed wheels. To inspect the backends visible to Brain, run this command from the checkout. [PyTorch installation](https://pytorch.org/get-started/locally/) · [ONNX Runtime CUDA](https://onnxruntime.ai/docs/execution-providers/CUDA-ExecutionProvider.html)

```sh
.venv/bin/python -c "import torch, onnxruntime as ort; print('CUDA', torch.cuda.is_available(), 'MPS', torch.backends.mps.is_available(), 'ONNX', ort.get_available_providers())"
```

Brain synthesizes speech locally with **Pocket TTS**, **Piper** and **Chatterbox Multilingual**. Open **Configuration → Text-to-speech Configuration** to enable models, set the default for `tts-1`, and preview a voice. Pocket TTS starts with German `juergen` and also offers voices such as English `alba`. Pocket downloads language weights on first use or accepts offline bundles.

For the German Piper voice **Thorsten High**, use **Install Piper · Thorsten High** in Text-to-speech Configuration and save the selected voice. Choose `piper/de_DE-thorsten-high` in the playground or speech API.

Under **Chatterbox Multilingual**, select **Serve model**, choose the language and voice, and save. German (`de`) is its initial language. Clients can request `chatterbox-multilingual` explicitly or follow the configured default with `tts-1`. The first request loads the weights. [Languages and reference voices](docs/configuration.md#chatterbox-multilingual)

For Piper, install the matching `.onnx` and `.onnx.json` files, enable the voice model, and save. For example, the German Kerstin voice appears as `piper/de_DE-kerstin-low`. The speech playground, HTTP API and Realtime narration use the same selection. [German Kerstin voice files](https://huggingface.co/rhasspy/piper-voices/tree/main/de/de_DE/kerstin/low) · [Local synthesis settings](docs/configuration.md#local-speech-synthesis)

For remote Builder clients, use a browser-reachable HTTPS address. Enable WebSocket upgrades on the reverse proxy and send the Realtime secret request and socket to the same Brain process. Brain's default anonymous profile exposes chat, transcription and operator reads. Restrict access at your network or reverse proxy when sharing the host. Configuration writes and Realtime grants require a Bearer token when a SUSI key is configured. File mutations and reads under `protected/` always require a configured key and a matching token.

## Client API

For an OpenAI SDK, choose the base URL for the service. Append each base path to the Brain host, for example `http://127.0.0.1:8042/api/v1/compute/stt`.

| Service | SDK base path | Discovery | Inference relative to base |
| --- | --- | --- | --- |
| Chat | `/v1` | `GET /models` | `POST /chat/completions` |
| Speech to text | `/api/v1/compute/stt` | `GET /models` | `POST /audio/transcriptions` |
| Text to speech | `/api/v1/compute/tts` | `GET /models` | `POST /audio/speech` |

The standard audio paths under `/v1/audio` also accept the corresponding service’s model IDs. Existing STT clients must replace old alias selections with a discovered model ID. TTS discovery returns a model card for each enabled synthesizer, including each configured Piper model. Use the card’s `id` and a key from `voices` at its `endpoints.speech` path. Send a `language` key from `languages` when `language_mode` is `request`. To inspect the current default, call `GET /api/v1/compute/tts/models/tts-1`. Its response contains the canonical ID, for example `pocket-tts`, `chatterbox-multilingual` or `piper/de_DE-kerstin-low`.

| Operation | Endpoint |
| --- | --- |
| Discover chat completion model IDs | `GET /v1/models` |
| Chat, JSON or SSE | `POST /v1/chat/completions` |
| Transcribe an audio file | `POST /v1/audio/transcriptions` |
| Generate MP3, WAV or raw PCM | `POST /v1/audio/speech` |
| Obtain a short-lived speech session | `POST /v1/realtime/client_secrets` |
| Hear speech in Builder | WebSocket `/v1/realtime?model=tts-1` |
| Download a PCM WAV | `POST /api/v1/compute/speech` |

```sh
curl http://127.0.0.1:8042/v1/models
curl http://127.0.0.1:8042/v1/chat/completions \
  -H 'Content-Type: application/json' \
  -d '{"model":"small","messages":[{"role":"user","content":"Hello"}]}'
curl http://127.0.0.1:8042/v1/audio/transcriptions -F model=tiny -F file=@recording.wav
curl http://127.0.0.1:8042/v1/audio/speech \
  -H 'Content-Type: application/json' \
  -d '{"model":"pocket-tts","voice":"alba","input":"Welcome to SUSI.","response_format":"wav"}' -o welcome.wav
```

The chat catalogue is stable even during provider outages. Chat returns the requested alias in JSON completions and SSE chunks. Concrete model IDs, provider hostnames and routing assignments are available in operator monitoring. A request returns HTTP 503 when its managed pool has no available, enabled model. Unknown client selectors are rejected. Endpoint credentials stay scoped to the service and URL where they were configured.

For Realtime narration, POST `{"session":{"model":"tts-1"}}` to `/v1/realtime/client_secrets`. Use the returned `value` once, within its expiry, to open the WebSocket with the same model and Origin. Offer the subprotocols `realtime` and `openai-insecure-api-key.{value}`. After `session.created`, send one `response.create` event with a user text message. Decode each `response.output_audio.delta` as base64 PCM (24 kHz, mono, signed 16-bit little-endian). A setup failure arrives as an `error` event. The session operation’s `x-websocket` extension includes an example message.

Inference HTTP errors use `application/json` with `error.code` and `error.message`. Framework errors, including request validation, use `application/problem+json` with `code` and `detail`. The response header `X-Request-ID` identifies the request in monitoring.

Brain publishes the OpenAPI 3.1 contract at `/api/v1/compute/openapi.json`. The checked-in YAML is generated from the same routes. [Local API explorer](http://127.0.0.1:8042/swagger.html) · [OpenAPI YAML](src/swagger.yaml)

## Operator guides

Open **Monitor → Operations dashboard** for live workload by function, Realtime speech sessions,
model reservations, HTTP traffic and host CPU, memory and disk usage. [Local dashboard](http://127.0.0.1:8042/dashboard.html)

| Task | Reference |
| --- | --- |
| <a id="configuration-reference"></a>Set routing, credentials and startup options | [Configuration](docs/configuration.md) |
| Measure speech model latency, throughput and decoding options | [Speech benchmarks](docs/speech-performance.md) |
| Find terminal errors and worker tracebacks by time | [Application terminal](docs/operations.md#application-terminal) |
| Inspect text, TTS or STT requests and responses by day, IP and duration | [Service access logs](docs/operations.md#service-access-logs) |
| <a id="http-request-monitoring"></a>Trace a request or inspect model load and timing | [Request monitoring](docs/operations.md#http-request-monitoring) |
| <a id="endpoint-calibration"></a>Measure provider capabilities and inference speed | [Endpoint calibration](docs/operations.md#endpoint-calibration) |
| <a id="files-and-system-endpoints"></a>Upload and search files or check server health | [Files and system endpoints](docs/operations.md#files-and-system-endpoints) |

## Developer verification

The `dev` extra adds the tools for tests, schema validation and package builds. Run these commands in the activated development environment.

```sh
python -m pip install -e '.[dev]'
python -m pytest
python scripts/export_compute_openapi.py --check
python -m build
```

`python -m build` creates a source distribution and builds its wheel from that archive.
To verify the installed package, its inference libraries and bundled assets, run

```sh
python scripts/check_install.py
```

Pytest discovers the offline suite in `test/`. Real HTTP server checks require permission to bind a local TCP port.

For acceptance tests with real weights, run the following commands. The Pocket and Chatterbox tests use cached weights or download them. The Piper test installs the supplied voice into a temporary directory, selects it as the default and checks for non-silent 24 kHz mono WAV.

```sh
python -m pytest -q test/test_local_speech_live.py -k pocket
python -m pytest -q test/test_local_speech_live.py -k chatterbox
PIPER_TEST_MODEL=/path/to/de_DE-kerstin-low.onnx python -m pytest -q test/test_local_speech_live.py -k piper
```

The dependency-free browser stream, timing and audio-input checks additionally run with
`node --test test/*.mjs` when Node.js is available.

After changing a route contract, regenerate `src/swagger.yaml` with `python scripts/export_compute_openapi.py`.
The runtime dependencies come from `requirements.txt`. [Source layout](src/README.md)

To check a configured server from the repository root, run

```sh
python3.12 test/bin/offline_whisper.py status
python3.12 test/bin/offline_whisper.py openapi
sh test/bin/test_voice.sh
sh test/bin/test_chat.sh
sh test/bin/test_share.sh
```

Use `--base-url http://127.0.0.1:8043` to test a different listener.
Audio checks transcribe a real WAV using the first loaded STT model by default. Pass `--model`
and `--file` to choose another model or recording. Chat needs a configured model
server and matching model group. Use `--chat-model smart|small` to select the alias
(default `small`). The file check needs `SUSI_API_KEY` or `--token`
and exercises upload, read, listing, search and deletion using a unique test path.
`all` runs every HTTP check. Running `offline_whisper.py` without arguments retains
its original offline Whisper transcription behavior. Use `test/html/test_voice.html`
to record and transcribe microphone input. WAV fixtures live in `test/wav/`.

## Docker

```sh
docker build -t susi-brain .
docker run --rm -p 127.0.0.1:8042:8042 \
  -e SUSI_CONFIG_DIR=/app/state -v susi-config:/app/state \
  -e SUSI_API_KEY \
  -v susi-data:/app/data -v susi-logs:/app/logs \
  -v susi-cache:/home/susi/.cache susi-brain
```

The Docker build installs the dependencies from the root `requirements.txt` and the same project wheel used for Python installations. It checks the packaged web assets, CLI and local transcription libraries as the runtime user (UID 10001). The Linux x86-64 image includes CPU and NVIDIA execution support. To expose an NVIDIA GPU to that image at runtime, add `--gpus all` on a host with a compatible driver and NVIDIA Container Toolkit. On a Mac, run the Python installation natively for Metal access.
The state volume retains `config.json`, installed Whisper checkpoints, Vosk directories, Piper models, Chatterbox reference voices and offline Pocket TTS bundles across container replacements. Other volumes retain files, request history and model weights. Mount the configuration directory as a unit so atomic saves can replace the file. Transcription restores the saved selection in the background.
