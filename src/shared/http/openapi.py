"""Publish the correlation headers and error responses shared by native HTTP routes."""

from threading import Lock

from .responses import PROBLEM_SCHEMA

REQUEST_ID = {
    "name": "X-Request-ID", "in": "header", "required": False,
    "description": "Supply a correlation ID to trace this request. Brain replaces missing or invalid IDs with a UUID.",
    "schema": {"type": "string", "pattern": "^[A-Za-z0-9._-]{1,64}$"},
}
REQUEST_ID_HEADER = {"description": "The accepted or generated request correlation ID.", "schema": {"type": "string"}}


def install_openapi(app, default_errors):
    generate = app.openapi
    lock = Lock()
    documented = None

    def openapi():
        nonlocal documented
        with lock:
            schema = generate()
            if schema is not documented:
                document_routes(schema, default_errors)
                documented = schema
            return schema

    app.openapi = openapi


def document_routes(schema, default_errors):
    schema["security"] = []
    components = schema.setdefault("components", {})
    components.setdefault("schemas", {})["Problem"] = PROBLEM_SCHEMA
    components.setdefault("parameters", {})["RequestID"] = REQUEST_ID
    components.setdefault("headers", {})["RequestID"] = REQUEST_ID_HEADER
    responses = components.setdefault("responses", {})
    header_ref = "#/components/headers/RequestID"
    for status, response in default_errors.items():
        responses[f"Problem{status}"] = {**response, "headers": {"X-Request-ID": {"$ref": header_ref}}}

    for methods in schema["paths"].values():
        for operation in methods.values():
            parameters = operation.setdefault("parameters", [])
            if not any(p.get("in") == "header" and p.get("name", "").lower() == "x-request-id" for p in parameters):
                parameters.append({"$ref": "#/components/parameters/RequestID"})
            for status, response in operation["responses"].items():
                if status.isdecimal() and response == default_errors.get(int(status)):
                    operation["responses"][status] = {"$ref": f"#/components/responses/Problem{status}"}
                else:
                    response.setdefault("headers", {})["X-Request-ID"] = {"$ref": header_ref}
