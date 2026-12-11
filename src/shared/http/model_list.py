"""OpenAI model-list response shape shared by service-specific discovery routes."""

from typing import Generic, Literal, TypeVar

from pydantic import BaseModel

ModelID = TypeVar('ModelID', bound=str)


class ModelCard(BaseModel, Generic[ModelID]):
    id: ModelID
    object: Literal['model'] = 'model'
    created: int = 0
    owned_by: str = 'susi-brain'


class ModelList(BaseModel, Generic[ModelID]):
    object: Literal['list'] = 'list'
    data: list[ModelCard[ModelID]]

    @classmethod
    def from_ids(cls, ids):
        return cls(data=[{'id': name} for name in ids])
