"""Bounded provider responses and OpenAI-compatible proxy errors."""

from fastapi.responses import JSONResponse

MAX_MODELS_BYTES = 1024 * 1024
MAX_RESPONSE_BYTES = 8 * 1024 * 1024


def proxy_error(status, code, message):
    return JSONResponse({"error": {
        "message": message,
        "type": "invalid_request_error" if status < 500 else "server_error",
        "param": "model" if code == "invalid_model" else None,
        "code": code,
    }}, status_code=status, headers={"Retry-After": "1"} if status == 503 else None)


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
