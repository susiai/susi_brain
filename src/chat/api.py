"""OpenAI-compatible chat completion routes."""

from ..api import json_body, register_service_route
from .chat_access import CHAT_COMPLETIONS_PATH


def install_chat_routes(app, chat):
    chat_body = json_body({
        "messages": {"type": "array", "items": {"type": "object"}},
        "model": {"type": "string", "enum": ["smart", "small"]},
        "temperature": {"type": "number"},
        "max_tokens": {"type": "integer"},
        "stream": {"type": "boolean", "default": False},
        "stream_options": {"type": "object", "properties": {
            "include_usage": {"type": "boolean", "description": "Request final upstream token usage; provider support is required."},
        }},
        "reasoning_effort": {"type": "string", "description": "Passed through. The local chat uses medium for Thinking on and none for off; supported values depend on the provider/model."},
        "reasoning": {"type": "object", "description": "Passed-through provider reasoning options. The local chat sets enabled to the Thinking toggle.",
                      "properties": {"enabled": {"type": "boolean"}}},
        "chat_template_kwargs": {"type": "object", "description": "Passed-through local-server template options. The local chat sets enable_thinking to the Thinking toggle.",
                                 "properties": {"enable_thinking": {"type": "boolean"}}},
    }, required=("messages", "model"),
                     example={"model": "small", "messages": [{"role": "user", "content": "Hello"}]})
    proxy_error = {"type": "object", "required": ["error"], "properties": {"error": {
        "type": "object", "required": ["message", "type", "param", "code"], "properties": {
            "message": {"type": "string"}, "type": {"type": "string"},
            "param": {"type": ["string", "null"]}, "code": {"type": "string"},
        },
    }}}
    register_service_route(app, CHAT_COMPLETIONS_PATH, chat.post, "POST", "compute__chat_0",
             "Send a chat completion using small or smart. Discover eligible provider models, reserve the least busy "
             "model and endpoint, then use configured quality rank (smart), measured speed and rotation to break ties. "
             "Forward chat options, including tools, thinking and streaming. The model in successful JSON responses and "
             "all SSE data objects is the requested alias. Choices and upstream usage are retained. "
             "Concrete models and targets are visible in operator monitoring. Provider errors preserve HTTP status and Retry-After. "
             "Discovery defaults to 3 seconds per provider and the response limit is 8 MiB. A stream ends at [DONE] "
             "or disconnect. Failures after headers terminate the stream and release its reservation.",
             body=chat_body, responses={
                 200: {"description": "Chat completion or streamed chunks with a public model ID", "content": {
                     "application/json": {"schema": {"type": "object"}},
                     "text/event-stream": {"schema": {"type": "string"}},
                 }},
                 **{status: {"description": detail, "content": {"application/json": {"schema": proxy_error}},
                             **({"headers": {"Retry-After": {"schema": {"type": "string"},
                                 "description": "1 for proxy unavailability; otherwise the upstream value."}}}
                                if status == 503 else {})}
                    for status, detail in {
                        400: "Missing/invalid model alias, messages or stream flag.",
                        502: "Upstream connection, redirect, protocol or response-size failure.",
                        503: "No configured/available model in this group; Retry-After: 1.",
                        504: "Selected chat server timed out.",
                    }.items()},
                 429: {"description": "Provider rate limit with Retry-After.",
                       "headers": {"Retry-After": {"schema": {"type": "string"}}},
                       "content": {"application/json": {"schema": {}}}},
                 "default": {"description": "Provider error status with a public error message.",
                             "content": {"application/json": {"schema": {}}}},
             })
