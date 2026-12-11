"""OpenAI-compatible speech-to-text routes."""

from fastapi import Response

from ..api import register_service_route
from ..shared.http.model_list import ModelList
from ..shared.http.upstream import InferenceErrorResponse
from .audio_service import FORMATS


def install_transcription_routes(app, service):
    base = '/api/v1/compute/stt'

    @app.get(base + '/models', tags=['Transcription'], operation_id='compute__stt_models')
    async def loaded_models(response: Response) -> ModelList[str]:
        """List successfully loaded speech-to-text models by their exact request ID."""
        response.headers['Cache-Control'] = 'no-store'
        return ModelList.from_ids(service.registry.loaded)

    audio = {"required": True, "content": {"multipart/form-data": {"schema": {
        "type": "object", "required": ["file", "model"], "properties": {
            "file": {"type": "string", "format": "binary", "description": "Audio up to 25 MiB in an FFmpeg-supported container. The decoded duration limit defaults to 600 seconds."},
            "model": {"type": "string", "description": "Exact ID returned by GET /api/v1/compute/stt/models."},
            "language": {"type": "string", "description": "Input language code. Supplying the spoken language skips automatic language detection in multilingual Whisper models."},
            "prompt": {"type": "string", "description": "Optional text to guide transcription."},
            "temperature": {"type": "number", "minimum": 0, "maximum": 1, "default": 0},
            "response_format": {"type": "string", "enum": list(FORMATS), "default": "json"},
            "timestamp_granularities[]": {"type": "array", "items": {"type": "string", "enum": ["segment", "word"]},
                                         "description": "Use with verbose_json. Defaults to segment timestamps."},
        },
    }}}}
    transcript = {"description": "Transcript in the original spoken language", "content": {
        "application/json": {"schema": {"type": "object", "required": ["text"], "properties": {
            "text": {"type": "string"}, "task": {"type": "string"}, "language": {"type": "string"},
            "duration": {"type": "number"}, "segments": {"type": "array", "items": {"type": "object"}},
            "words": {"type": "array", "items": {"type": "object"}},
        }}, "example": {"text": "Hello."}},
        **{media: {"schema": {"type": "string"}} for media in ("text/plain", "application/x-subrip", "text/vtt")},
    }}
    errors = {400: "Missing file, invalid model ID, undecodable audio or unsupported transcription option.",
              408: "The upload exceeded its deadline.",
              413: "Audio exceeds 25 MiB, multipart overhead exceeds 64 KiB, decoded audio is too long or transcript exceeds 16 MiB.",
              429: "All transcription slots are occupied or the queue deadline expired.",
              499: "The client disconnected before transcription completed.",
              503: "The configured transcription model is unavailable or its worker stopped.",
              504: "The transcription deadline expired. The next request can reload the worker."}
    responses = {code: {"description": detail, "model": InferenceErrorResponse} for code, detail in errors.items()}
    for code in (429, 503):
        responses[code]["headers"] = {"Retry-After": {"schema": {"type": "string", "const": "1"}}}
    for path, operation in [('/v1/audio/transcriptions', 'compute__transcription_0'),
                            (base + '/audio/transcriptions', 'compute__stt_transcriptions')]:
        register_service_route(app, path, service.post, "POST", operation,
             "Transcribe audio with the specified resident model. Whisper supports all listed options. "
             "Vosk uses its model language and accepts no language, prompt or temperature override.",
             body=audio, responses={200: transcript, **responses})
