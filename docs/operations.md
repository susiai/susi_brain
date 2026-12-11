# Operating SUSI Brain

## Service and model readiness

`GET /api/v1/compute/health/ready` checks the HTTP process. Append `/chat`, `/stt` or `/tts` for inference readiness. Each service report lists its configured targets, the evidence for their current state, and the time and result of their last observed inference. An optional `model` query selects an exact ID or alias. For example, `/api/v1/compute/health/ready/tts?model=tts-1` checks the configured default independently of other voices. Unknown IDs return 404.

HTTP 200 means the selected scope is ready. Disabled, loading, unverified, unavailable and partly ready configurations return 503 with the diagnostic report. Chat checks live provider inventories and uses completed requests to verify routable targets. Disabled chat groups are excluded from the service result. STT requires a resident model, its decoder and a successful transcription. TTS verifies the configured voice and language through completed non-silent synthesis in the current worker. Files managed by a runtime can remain unknown until inference. Readiness reads do not start inference or download weights.

Under **Text-to-speech Configuration**, save the settings and choose **Test saved default voice** to run a short synthesis, including a first-use model download if required. The corresponding operator endpoint is `POST /api/v1/compute/configuration/tts/check` with the current configuration `revision` and an optional model ID. Check the returned model status and last inference. A failed test preserves the saved selection. The configuration and monitoring views share these process-local results. A server restart clears past inference evidence.

## HTTP request monitoring

**Monitor → Operations dashboard** refreshes every five seconds while visible. Its function table
counts active, finished and failed HTTP requests in this Brain process. Finished includes all
outcomes since startup. Reads of the workload and histogram endpoints are excluded. Open Realtime
sockets and model reservations have separate gauges. The traffic chart shows archived HTTP completions
in the selected window and excludes monitoring API calls. Host percentages describe the machine
running Brain. Opening the dashboard reads counters and samples the host without polling inference providers.

Open **Monitor → Request history** for active HTTP requests, the archive of completed requests and a histogram. **Monitor → Model Overview** shows model assignments, in-flight calls, traffic share and the last assignment per target. The overview reads routing changes through `GET /api/v1/compute/monitoring/models/events` and falls back to polling `/api/v1/compute/monitoring/models`. Provider inventory refreshes separately. Model reservations, active requests and routed call counts belong to the current process.

| Resource under `/api/v1/compute/monitoring` | What it measures |
| --- | --- |
| `GET /performance` | Live chat averages per provider and audio throughput per configured STT or TTS model, with sample counts and last update times |
| `GET /tts` | Default synthesis model, enabled models and speakers, cached Pocket language, cached Piper model, Chatterbox language, voice, residency and worker activity |
| `GET /stt` | Saved and resident STT IDs, per-model loading progress, model load failures and worker activity |
| `GET /active` | Ongoing requests and process totals, including streams through cleanup |
| `GET /requests` | Completed requests, newest completion first, with retained history across restarts |
| `GET /chat-requests` | Latest 1,000 Chat Completions accesses, newest arrival first, including in-progress requests |
| `GET /histogram` | UTC completion buckets, oldest first, with totals for completed, failed and cancelled traffic |

```sh
curl 'http://127.0.0.1:8042/api/v1/compute/monitoring/active?exclude_monitoring=true'
curl 'http://127.0.0.1:8042/api/v1/compute/monitoring/requests?limit=50&status_code=500'
curl 'http://127.0.0.1:8042/api/v1/compute/monitoring/histogram?interval=ten_minutes&buckets=144'
```

**Chat diagnostics.** The in-memory chat access log shows client IP, requested alias, concrete model, endpoint and outcome. Diagnostic columns include the correlation ID, User-Agent, elapsed time to target reservation, request size and provider-reported token counts. Time to first token (TTFT) measures arrival to the first streamed content, reasoning or tool-call delta. A successful response with usage can report completion tokens per second over the full elapsed request time. Missing measurements appear as a dash.

