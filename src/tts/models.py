"""Public model identifiers accepted by speech synthesis and Realtime narration."""

import re
from enum import StrEnum
from typing import Annotated

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator

PIPER_NAME = re.compile(r'[A-Za-z0-9][A-Za-z0-9_.-]{0,119}')
PiperName = Annotated[str, StringConstraints(pattern='^' + PIPER_NAME.pattern + '$')]
CHATTERBOX_MODEL = 'chatterbox-multilingual'
CHATTERBOX_VOICE_NAME = re.compile(r'[A-Za-z0-9][A-Za-z0-9_-]{0,79}')
ChatterboxVoice = Annotated[str, StringConstraints(pattern='^' + CHATTERBOX_VOICE_NAME.pattern + '$')]
DEFAULT_MODEL_ALIAS = 'tts-1'
DEFAULT_VOICE_ALIASES = ('default', 'marin', 'alloy')
SpeechModelID = Annotated[str, StringConstraints(pattern=rf'^(pocket-tts|{CHATTERBOX_MODEL}|{DEFAULT_MODEL_ALIAS}|piper/{PIPER_NAME.pattern})$')]

DEFAULT_REALTIME_VOICE = 'marin'
# Preset embeddings and the language checkpoint used to produce them.
POCKET_VOICES = {
    'juergen': 'german', 'alba': 'english', 'anna': 'english', 'marius': 'english',
    'cosette': 'english', 'javert': 'english', 'estelle': 'french', 'giovanni': 'italian',
    'lola': 'spanish', 'rafael': 'portuguese', 'daan': 'dutch',
}

POCKET_LANGUAGE_CODES = {
    'german': 'de', 'english': 'en', 'french': 'fr', 'italian': 'it',
    'spanish': 'es', 'portuguese': 'pt', 'dutch': 'nl',
}


class ChatterboxLanguage(StrEnum):
    Arabic = 'ar'
    Danish = 'da'
    German = 'de'
    Greek = 'el'
    English = 'en'
    Spanish = 'es'
    Finnish = 'fi'
    French = 'fr'
    Hebrew = 'he'
    Hindi = 'hi'
    Italian = 'it'
    Japanese = 'ja'
    Korean = 'ko'
    Malay = 'ms'
    Dutch = 'nl'
    Norwegian = 'no'
    Polish = 'pl'
    Portuguese = 'pt'
    Russian = 'ru'
    Swedish = 'sv'
    Swahili = 'sw'
    Turkish = 'tr'
    Chinese = 'zh'


class SynthesisSettings(BaseModel):
    model_config = ConfigDict(extra='forbid')
    enabled: bool = True
    pocket_enabled: bool = True
    chatterbox_enabled: bool = False
    chatterbox_language: ChatterboxLanguage = ChatterboxLanguage.German
    chatterbox_voice: ChatterboxVoice = 'builtin'
    default_model: SpeechModelID = 'pocket-tts'
    piper_models: dict[PiperName, Annotated[int, Field(strict=True, ge=0, le=65535)]] = Field(default_factory=dict)
    voices: list[str] = Field(default_factory=lambda: list(POCKET_VOICES), min_length=1, max_length=len(POCKET_VOICES))
    default_voice: str = 'juergen'

    @model_validator(mode='after')
    def validate_voices(self):
        if len(set(self.voices)) != len(self.voices) or set(self.voices) - POCKET_VOICES.keys():
            raise ValueError('Choose distinct voices from the Pocket TTS catalogue.')
        if self.default_voice not in self.voices:
            raise ValueError('Enable the default voice.')
        if self.default_model not in self.model_ids():
            raise ValueError('Select an enabled synthesis model as the default.')
        return self

    def model_ids(self):
        models = ['pocket-tts'] if self.pocket_enabled else []
        if self.chatterbox_enabled:
            models.append(CHATTERBOX_MODEL)
        return models + ['piper/' + name for name in self.piper_models]
