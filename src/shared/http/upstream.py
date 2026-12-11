"""Bounded provider responses and OpenAI-compatible proxy errors."""

from fastapi.responses import JSONResponse
from pydantic import BaseModel

from .responses import problem_responses

MAX_MODELS_BYTES = 1024 * 1024
MAX_RESPONSE_BYTES = 8 * 1024 * 1024


class InferenceError(BaseModel):
    message: str
    type: str
    param: str | None
    code: str


class InferenceErrorResponse(BaseModel):
    error: InferenceError


def inference_responses(success, errors):
    """Describe the successful media types and both local and provider errors."""
    details = {
        401: "Provider credentials are missing or invalid.",
        403: "The provider denied the inference request.",
        429: "The provider rate-limited the request.",
        "4XX": "The provider rejected the request.",
        "5XX": "The provider reported a server error.",
        **errors,
    }
    # The same status can come from our HTTP framework or from the inference provider.
    responses = problem_responses(400, 404, 405, 422, 500)
    for status, description in details.items():
        responses.setdefault(status, {})["description"] = description
    for response in responses.values():
        response["model"] = InferenceErrorResponse
        response["headers"] = {"Retry-After": {"schema": {"type": "string"}, "description":
            "Forwarded when supplied by the provider. Brain sends 1 for local service unavailability."}}
    return {200: success, "2XX": success, **responses}


def proxy_error(status, code, message):
    body = InferenceErrorResponse(error=InferenceError(
        message=message, type="invalid_request_error" if status < 500 else "server_error",
        param="model" if code == "invalid_model" else None, code=code,
    ))
    return JSONResponse(body.model_dump(), status_code=status, headers={"Retry-After": "1"} if status == 503 else None)


def provider_error(response):
    error = proxy_error(response.status_code, 'upstream_error', 'The inference service rejected the request.')
    if response.headers.get('Retry-After') is not None:
        error.headers['Retry-After'] = response.headers['Retry-After']
    return error


async def bounded_body(response, limit):
    content = bytearray()
    async for chunk in response.aiter_bytes():
        if len(content) + len(chunk) > limit:
            raise ValueError("The upstream response exceeds its size limit.")
        content.extend(chunk)
    return bytes(content)