**Provider performance.** Open **Monitor → Provider performance** for current reservations, output tokens/s and time to first token. The first valid measurement initializes each average. Each later measurement contributes 10%, leaving 90% of the previous average. Values are local to the Brain process and survive live configuration updates. Chat throughput uses reported completion tokens divided by elapsed provider time, including prefill. TTFT starts at upstream dispatch and ends at the first content, reasoning or tool-call delta. Plain JSON replies contribute throughput only. Brain requests upstream usage for monitoring and forwards it when the caller opts in. A provider that rejects the additional option is retried with the original options. Missing usage and failed executions leave the corresponding averages unchanged. A bounded reader separates provider timing from client delivery. A full delivery queue excludes timings it could distort.

The dispatcher checks the group's live inventory and endpoint assignments. An endpoint reserved for chat or calibration is busy across all its models. Among free providers Brain prefers higher output tokens/s, then shorter TTFT. Model calibration supplies missing values. Without calibration, previously untried providers get an initial real request. Smart ranking and rotation break ties. If all eligible providers are busy, chat returns HTTP 503 with `Retry-After: 1`.

**Voice throughput.** The STT and TTS monitoring pages show audio seconds per processing second for each model, averaged with the same 10% weight. A value of 2 means two seconds of audio per second of processing. STT measures decoded input duration over decoding and transcription time. TTS measures generated mono PCM duration over generation time in the worker, excluding socket writes. Both HTTP speech and Realtime use the same synthesis measurements.

**Archived history.** Brain records HTTP delivery on the interface and under `/api` and `/v1`, including validation errors, preflights and cancellations. Rows use route templates, times, states, byte counts and target identifiers. This general JSONL history excludes request bodies, raw document paths, query strings, credentials and client addresses. The separate service access logs below contain request and response content. `request_id` is the correlation header when available. `id` identifies an arrival within its `instance_id`. `completion_id` provides stable ordering across restarts using the same archive.

The default archive is `logs/compute/requests-YYYY-MM-DD.jsonl`. Keep `request_log_directory` outside the public data tree and use a separate directory per writer process. The archive retains older requests when the recent RAM cache reaches `request_log_capacity`. Brain flushes every 60 seconds, when the queue reaches half its capacity, and on graceful shutdown. New batches go to the UTC day's file. A crash can lose buffered rows. A disk error leaves live counters, histograms and the recent request cache running. Brain retries opening the archive and writing pending rows every 60 seconds. Startup waits up to five seconds for archive restoration. While the writer is still restoring history or the archive is inaccessible, `storage` reports `process-local` until recovery. Already persisted completion IDs stay stable. In the rare event of an ID collision, cursors issued during fallback change when the archive reopens.

The write queue holds up to 4,096 entries or 8 MiB of encoded JSONL, whichever fills first. Further completions still enter the recent cache and counters. Each omitted archive write increments `log_status.dropped_entries` for the lifetime of the process. The dashboard shows the pending count and dropped writes. A partial or failed append is reconciled before retry, including across UTC midnight. An unreadable archive file produces a partial search result from available files and memory. Check `partial` on the requests response before treating an empty page as complete.

Shutdown allows five seconds for the writer to finish. A final write failure or timeout is reported in the server log. Unconfirmed rows can be lost when the process exits. Archive retention is managed by the operator.

Use `before=next_before` from the last response to retrieve an older page. Filters include exact method, HTTP status and route template, literal text `q`, inclusive `since` and exclusive `until`. Supply timezone-aware timestamps. `exclude_monitoring=true` filters monitoring reads from the view while process totals still include them. The histogram retains 1,440 buckets at each resolution (minute, ten minutes, hour or day). `observed_since`, `observed` and `partial` distinguish recorded time from time outside the observation window.

## Endpoint calibration

Each TTS engine runs in a separate local Python process. HTTP and Realtime requests share the same warm worker for that engine. If a worker crashes or takes longer than `speech_timeout_seconds` to return the next audio chunk, Brain ends that request and starts a fresh worker on the next use. Disconnecting during generation also discards the unfinished worker. A timeout while waiting for another request to finish leaves the active worker running.

Use **Monitor → Chat inventory & calibration** to measure provider models. Calibration sends real inference requests and may incur provider charges. The default `configured` scope uses assigned chat models and explicitly listed legacy speech calibration targets. The local Pocket TTS, Piper and Chatterbox workers load weights when a client requests speech. Use `all` scope to examine advertised models.

