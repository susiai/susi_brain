"""Public transcription model IDs and the persisted set to load on startup."""

import re
from typing import Annotated, Literal

from pydantic import AfterValidator, BaseModel, Field, RootModel, model_validator

ENGINE_NAME = re.compile(r'[a-z][a-z0-9_-]{0,47}')
MODEL_COMPONENT = re.compile(r'[A-Za-z0-9][A-Za-z0-9_.-]{0,119}')
CHECKPOINT_NAME = re.compile(r'[A-Za-z0-9][A-Za-z0-9_.-]{0,119}\.pt')
VOSK_NAME = re.compile(r'vosk/[A-Za-z0-9][A-Za-z0-9_.-]{0,119}')


def valid_extension_id(name):
    parts = name.split('/')
    return (len(name) <= 256 and len(parts) > 1 and ENGINE_NAME.fullmatch(parts[0])
            and all(MODEL_COMPONENT.fullmatch(part) for part in parts[1:]))


def model_id(name: str):
    if not MODEL_COMPONENT.fullmatch(name) and not valid_extension_id(name):
        raise ValueError('Choose a model ID from a local transcription engine.')
    return name


class TranscriptionModels(RootModel[list[Annotated[str, AfterValidator(model_id)]]]):
    @model_validator(mode='after')
    def distinct(self):
        if len(set(self.root)) != len(self.root):
            raise ValueError('Each transcription model must appear once.')
        return self


class TranscriptionLoadStatus(BaseModel):
    loaded: list[str]
    errors: dict[str, str] = Field(description='Most recent model load failures, cleared on retry or a successful selection change.')
    loading: str | None
    progress: dict[str, Literal['queued', 'loading', 'staged']] = Field(
        description='Active restore or selection change by model ID. Staged weights await the atomic configuration save.')
