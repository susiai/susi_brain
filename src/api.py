"""Register computational services as FastAPI endpoints."""

from typing import Literal

from fastapi.responses import JSONResponse
from pydantic import BaseModel
from .config import MODEL_ALIASES, ModelAlias

PREFIX = "/api/v1/compute"


class PublicModel(BaseModel):
    id: ModelAlias
    object: Literal['model'] = 'model'
    created: int = 0
    owned_by: str = 'susi-brain'


class ModelList(BaseModel):
    object: Literal['list'] = 'list'
    data: list[PublicModel]


def register_service_route(app, path, handler, method, name, description, *, body=None, responses=None, optional_auth=False):
    operation = {}
    if optional_auth:
        operation["security"] = [{}]
    if body:
        operation["requestBody"] = body
    app.add_api_route(
        path, handler, methods=[method],
        operation_id=name, summary=description.split(". ")[0], description=description,
        tags=["Services"], openapi_extra=operation,
        responses={200: {"description": "Service response", "content": {"application/json": {"schema": {}}}},
                   400: {"description": "Invalid input", "content": {"application/json": {"schema": {}}}},
                   403: {"description": "The server boundary rejects traversal and symlinks", "content": {"application/problem+json": {"schema": {"$ref": "#/components/schemas/Problem"}}}},
                   404: {"description": "Resource not found", "content": {"application/json": {"schema": {}}}},
                   500: {"description": "Service failure",
                         "content": {"application/json": {"schema": {"type": "object"}},
                                     "application/problem+json": {"schema": {"$ref": "#/components/schemas/Problem"}}}},
                   **(responses or {})},
    )


def json_body(properties, *, required=(), example=None):
    schema = {"type": "object", "properties": properties}
    if required:
        schema["required"] = list(required)
    content = {"schema": schema}
    if example is not None:
        content["example"] = example
    return {"required": False, "content": {"application/json": content}}


def install_shared_routes(app, chat):
    """Register the public model catalogue, shared connection counts and file routes."""
    from .share_service import FileResource, SearchResource

    files = FileResource()

    @app.get('/v1/models', tags=['Services'], operation_id='compute__public_models')
    async def public_models() -> ModelList:
        """List the two stable client model IDs. The catalogue is independent of provider availability."""
        return ModelList(data=[PublicModel(id=alias) for alias in MODEL_ALIASES])

    @app.get(PREFIX + "/chat/connections", operation_id="compute__chat_connections", tags=["Services"],
             responses={200: {"description": "Current process-local chat and audio reservations", "content": {"application/json": {
                 "schema": {"type": "object", "required": ["storage", "active_connections", "endpoints"], "properties": {
                     "storage": {"type": "string", "const": "process-local"},
                     "active_connections": {"type": "integer", "minimum": 0},
                     "endpoints": {"type": "array", "items": {"type": "object",
                         "required": ["id", "url", "active_connections", "models"], "properties": {
                             "id": {"type": "string"}, "url": {"type": "string"},
                             "active_connections": {"type": "integer", "minimum": 0},
                             "models": {"type": "object", "additionalProperties": {"type": "integer", "minimum": 1}},
                         }}},
                 }}}}}})
    async def connections():
        """Read shared Chat/STT/TTS reservations per endpoint and concrete model without upstream calls. Counts include connecting/waiting requests, JSON responses, SSE/WAV upstream lifetimes and calibration checks. Chat releases on [DONE] without waiting for upstream EOF or client draining; otherwise cleanup releases on completion, error, timeout, cancellation or disconnect. WAV releases after streaming cleanup. Discovery, idle pooled sockets and ordinary metadata reads are excluded. Selection/reservation is atomic after discovery. Calibration checks reserve for the whole check, including sequential forms calls or availability metadata. Chat and speech selection share endpoint load. Empty endpoints have zero and an empty models dictionary. Counters are process-local, start at zero and are not shared between workers. IDs match calibration endpoint IDs; no credentials are exposed. The historical chat/connections path also covers managed transcription and synthesis endpoints."""
        return JSONResponse(chat.routing.snapshot(), headers={"Cache-Control": "no-store"})

    search = json_body({
        "file": {"type": "string"}, "query": {"type": "string"}, "max_rerank": {"type": "integer"},
    }, required=("file", "query"), example={"file": "documents.jsonl", "query": "hello", "max_rerank": 5})
    register_service_route(app, PREFIX + "/data/search", SearchResource().post, "POST", "compute__search_0",
             "Search a JSONL file. Case-insensitive all-word matching on text_t; "
             "returns matching JSON objects in file order, limited by max_rerank when supplied.", body=search,
             responses={400: {"description": "Invalid JSON input"}, 404: {"description": "File not found"}})

    upload = {"required": False, "content": {"multipart/form-data": {"schema": {
        "type": "object", "required": ["file"], "properties": {"file": {"type": "string", "format": "binary"}},
    }}}}
    for method, description in (
        ("GET", "Read a file or list a directory. index.json returns directory metadata."),
        ("POST", "Upload a file. Requires the SUSI Bearer key. "
                 "Returns HTTP 200 with a JSON status field of 201."),
        ("DELETE", "Delete a file. Requires the SUSI Bearer key. "
                   "File deletion is currently unavailable and returns HTTP 500."),
    ):
        register_service_route(app, PREFIX + "/data/{req_path:path}", getattr(files, method.lower()), method,
                 f"compute__file_{method.lower()}_0", description,
                 body=upload if method == "POST" else None,
                 responses={**({200: {"description": "File bytes, HTML directory listing or JSON index",
                                      "content": {"application/octet-stream": {"schema": {"type": "string", "format": "binary"}},
                                                  "text/html": {"schema": {"type": "string"}}, "application/json": {"schema": {}}}},
                                206: {"description": "Requested byte range"}, 304: {"description": "File unchanged"},
                                416: {"description": "Invalid byte range"}} if method == "GET" else
                               {401: {"description": "Invalid or missing SUSI Bearer token", "content": {"application/problem+json": {"schema": {"$ref": "#/components/schemas/Problem"}}}}})})