```sh
curl -i http://127.0.0.1:8042/api/v1/compute/calibration \
  -H 'Content-Type: application/json' -d '{"scope":"configured"}'
curl http://127.0.0.1:8042/api/v1/compute/calibration
```

A successful POST returns 202 and the polling URL in `Location`. GET reports progress and `results[endpoint_id][model]`. Use `endpoint_ids` and `models` to narrow a run. DELETE cancels an active run and retains partial results. A second start during a run returns 409. The next run replaces the previous measurements. Restarting Brain clears them.

The functional phase checks chat availability, three structured classifications, recognition of the number 42 in a test image, and observable reasoning output. For synthesis it checks voice metadata and a short WAV sample. Speed measurements follow the functional checks. A capability of `false` means the fixed probe did not demonstrate it. A null result means untested, skipped or inconclusive. Inspect each check even when the overall run completed. [Fixture attribution](../src/shared/NOTICE.md)

| Metric | Interpretation |
| --- | --- |
| `ttft_seconds` | Time from sending the chat speed request to its first nonempty content or reasoning delta |
| `tokens_per_second` | Provider-reported completion tokens divided by full streaming duration, including TTFT |
| `generation_tokens_per_second` | Estimated output rate between first and last output, when token counts and timing permit |
| `ttfa_seconds` | Time from sending the synthesis request to the first complete PCM frame |
| `real_time_factor` | Synthesis request duration divided by actual audio duration for the measured voice. A value of 0.2 means two seconds to produce ten seconds of audio. |

Model discovery has a separate timeout. Each calibration check uses `calibration_timeout_seconds` (default 60 seconds). The default limit is 1,024 endpoint/model pairs. Use the configuration reference for these limits and routing options. [Configuration](configuration.md)

## Files and system endpoints

Source checkouts serve files from the project’s `data/` directory. Installed packages use `data/` in the launch directory.

`GET /api/v1/compute/data/{req_path}` serves stored bytes, directory links or `index.json` metadata. Regular files accept byte ranges and conditional reads with `If-None-Match` or `If-Modified-Since`. Reads, listings and searches under `protected/` require the SUSI Bearer key.

A multipart `POST` with a `file` part and the SUSI Bearer key uploads a file atomically. Success returns HTTP 200 with a JSON body containing `"status": 201`. An authenticated `DELETE` removes a file and prunes its empty parent directories. Brain retains the last deleted contents of each path under `.susi-history/deleted/{req_path}/.last-deleted`, outside the public file API.

`POST /api/v1/compute/data/search` accepts `file`, `query` and optional `max_rerank`. Each JSONL object must have a string `text_t`. Search matches all query words case-insensitively and returns an array in file order, up to the supplied limit.

Use `/api/v1/compute/health/ready` for process readiness and `/api/v1/compute/system/status.json` for host metrics. Provider availability is shown in the service inventory pages.

## Transcription overload and timeouts

Both transcription routes share one active job and a bounded number of admission slots per Brain process. `GET /api/v1/compute/monitoring/stt` reports occupied slots (`admitted`), total slots (`capacity`) and whether inference is active (`busy`). A full service rejects the request before reading the recording. A request that times out in the queue also returns HTTP 429 with `Retry-After: 1`. Each upload has a deadline (408), a 25 MiB file limit and a 64 KiB multipart overhead limit. Oversized files and recordings exceeding the decoded sample budget return 413. Split long recordings at the client.

Each loaded model has a dedicated worker. An execution timeout (504) or a client disconnect during inference terminates that worker and its decoder. A worker crash returns 503. The next request for the configured model starts a fresh worker. Other loaded models stay available. See the [transcription settings](configuration.md) for the upload, queue, execution and model loading limits.

## Service access logs

Open **Monitor → Service access logs** (`/access-log.html`). Choose Text, Text to speech or Speech to text, then a UTC day. Click a client IP to see its other operations, or enter an IPv4 or IPv6 address, minimum and maximum duration in seconds, and an HTTP status. **Older** and **Newer** page through matching arrivals. **Refresh** reads the latest state. The IP is the address supplied by the ASGI server. Behind a reverse proxy it depends on the server's trusted proxy settings.

