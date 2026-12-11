"""Register computational services as FastAPI endpoints."""

from fastapi.responses import JSONResponse
from .shared.http.responses import problem_responses

PREFIX = "/api/v1/compute"


def register_service_route(app, path, handler, method, name, description, *,
                           body=None, responses=None, optional_auth=False, parameters=()):
    operation = {}
    if optional_auth:
        operation["security"] = [{}]
    if body:
        operation["requestBody"] = body
    if parameters:
        operation["parameters"] = parameters
    app.add_api_route(
        path, handler, methods=[method],
        operation_id=name, summary=description.split(". ")[0], description=description,
        tags=["Services"], openapi_extra=operation,
        responses=responses,
    )


def json_body(properties, *, required=(), example=None):
    schema = {"type": "object", "properties": properties}
    if required:
        schema["required"] = list(required)
    content = {"schema": schema}
    if example is not None:
        content["example"] = example
    return {"required": bool(required), "content": {"application/json": content}}


def install_shared_routes(app, chat):
    """Register shared connection counts and file routes."""
    from .share_service import FileResource, SearchResource

    files = FileResource()

    @app.get(PREFIX + "/chat/connections", operation_id="compute__chat_connections", tags=["Services"],
             responses={200: {"description": "Current process-local provider reservations", "content": {"application/json": {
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
        """Read process-local provider reservations for chat and calibration.

        Counts span selection through completion or streaming cleanup. Chat releases its
        reservation at `[DONE]`. Idle sockets and discovery calls are excluded.
        Endpoint IDs match those in calibration results. Reading counts makes no provider calls.
        """
        return JSONResponse(chat.routing.snapshot(), headers={"Cache-Control": "no-store"})

    file_access = problem_responses(401, 403)
    file_access[401]["headers"] = {"WWW-Authenticate": {"schema": {"type": "string"}}}
    message = {"type": "string"}
    error = {"type": "object", "required": ["error"], "properties": {"error": message}}

    def json_response(description, schema):
        return {"description": description, "content": {"application/json": {"schema": schema}}}

    def mutation_result(status):
        return json_response("File operation completed", {"type": "object", "required": ["message", "status"],
                             "properties": {"message": message, "status": {"type": "integer", "const": status}}})

    write_failure = problem_responses(500)[500]
    write_failure["content"]["application/json"] = {"schema": error}
    search = json_body({
        "file": {"type": "string", "minLength": 1}, "query": {"type": "string"},
        "max_rerank": {"type": ["integer", "null"], "minimum": 0},
    }, required=("file", "query"), example={"file": "documents.jsonl", "query": "hello", "max_rerank": 5})
    register_service_route(app, PREFIX + "/data/search", SearchResource().post, "POST", "compute__search_0",
             "Search a JSONL file. Match all query words against text_t case-insensitively. "
             "Return matching JSON objects in file order, up to the non-negative max_rerank limit. "
             "Each scanned line must contain a JSON object with a text_t string. Protected files require the SUSI Bearer key.",
             body=search, optional_auth=True,
             responses={**file_access, 200: json_response("Matching documents in file order",
                                                          {"type": "array", "items": {"type": "object",
                                                           "required": ["text_t"], "properties": {"text_t": message}}}),
                        400: json_response("Invalid search fields or malformed JSON Lines data", error),
                        404: json_response("File not found", error)})

    upload = {"required": True, "content": {"multipart/form-data": {"schema": {
        "type": "object", "required": ["file"], "properties": {"file": {"type": "string", "format": "binary"}},
    }}}}
    path = PREFIX + "/data/{req_path:path}"
    binary = {"schema": {"type": "string", "format": "binary"}}
    upload_error = json_response("Missing upload, malformed multipart data or invalid target", {"oneOf": [message, error]})
    upload_error["content"].update(problem_responses(400)[400]["content"])
    register_service_route(
        app, path, files.get, "GET", "compute__file_get_0",
        "Read a file or list a directory. A missing index.json lists its parent directory. "
        "Listings omit symlinks and private storage. The protected directory requires the SUSI Bearer key.",
        optional_auth=True, parameters=[
            {"in": "header", "name": name, "schema": message, "description": description}
            for name, description in (
                ("Range", "Request byte ranges from a regular file, for example bytes=0-99."),
                ("If-Range", "Apply the range only if this ETag or last modification date matches."),
                ("If-None-Match", "Return 304 when the stored file matches this ETag."),
                ("If-Modified-Since", "Return 304 when the stored file has not changed since this HTTP date."),
            )
        ], responses={
            **file_access,
            404: json_response("File or directory not found", message),
            200: {"description": "File bytes, HTML directory listing or JSON index", "content": {
                "*/*": binary,
                "text/html": {"schema": {"type": "string"}}, "application/json": {"schema": {}},
            }},
            206: {"description": "Requested byte ranges", "content": {"*/*": binary}},
            304: {"description": "File unchanged"},
            400: {"description": "Malformed Range header", "content": {"text/plain": {"schema": message}}},
            416: {"description": "Byte range outside the file", "headers": {"Content-Range": {"schema": message}}},
        },
    )
    register_service_route(
        app, path, files.post, "POST", "compute__file_post_0",
        "Upload a file. Requires the SUSI Bearer key. Returns HTTP 200 with a JSON status field of 201.",
        body=upload, responses={**file_access, 200: mutation_result(201),
                                400: upload_error,
                                500: write_failure},
    )
    register_service_route(
        app, path, files.delete, "DELETE", "compute__file_delete_0",
        "Delete a file. Requires the SUSI Bearer key. Returns HTTP 200 after retaining the last deleted contents "
        "in private history and pruning empty parent directories. Missing files and directory targets return 404.",
        responses={**file_access, 200: mutation_result(200), 404: json_response("File not found", message),
                   500: write_failure},
    )
