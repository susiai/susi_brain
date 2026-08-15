"""WAV downloads and Realtime sessions for speech synthesis."""

from fastapi.responses import Response

from .realtime import install_realtime_routes


def install_speech_routes(app, speech):
    error = {'type': 'object', 'properties': {'error': {'type': 'object', 'properties': {
        'message': {'type': 'string'}, 'type': {'type': 'string'},
        'param': {'type': ['string', 'null']}, 'code': {'type': 'string'},
    }}}}
    app.add_api_route('/api/v1/compute/speech', speech.post, methods=['POST'], response_class=Response,
        operation_id='compute__speech', tags=['Services'], summary='Generate speech through a configured synthesis endpoint',
        description=(
            'Generate streamed 24 kHz mono 16-bit PCM WAV through the configured TTS fleet. '
            'Both small and smart use the same pool of enabled synthesis models. Without compute.tts, legacy compute.speech models use the chat endpoints. '
            'On Apple Silicon Macs, omitting both settings selects phonon:de on local Ollama at localhost:11434. '
            'First synthesis checks /api/show and pulls a missing model through /api/pull on Ollama 0.40.9 or later. '
            'Concurrent requests share preparation. An explicitly empty TTS fleet or legacy speech list disables synthesis. '
            'input is required, nonblank and at most 4096 Unicode characters. voice defaults to the model configuration '
            '(default if omitted there). Voice matching ignores case and accents, as in Ollama. '
            'Only response_format=wav (default), speed=1 and stream_format=audio (default) are supported. '
            'instructions, SSE, other formats and unknown fields return 400; no transcoding is performed. '
            'Discover /models on eligible endpoints. Ollama and legacy targets also verify speech capability and voice via /api/show. '
            'OpenAI-compatible targets validate the requested voice during synthesis. Both receive POST /audio/speech. '
            'Discovery defaults to 3 seconds and 1 MiB per response. '
            'Prefer the model/endpoint pair with the fewest shared Chat/STT/TTS/calibration reservations, then lowest total endpoint load. Rotate equally loaded model/endpoint pairs. Higher ranking and lower calibrated real_time_factor '
            'and ttfa_seconds for the exact model/voice break initial ties. Unknown metrics sort last. '
            'Selection/reservation is atomic in this process; no hard single-model lock, waiting queue or cross-worker accounting. '
            'Each explicit TTS endpoint uses its own optional Bearer credential and verified TLS; caller keys/cookies, redirects '
            'and upstream cookies are not forwarded. Explicitly configured routes require preinstalled models. '
            'WAV headers and first PCM frames are validated before success headers; audio streams without whole-response buffering. '
            'Ollama may use 0xffffffff WAV size placeholders. Headers and PCM are forwarded unchanged; clients must accept '
            'unknown-length streamed WAV. The response limit is 32 MiB; speech_timeout_seconds defaults to 120 for '
            'upstream operations/idle reads and waiting for first audio, not a total generation deadline. '
            'Failures after headers terminate the audio stream, never append JSON or change its status; monitoring marks them failed. '
            'All paths release the reservation after closing the upstream response. '
            'Provider error status and Retry-After are preserved; redirect and transport failures '
            'produce local JSON errors. Request logging stores only target/timing metadata, never input text or audio. '
            'Ollama speech currently requires Apple Silicon; the Compute proxy itself can run on Linux/Docker.'),
        openapi_extra={'requestBody': {'required': True, 'content': {'application/json': {
            'schema': {'type': 'object', 'additionalProperties': False, 'required': ['model', 'input'], 'properties': {
                'model': {'type': 'string', 'enum': ['small', 'smart']},
                'input': {'type': 'string', 'minLength': 1, 'maxLength': 4096},
                'voice': {'type': 'string', 'minLength': 1, 'maxLength': 256,
                          'description': 'Configured default voice when omitted.'},
                'response_format': {'type': 'string', 'const': 'wav', 'default': 'wav'},
                'speed': {'type': 'number', 'const': 1, 'default': 1},
                'stream_format': {'type': 'string', 'const': 'audio', 'default': 'audio'},
            }}, 'example': {'model': 'small', 'input': 'Hello from Compute.', 'voice': 'default', 'response_format': 'wav'},
        }}}},
        responses={
            200: {'description': 'Streamed PCM WAV, including unknown-size Ollama headers',
                  'content': {'audio/wav': {'schema': {'type': 'string', 'format': 'binary'}}}},
            **{status: {'description': description, 'content': {'application/json': {'schema': error}},
                        **({'headers': {'Retry-After': {'schema': {'type': 'string'},
                              'description': '1 for local unavailability; otherwise the upstream value.'}}}
                           if status in (429, 503) else {})}
               for status, description in {
                   400: 'Invalid model/input/voice or unsupported speech options; upstream rejection may also return 400.',
                   429: 'Upstream rate limit; Retry-After is preserved.',
                   502: 'Upstream redirect, connection failure, oversized error or invalid WAV before response headers.',
                   503: 'No eligible synthesis route, inactive transport or failed local Ollama setup. The error message describes the failed operation.',
                   504: 'Local model download, upstream operation or first-audio timeout before response headers.',
               }.items()},
        })
    install_realtime_routes(app, speech)