**Inspect** opens both sides of an operation. For HTTP these include the request as read by Brain and the response sent to the client, including error responses, streamed chat events, multipart uploads and synthesized audio. Text previews open with the first 64 KiB. Choose **Show more text** to continue reading. Downloads include all archived bytes. Inspect a multipart upload to see its file and form fields. Realtime WebSocket records include incoming and outgoing events with timestamps, returned errors and the close code. An open record has no confirmed finish. A disconnect or archive write gap can leave one or both bodies incomplete. A request rejected before its body is read records only the bytes the service received.

Each service has its own directory under `request_log_directory`, by default `logs/compute/{text,tts,stt}/YYYY-MM-DD.sqlite3`. A file is created on the first operation of the day. The start time determines the UTC day even if a stream crosses midnight. Each file contains indexed metadata and chunked body data. Inference, discovery, per-service configuration, readiness and inventory share the respective service archive. Shared infrastructure and archive reads appear in the general HTTP request history. The operator manages retention of these files and their backups. Expect audio traffic and model uploads to determine disk usage.

Both the list and the content downloads require the configured `SUSI_API_KEY` as a bearer token. Without a configured key, open the dashboard directly on the loopback interface using localhost or a loopback IP. The dashboard keeps the entered key on the current page. For remote administration use an HTTPS connection. Access archives contain conversation text, recordings, transcripts and generated audio. Authorization headers, cookies, raw query strings, WebSocket authentication subprotocols and issued Realtime secrets are excluded. The body of a chat fleet configuration edit is withheld because it can contain write-only provider credentials.

The API list is `GET /api/v1/compute/monitoring/access/{service}`. Set `day`, `ip`, `min_seconds`, `max_seconds`, `status`, `limit` and the returned exclusive `before` cursor as needed. Read a selected body with `GET /api/v1/compute/monitoring/access/{service}/{day}/{id}/{request|response}`. Use `offset_bytes` and `limit_bytes` to read a byte window. A Realtime download uses one JSON envelope per event per line. Binary frames are base64 encoded.

Each service writes in a background thread. While the disk is unavailable, queued writes retry, requests continue, and the dashboard reports pending and omitted writes. Buffer capacity is bounded. An interrupted process or a full queue can leave gaps. A row marked *Completion unconfirmed* has no durable final record.

## Application terminal

Open **Monitor → Application terminal** (`/terminal-log.html`). Choose **Errors and critical** to see failures and traceback lines, or **Warnings only**. **Last hour** and **Last 24 hours** set a start time. You can also enter local start and end times across multiple days. **Refresh** loads newly archived lines. The latest page opens first, with lines in reading order. **Older** and **Newer** keep the same filters.

Brain's server commands, including `./run.sh` and the Docker entrypoint, mirror stdout and stderr after loading the startup settings. This includes Uvicorn, prints, Python warnings, native writes and model subprocesses that inherit the terminal streams. Each JSONL row contains a UTC timestamp, stream, severity and message. A long line spans multiple rows with a continuation flag. The terminal receives the original bytes. Python and Uvicorn level prefixes, structured Brain events, tracebacks and recognizable native diagnostics determine severity. Plain text appears as OUTPUT. Application code embedding the ASGI factory can read the archive without redirecting its host process.

The default location is `logs/compute/terminal/terminal-YYYY-MM-DD.jsonl`, under `request_log_directory`. Rotation uses the UTC date when the output was observed. A separate collector drains the pipes and normally flushes within one second. On a storage failure the collector keeps mirroring the console and retries buffered rows. A prolonged failure can exceed the bounded write buffer. The operator manages retention.

`GET /api/v1/compute/monitoring/terminal` accepts `severity=all|errors|warnings`, inclusive `since`, exclusive `until`, `limit` and the returned exclusive `before` cursor. Timestamps require a timezone. The API returns the newest rows first. Both the dashboard and API use the same operator access rules as the service access logs. Console text is preserved as emitted and can include sensitive diagnostics.
