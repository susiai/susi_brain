"""OpenAI-compatible speech-to-text routes."""

from ..api import register_service_route
from ..config import MODEL_ALIASES
from .audio_service import VoiceTranscription


def install_transcription_routes(app, chat):
    audio = {"required": False, "content": {"multipart/form-data": {"schema": {
        "type": "object", "required": ["file"], "properties": {
            "file": {"type": "string", "format": "binary", "description": "Audio file bytes. Local Whisper decodes FFmpeg-supported containers, including WAV, MP3, M4A, OGG, FLAC and browser WebM/MP4 recordings."},
            "model": {"type": "string", "enum": list(MODEL_ALIASES), "default": "small"},
        },
    }}}}
    register_service_route(app, "/v1/audio/transcriptions", VoiceTranscription(chat).post, "POST", "compute__transcription_0",
             "Transcribe an audio file. Both public model IDs share all enabled managed transcription routes and "
             "their scoped credentials. The proxy rotates equally loaded model/endpoint pairs. An empty or unavailable pool returns 503. Without a managed STT fleet, "
             "the aliases use compute.builtin_transcription (default tiny and base Whisper). "
             "Provider uploads are limited to 25 MB. The response contains transcript text.", body=audio,
             responses={
                 200: {"description": "Transcript in the original spoken language",
                       "content": {"application/json": {"schema": {"type": "object",
                           "properties": {"text": {"type": "string"}}}, "example": {"text": "Hello."}}}},
                 400: {"description": "Missing audio or unknown public model"},
                 401: {"description": "The selected provider requires valid credentials"},
                 413: {"description": "Remote transcription file exceeds 25 MB"},
                 429: {"description": "Upstream transcription rate limit",
                       "headers": {"Retry-After": {"schema": {"type": "string"}}}},
                 502: {"description": "Cloud redirect, connection failure or invalid JSON"},
                 503: {"description": "No eligible configured transcription target", "headers": {"Retry-After": {"schema": {"type": "string"}}}},
                 504: {"description": "Remote transcription timed out"},
                 "default": {"description": "Upstream transcription error",
                             "content": {"application/json": {"schema": {}}}},
             })
