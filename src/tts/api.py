"""OpenAI-compatible speech generation and Builder Realtime narration."""

from fastapi import Request
from fastapi.responses import Response
from pydantic import TypeAdapter

from ..shared.http.errors import ServiceError
from ..shared.http.upstream import InferenceErrorResponse, proxy_error
from .catalogue import MAX_INPUT_CHARACTERS, RESPONSE_FORMATS, SPEECH_PATH, TTS_BASE, SpeechEndpoints, SpeechModelCard, SpeechModelList
from .models import ChatterboxLanguage, SpeechModelID
from .realtime import CLIENT_SECRETS, REALTIME, install_realtime_routes


def install_speech_routes(app, speech):
    def endpoints(request):
        prefix = request.scope.get('root_path', '').rstrip('/')
        return SpeechEndpoints(speech=prefix + SPEECH_PATH, realtime_client_secrets=prefix + CLIENT_SECRETS,
                               realtime=prefix + REALTIME)

    @app.get(TTS_BASE + '/models', tags=['Speech synthesis'], operation_id='compute__tts_models')
    async def speech_models(request: Request, response: Response) -> SpeechModelList:
        """Discover enabled synthesis models, engines, voices, languages, defaults, readiness, audio capabilities and inference paths.
        Discovery reads metadata without loading weights. An enabled Chatterbox model remains listed with unavailable readiness when its runtime is missing."""
        response.headers['Cache-Control'] = 'no-store'
        return SpeechModelList(data=speech.catalogue(endpoints(request)))

    @app.get(TTS_BASE + '/models/{model_id:path}', tags=['Speech synthesis'], operation_id='compute__tts_model',
             responses={404: {'model': InferenceErrorResponse, 'description': 'Unknown or unavailable synthesis model.'}})
    async def speech_model(model_id: str, request: Request, response: Response) -> SpeechModelCard:
        """Retrieve one advertised synthesis model by canonical ID, including piper/<name>, or by its tts-1 alias."""
        try:
            route = speech.configured_route(model_id)
            if route.voices:
                response.headers['Cache-Control'] = 'no-store'
                return speech.model_card(route, endpoints(request))
        except ServiceError:
            pass
        error = proxy_error(404, 'model_not_found', 'The requested synthesis model is unavailable.')
        error.headers['Cache-Control'] = 'no-store'
        return error

    for path, operation, formats in (
        (SPEECH_PATH, 'compute__tts_speech', list(RESPONSE_FORMATS)),
        ('/v1/audio/speech', 'compute__audio_speech', list(RESPONSE_FORMATS)),
        ('/api/v1/compute/speech', 'compute__speech', ['wav']),
    ):
        properties = {
            'model': {**TypeAdapter(SpeechModelID).json_schema(), 'description': 'Enabled TTS model ID or tts-1 for the configured default.'},
            'input': {'type': 'string', 'minLength': 1, 'maxLength': MAX_INPUT_CHARACTERS},
            'language': {'type': 'string', 'enum': [lang.value for lang in ChatterboxLanguage],
                         'description': 'Optional Brain extension for Chatterbox Multilingual. Omit for the configured language.'},
            'voice': {'type': 'string', 'description': 'Pocket TTS voice name, Piper speaker ID as a string, or Chatterbox builtin or reference voice name. Omit or use default, marin or alloy for the configured default.'},
            'response_format': {'type': 'string', 'enum': formats, 'default': formats[0]},
            'speed': {'type': 'number', 'const': 1, 'default': 1},
            'stream_format': {'type': 'string', 'const': 'audio', 'default': 'audio'},
        }
        media = {'wav': 'audio/wav', 'pcm': 'audio/pcm', 'mp3': 'audio/mpeg'}
        app.add_api_route(path, speech.post, methods=['POST'], response_class=Response, operation_id=operation,
            tags=['Services'], summary='Generate speech with a local synthesis model',
            description='Return locally synthesized audio. WAV and raw PCM stream at 24 kHz, mono, signed 16-bit '
                        'little-endian. WAV headers use unknown lengths. Generation is bounded to 32 MiB of WAV audio. '
                        'Each engine caches its model in an isolated worker process. A worker crash or audio timeout '
                        'ends the request. The next request can start a fresh worker. A WAV or PCM stream that has '
                        'already sent audio ends early on failure.',
            openapi_extra={'requestBody': {'required': True, 'content': {'application/json': {'schema': {
                'type': 'object', 'additionalProperties': False, 'required': ['model', 'input'], 'properties': properties}}}}},
            responses={200: {'description': 'Generated audio bytes', 'content': {
                media[f]: {'schema': {'type': 'string', 'format': 'binary'}} for f in formats}},
                **{code: {'model': InferenceErrorResponse, 'description': meaning} for code, meaning in {
                    400: 'Invalid model, text, voice or option.', 413: 'Generated audio exceeds the limit.',
                    500: 'Generation failed.', 503: 'Service disabled, model unavailable, synthesis worker stopped or encoding failed.',
                    504: 'Timed out waiting for local audio.'}.items()}})
    return install_realtime_routes(app, speech)
