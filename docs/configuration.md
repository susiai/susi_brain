# Configuration

## Edit routes

Use **Configuration** in the Brain interface or read and update the corresponding resource.

| Service | Resource for GET and PUT | Fields to edit |
| --- | --- | --- |
| Chat | `/api/v1/compute/configuration` | `endpoints`, `small`, `smart`, optional `rankings` |
| Transcription | `/api/v1/compute/configuration/stt` | `models` (array of concrete IDs) |
| Synthesis | `/api/v1/compute/configuration/tts` | `enabled`, `default_model`, `pocket_enabled`, `voices`, `default_voice`, `piper_models`, `chatterbox_enabled`, `chatterbox_language`, `chatterbox_voice` within `synthesis` |

Read the current revision, then send it with the edited settings in a PUT. Successful saves apply to new requests. A stale revision or an active calibration can return 409. Re-read the configuration before resolving an edit conflict. Browser writes must come from the Brain origin. If a SUSI API key is configured, send it as a Bearer token. GET reports whether each provider has credentials. On PUT, omitting a key retains it for that URL and an empty key clears it.

In the chat editor, **Add endpoint** discovers advertised models. **Add model route** accepts a provider model ID directly. Assign chat models to **small**, **smart** or **Not used**. Edits save automatically. Omit a route’s `endpoints` to include all matching endpoints, supply specific API base URLs to limit a route, or use `[]` to turn it off.

