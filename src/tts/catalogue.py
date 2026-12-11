"""Public TTS model descriptions and their bindings to local synthesis workers."""

from dataclasses import dataclass, field
from typing import Literal

from pydantic import BaseModel

from ..readiness import ModelReadiness
from ..shared.http.errors import ServiceError
from ..shared.http.model_list import ModelCard, ModelList
from .models import DEFAULT_MODEL_ALIAS, DEFAULT_VOICE_ALIASES, POCKET_VOICES
from .worker import MAX_AUDIO_BYTES, SAMPLE_RATE, SynthesisWorker

TTS_BASE = '/api/v1/compute/tts'
SPEECH_PATH = TTS_BASE + '/audio/speech'
RESPONSE_FORMATS = ('mp3', 'wav', 'pcm')
MAX_INPUT_CHARACTERS = 4096

EngineName = Literal['pocket-tts', 'chatterbox-multilingual', 'piper']
LanguageMode = Literal['voice', 'request', 'fixed']


class SpeechEndpoints(BaseModel):
    speech: str
    realtime_client_secrets: str
    realtime: str


class SpeechModelCard(ModelCard[str]):
    name: str
    readiness: ModelReadiness
    engine: EngineName
    task: Literal['text-to-speech'] = 'text-to-speech'
    is_default: bool
    aliases: list[str]
    voices: dict[str, str]
    default_voice: str | None
    default_voice_aliases: tuple[str, ...]
    languages: dict[str, str]
    language_mode: LanguageMode
    voice_languages: dict[str, str]
    default_language: str | None
    loaded: bool
    loaded_language: str | None
    response_formats: tuple[str, ...] = RESPONSE_FORMATS
    default_response_format: str = RESPONSE_FORMATS[0]
    sample_rate_hz: int = SAMPLE_RATE
    channels: Literal[1] = 1
    pcm_encoding: Literal['s16le'] = 's16le'
    speed: Literal[1] = 1
    stream_format: Literal['audio'] = 'audio'
    max_input_characters: int = MAX_INPUT_CHARACTERS
    max_wav_bytes: int = MAX_AUDIO_BYTES
    endpoints: SpeechEndpoints


class SpeechModelList(ModelList[str]):
    data: list[SpeechModelCard]


@dataclass
class SynthesisRoute:
    id: str
    name: str
    engine: EngineName
    worker: SynthesisWorker
    voices: dict[str, str]
    default_voice: str
    languages: dict[str, str]
    language_mode: LanguageMode
    default_language: str | None
    loaded: bool
    voice_languages: dict[str, str] = field(default_factory=dict)
    loaded_language: str | None = None
    missing_voices: set[str] = field(default_factory=set)

    def card(self, default_model, endpoints, readiness):
        default = self.id == default_model
        default_voice = self.default_voice if self.default_voice in self.voices else None
        return SpeechModelCard(
            id=self.id, name=self.name, engine=self.engine, is_default=default, readiness=readiness,
            aliases=[DEFAULT_MODEL_ALIAS] if default else [], voices=self.voices,
            default_voice=default_voice, default_voice_aliases=DEFAULT_VOICE_ALIASES if default_voice else (),
            languages=self.languages, language_mode=self.language_mode, voice_languages=self.voice_languages,
            default_language=self.default_language, loaded=self.loaded, loaded_language=self.loaded_language,
            endpoints=endpoints,
        )

    def resolve(self, requested, language):
        default = requested is None or requested in DEFAULT_VOICE_ALIASES
        voice = self.default_voice if default else requested
        if not isinstance(voice, str) or voice not in self.voices:
            if default or isinstance(voice, str) and voice in self.missing_voices:
                raise ServiceError(503, 'voice_unavailable', f'The configured voice {voice} is unavailable.')
            raise ServiceError(400, 'invalid_voice', 'Choose a voice ID listed for the selected synthesis model.')
        if self.language_mode == 'request':
            lang = self.default_language if language is None else language
            if not isinstance(lang, str) or lang not in self.languages:
                raise ServiceError(400, 'invalid_language', 'Choose a language code listed for the selected model.')
            return self.worker, (voice, lang), f'{self.id}/{lang}/{voice}'
        if language is not None:
            raise ServiceError(400, 'unsupported_speech_option', 'This model determines the language from its voice.')
        if self.engine == 'pocket-tts':
            return self.worker, voice, f'{self.id}/{POCKET_VOICES[voice]}/{voice}'
        return self.worker, (self.id.removeprefix('piper/'), int(voice)), f'{self.id}/{voice}'