Select any number of models in **Speech-to-text Configuration**. Whisper presets download on load. Upload a trusted OpenAI Whisper `.pt` checkpoint up to 4 GiB, or place it under `whisper-models/` beside `config.json`. For Vosk, upload its model ZIP from the same page or unpack an acoustic model under `vosk-models/<directory>/` beside the same configuration. Its ID is `vosk/<directory>`. [Vosk models](https://alphacephei.com/vosk/models)

Click **Load** or **Unload** beside a model to change it immediately. Model actions, uploads and refresh are disabled while a change or startup restore is running. Each row shows live progress during startup and configuration changes. **Queued** means the model is waiting for its turn, **Loading** means the worker is loading its weights, and **Ready to publish** means the weights are ready while other models in the same edit finish loading. **Loaded** means clients can request that ID. Budget memory for the whole selection. Omitted models unload after outstanding requests finish. A failed edit leaves the previous catalogue and configuration intact. At startup each saved ID becomes discoverable once loaded. The configuration and monitoring pages report individual restore failures. Click **Load** on a failed model to retry it, or **Unload** to drop it from the startup selection. Older STT slot configurations migrate to the unique weights they named.

To change one model through the API, send `PATCH /api/v1/compute/configuration/stt` with `revision`, `model` and an `action` of `load` or `unload`. Other saved models retain their current state, including any load errors.

Use `GET /api/v1/compute/stt/models` to discover resident IDs. Send one of those IDs in the multipart `model` field to `POST /api/v1/compute/stt/audio/transcriptions` or `POST /v1/audio/transcriptions`. For example, `small` on this service means the actual Whisper small checkpoint, when loaded. Whisper accepts language, prompt and temperature options. Both engines return JSON, text, SRT, VTT or verbose JSON with word or segment timestamps.

### Additional STT engines

Installed Python packages can register a runtime in the `susi_brain.stt` entry-point group. For example, a package with `acme = "acme_asr:provider"` in that group publishes models as `acme/<name>`. The provider implements two methods.

- `available_models(directory)` returns local model names without loading weights. Brain passes the private `stt-models/acme/` path beside its configuration. The directory can be created when provisioning weights.
- `load_model(directory, name)` returns a resident object with `transcribe(samples, **options)`. Samples are mono 16 kHz float32. Return a dictionary with `text`; for subtitles and timestamps also return Whisper-style `segments` containing `start`, `end`, `text` and optional `words`. Include `language` when known. Brain passes decoding options as keyword arguments (`language`, `initial_prompt`, `temperature`, `word_timestamps`). A provider can implement `load_model_on_device(directory, name, *, device)` to receive the preferred PyTorch device (`cuda`, `mps` or `cpu`). Existing two-argument loaders manage their own hardware. A provider can reject an unsupported option with `ServiceError(400, "unsupported_option", message)` from `susi_brain.shared.http.errors`.

The operator selects extension models in the same editor. They appear in STT discovery after a successful load. Installing an engine package is a server administration operation.

The chat configuration response includes a `rankings` map keyed by lowercase model name. A missing entry means the ranking is unset and the router uses zero. An explicit zero is retained. Send the complete map to update it, omitting a name to clear its ranking. Existing route-level rankings are read automatically. If a legacy configuration gives the same name two ranks, its smart rank takes precedence.

## Local speech synthesis

In **Text-to-speech Configuration**, enable any combination of Pocket TTS, Chatterbox Multilingual and installed Piper models. Choose a **Default model**. Save the settings to apply them to new requests. The TTS catalogue at `GET /api/v1/compute/tts/models` lists each enabled model by its own ID. HTTP and Realtime accept these IDs and the alias `tts-1`, which follows the default model. Omitting `voice` or sending `default`, `marin` or `alloy` selects that model’s default voice.

Use `GET /api/v1/compute/tts/models/{model_id}` to read one of the model cards in the list. A Piper ID includes its slash, for example `/api/v1/compute/tts/models/piper/de_DE-kerstin-low`. An unknown, disabled or unavailable ID returns HTTP 404. Discovery reads the configuration and local metadata without starting inference. Weights can load on first use.

| Model card field | Client use |
| --- | --- |
| `id`, `name`, `engine`, `aliases`, `is_default` | Display the name and send the canonical ID as `model`. The current default also accepts `tts-1`. A Realtime session binds that alias when Brain issues the client secret. |
| `readiness` | Current status of the configured voice, runtime and files, residency and the last observed inference. Test the saved default in TTS configuration. |
| `voices`, `default_voice`, `default_voice_aliases` | Display the labels and send their keys as `voice`. Piper speaker IDs are strings. If `default_voice` is null, choose an explicit listed voice. |
| `languages`, `language_mode`, `voice_languages`, `default_language` | For `request` (Chatterbox), send a language key or omit it for the default. For `voice` (Pocket), select a voice with the desired language code. For `fixed` (Piper), choose a model with the desired locale. |
| `response_formats`, `default_response_format`, `sample_rate_hz`, `channels`, `pcm_encoding` | Choose an HTTP output format. The sample properties describe the audio before MP3 encoding. |
| `speed`, `stream_format`, `max_input_characters`, `max_wav_bytes` | Apply the supported synthesis options and size limits. |
| `endpoints` | POST to `speech` for audio or to `realtime_client_secrets` for a Realtime session. Connect the WebSocket at `realtime`. Paths include the deployment prefix. |
| `loaded`, `loaded_language` | Check whether the engine currently holds this model in memory. Pocket also reports the language of its cached checkpoint. |

### Chatterbox Multilingual

Under **Chatterbox Multilingual**, select **Serve model**, choose a language and voice, then save. Select `chatterbox-multilingual` as the **Default model** if clients using `tts-1` should use it. Brain runs Resemble AI’s multilingual model on the selected PyTorch device, loads it on the first synthesis request and reuses it across languages. Provision the Hugging Face model cache for offline use. The initial Chatterbox settings use German (`de`) and the built-in voice. The model supports 23 languages. [Resemble AI Chatterbox](https://github.com/resemble-ai/chatterbox#supported-languages)

When enabling Chatterbox, Brain checks that the multilingual runtime and its audio watermarker can be imported. The standard Brain installation includes both dependencies. On first use, the server needs access to the model repository and a writable cache, or a cache containing the multilingual weights, tokenizer and built-in voice. [Chatterbox model files](https://huggingface.co/ResembleAI/chatterbox/tree/main)

Both the preview and playground have separate language and voice controls. API clients can omit either field to follow the saved defaults. To override the language per request, pass a supported language code in the Brain extension `language`, or in `session.audio.output.language` when creating a Realtime session. The configuration endpoint returns available codes in `chatterbox_languages`.

```sh
curl -fsS http://127.0.0.1:8042/v1/audio/speech -H 'Content-Type: application/json' \
  -d '{"model":"chatterbox-multilingual","input":"Guten Morgen aus Berlin.","language":"de","response_format":"wav"}' -o berlin.wav
```

For a custom voice, place a short, clean reference recording such as `reader.wav` in the private `chatterbox-voices/` directory beside `config.json`, then reload the configuration page. The filename stem becomes the voice ID (`reader`). Start names with a letter or digit and use letters, digits, underscores or hyphens, up to 80 characters. Brain reserves `builtin`, `default`, `alloy` and `marin`. Clients can select an installed voice in any supported language.

For a checkout started with `run.sh`, repair the complete Brain installation with `.venv/bin/python -m pip install -r requirements.txt -e .`. Verify with `.venv/bin/python -c "from chatterbox.mtl_tts import ChatterboxMultilingualTTS"` and restart Brain. When a saved Chatterbox model lacks its runtime, its model card and the `tts-1` alias (when selected as default) report unavailable readiness. The preview and playground show the installation instructions. Synthesis and Realtime session requests for that model return HTTP 503 until the runtime is installed.

Brain pins `videopython-chatterbox==0.1.7.post2`, a distribution of Chatterbox compatible with Pocket TTS’s NumPy 2 dependency on Python 3.12. Weights come from Resemble AI’s model repository on first use. [Python distribution](https://pypi.org/project/videopython-chatterbox/0.1.7.post2/) · [Model weights](https://huggingface.co/ResembleAI/chatterbox)

### Piper

For German **Thorsten High**, click **Install Piper · Thorsten High** and save the synthesis settings. Brain retrieves the official ONNX model and its matching configuration, checks them with Piper and offers speaker `0` under `piper/de_DE-thorsten-high`. The same install is available through `POST /api/v1/compute/configuration/tts/piper/presets/de_DE-thorsten-high`. For offline installations, upload the pair as described below. [Thorsten High files and sample](https://huggingface.co/rhasspy/piper-voices/tree/v1.0.0/de/de_DE/thorsten/high)

1. Download the `.onnx` and `.onnx.json` files for a voice. For German Kerstin, choose `de_DE-kerstin-low.onnx` and `de_DE-kerstin-low.onnx.json`. [German Kerstin files](https://huggingface.co/rhasspy/piper-voices/tree/main/de/de_DE/kerstin/low)
2. Open **Install a Piper model**, select the pair and install it. Alternatively, place both files directly in the private `piper-models/` directory beside `config.json`.
3. Enable the model, choose its default speaker, and save. Each installed model appears as `piper/<filename without .onnx>`. For models with multiple speakers the configuration page shows the labels supplied by the voice. API requests use the numeric speaker ID as a string, such as `"1"`.
4. To use Piper for clients that request `tts-1`, select that Piper model under **Default model**. To hear it on the server’s web interface, use **Preview a saved voice**.

For example, after enabling Kerstin, this request writes German speech to a WAV file.

```sh
curl -fsS http://127.0.0.1:8042/v1/audio/speech -H 'Content-Type: application/json' \
  -d '{"model":"piper/de_DE-kerstin-low","input":"Willkommen bei SUSI.","response_format":"wav"}' -o willkommen.wav
```

Programmatic installs use `PUT /api/v1/compute/configuration/tts/piper/{name}` with multipart files named `model` (up to 1 GiB) and `config` (up to 2 MiB). Brain checks the metadata and loads the pair with Piper before publishing it. Installing a model leaves the active selection intact. To enable it, update the revisioned synthesis settings with, for example, `"piper_models": {"de_DE-kerstin-low": 0}`. Each value is the default speaker ID. The Piper worker keeps its last requested model in memory. [Piper Python API](https://github.com/OHF-Voice/piper1-gpl/blob/v1.9.0/docs/API_PYTHON.md)

### Pocket TTS

Each Pocket preset pairs a voice with its language checkpoint. The initial default is German `juergen`. Choose the voices available to clients and a default Pocket voice. The Pocket worker keeps one language checkpoint and its requested embeddings in memory.

For offline operation, open **Install Pocket TTS weights** and choose a language. Supply a ZIP of the matching official Pocket TTS 4.0.1 tokenizer, model weights and precomputed voice embeddings. For example, an English bundle with two selectable voices contains these files at the archive root.

```text
model.safetensors
tokenizer.json
voices/alba.safetensors
voices/anna.safetensors
```

Use the assets corresponding to the language configuration in the pinned package and include each voice you intend to use with that language. Brain stores the bundle under `pocket-models/<language>/` beside `config.json`, outside the public file tree. Installed bundles take precedence over downloads. The archive and its unpacked contents each have a 1 GiB limit. Existing bundles are preserved. For online presets, the runtime uses the Hugging Face cache, which can be persisted with `HF_HOME`. [Kyutai model and voice information](https://huggingface.co/kyutai/pocket-tts)

Send `model`, `input`, an optional `voice` and `response_format` to `POST /v1/audio/speech`. MP3 is the default. WAV and raw PCM stream mono signed 16-bit little-endian samples at 24 kHz. The WAV compatibility route and Builder Realtime use the same model selection. Brain resamples Piper output to 24 kHz. On upgrade, legacy provider fleets are retired from synthesis. An explicitly disabled fleet stays disabled until synthesis is enabled in the editor.

## Configuration file

This example routes lightweight chat to either Ollama server and limits the larger model to the second. Whisper and Pocket TTS run locally. Replace the example provider IDs with names advertised by your servers.

```json
{
  "compute": {
    "endpoints": [
      {"provider": "ollama", "url": "http://ollama-a:11434/v1"},
      {"provider": "ollama", "url": "http://ollama-b:11434/v1"}
    ],
    "small": [{"name": "qwen3:8b"}],
    "smart": [{"name": "qwen3:32b", "endpoints": ["http://ollama-b:11434/v1"]}],
    "stt": ["tiny", "base"],
    "tts": {"enabled": true, "voices": ["juergen", "alba"], "default_voice": "juergen"}
  }
}
```

Brain creates `config.json` on first save. By default it lives in the project root for a source checkout and the launch directory for an installed wheel. Set `SUSI_CONFIG_DIR` to select a different configuration directory outside the public data tree. A legacy `--config` file can supply startup defaults. The root file
takes precedence for saved `endpoints`, `smart`, `small`, `rankings`, `stt` and `tts` settings. Environment
and CLI overrides still apply at startup. Unknown fields/groups,
duplicate JSON fields and unknown service-prefixed environment variables are
rejected. JSON files are limited to 64 KiB. Errors omit submitted values.

```sh
susi-brain compute --config config/compute.example.json --port 8043
SUSI_SERVER_PORT=8043 SUSI_COMPUTE_READINESS_TIMEOUT_SECONDS=1 susi-compute
```

## Settings

| Group | Field | Default | Meaning |
| --- | --- | --- | --- |
| `server` | `host` | `127.0.0.1` | Plain hostname or IP address |
| `server` | `port` | `8042` | 1–65535 |
| `compute` | `readiness_timeout_seconds` | `2` | Greater than 0, at most 30 |
| `compute` | `openai_api_key` | Empty | Legacy key accepted for configuration compatibility. Also accepts `OPENAI_API_KEY` |
| `compute` | `susi_api_key` | Empty | Required for file writes, deletes and protected reads. When configured, also required for configuration writes and Realtime grants. Also accepts `SUSI_API_KEY` |
| `compute` | `data_path` | Project `data/` for source starts | Explicit values are relative to the working directory or absolute |
| `compute` | `endpoints` | `["localhost:11434"]` | Defaults to local Ollama. Set `[]` for an empty fleet, or specify up to 32 unique `host:port` strings or `{url, provider?, api_key?, api_key_env?}` objects |
| `compute` | `smart` | `[]` | Up to 128 model names or `{name, ranking?, endpoints?}` objects. Free providers are ordered by speed. Quality ranking breaks performance ties |
| `compute` | `small` | `[]` | Up to 128 model names or `{name, ranking?, endpoints?}` objects. Free providers are ordered by speed |
| `compute` | `rankings` | `{}` | Optional finite numeric rank per chat model name, independent of its endpoint assignments |
| `compute` | `tts` | Pocket TTS enabled | Enabled synthesis models, per-model voice settings and default model |
| `compute` | `stt` | `[]` | Exact IDs of transcription models to restore |
| `compute` | `speech` | Unset | Up to 128 legacy speech targets for explicit endpoint calibration. An explicit empty list disables local synthesis when `tts` is unset. |
| `compute` | `model_probe_timeout_seconds` | `3` | Greater than 0, at most 30 |
| `compute` | `chat_timeout_seconds` | `120` | Greater than 0, at most 600 |
| `compute` | `speech_timeout_seconds` | `120` | Speech worker queue, first-audio and chunk timeout in seconds (greater than 0, at most 600) |
| `compute` | `transcription_max_waiting` | `4` | Additional admission slots beyond one active job (0–32). Uploads also reserve a slot. |
| `compute` | `transcription_upload_timeout_seconds` | `60` | Total upload deadline (greater than 0, at most 600 seconds) |
| `compute` | `transcription_queue_timeout_seconds` | `15` | Maximum wait for the inference slot after upload (greater than 0, at most 300 seconds) |
| `compute` | `transcription_max_audio_seconds` | `600` | Maximum decoded mono 16 kHz audio duration (1–3600 seconds) |
| `compute` | `transcription_timeout_seconds` | `120` | Total execution deadline, including worker recovery, FFmpeg and model inference (greater than 0, at most 1800 seconds) |
| `compute` | `transcription_load_timeout_seconds` | `600` | Startup or configuration load deadline per model (greater than 0, at most 3600 seconds) |
| `compute` | `calibration_timeout_seconds` | `60` | Deadline per availability, feature or speed check in seconds (greater than 0, at most 600) |
| `compute` | `calibration_max_pairs` | `1024` | Number of endpoint/model pairs per run (1–16384) |
| `compute` | `request_log_capacity` | `10000` | Recent completed requests cached in RAM (1–100000). Older archived rows remain searchable |
| `compute` | `request_log_directory` | `logs/compute` | Daily JSONL archive outside `data_path`. Accepts an absolute path or a path relative to the working directory |

Environment names use `SUSI_SERVER_` and `SUSI_COMPUTE_` plus the uppercase field.
CLI options include `--config`, `--host`, `--port`, `--data-path`, and the original
`--openai_api_key`/`--susi_api_key` (also spelled with hyphens). Service-prefixed
environment variables override the original environment names. CLI options take precedence over both.
Model lists also accept `--endpoints`, `--smart`, `--small` and `--speech`, each followed by
one or more values. Pass short strings to `--endpoints` and use JSON configuration or
`SUSI_COMPUTE_ENDPOINTS` for URL/key objects. Environment list values are
JSON arrays, for example `SUSI_COMPUTE_SMALL='["your-small-model"]'` or
`SUSI_COMPUTE_ENDPOINTS='[{"url":"https://openrouter.ai/api/v1","api_key_env":"OPENROUTER_API_KEY"}]'`.
