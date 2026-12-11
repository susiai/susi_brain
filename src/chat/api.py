"""OpenAI-compatible chat model discovery and completions."""

from ..api import json_body, register_service_route
from ..shared.http.model_list import ModelList
from .models import CHAT_MODEL_IDS, ChatModelID
from ..shared.http.upstream import inference_responses
from .chat_access import CHAT_COMPLETIONS_PATH


def install_chat_routes(app, chat):
    @app.get('/v1/models', tags=['Services'], operation_id='compute__public_models',
             summary='List chat completion models')
    async def public_models() -> ModelList[ChatModelID]:
        """List the aliases accepted by chat completions, independent of provider availability."""
        return ModelList.from_ids(CHAT_MODEL_IDS)

    chat_body = json_body({
        "messages": {"type": "array", "minItems": 1, "items": {"type": "object"}},
        "model": {"type": "string", "enum": list(CHAT_MODEL_IDS)},
        "temperature": {"type": "number"},
        "max_tokens": {"type": "integer"},
        "stream": {"type": "boolean", "default": False},
        "stream_options": {"type": "object", "properties": {
            "include_usage": {"type": "boolean", "description": "Include final token usage in the public stream. Brain also requests upstream usage privately for performance monitoring."},
        }},
        "reasoning_effort": {"type": "string", "description": "Passed through. The local chat uses medium for Thinking on and none for off; supported values depend on the provider/model."},
        "reasoning": {"type": "object", "description": "Provider reasoning options. For Ollama, Brain resolves reasoning_effort from reasoning.effort, then reasoning_effort, then reasoning.enabled (false selects none, true selects medium). Other providers receive the original options.",
                      "properties": {"enabled": {"type": "boolean"}, "effort": {"type": "string"}}},
        "chat_template_kwargs": {"type": "object", "description": "Passed-through local-server template options. The local chat sets enable_thinking to the Thinking toggle.",
                                 "properties": {"enable_thinking": {"type": "boolean"}}},
    }, required=("messages", "model"),
                     example={"model": "small", "messages": [{"role": "user", "content": "Hello"}]})
    completion = {"description": "Chat completion or streamed chunks with a public model ID", "content": {
        "application/json": {"schema": {"type": "object"}},
        "text/event-stream": {"schema": {"type": "string"}},
    }}
    register_service_route(app, CHAT_COMPLETIONS_PATH, chat.post, "POST", "compute__chat_0",
             "Send a chat completion using small or smart. Discover eligible models in the group and reserve a free provider. "
             "Prefer higher live output tokens/s, then lower TTFT. Calibration supplies missing metrics. Smart rank and rotation break ties. "
             "Forward chat options, including tools, thinking and streaming. The model in successful JSON responses and "
             "all SSE data objects is the requested alias. Choices and client-requested usage are retained. Brain omits usage-only frames requested solely for internal timing. "
             "Concrete models and targets are visible in operator monitoring. Provider errors preserve HTTP status and Retry-After. "
             "Discovery defaults to 3 seconds per provider and the response limit is 8 MiB. A stream ends at [DONE] "
             "or disconnect. Failures after headers terminate the stream and release its reservation.",
             body=chat_body, responses=inference_responses(completion, {
                 400: "Invalid model, messages or stream flag.",
                 502: "Provider connection, redirect, protocol or response-size failure.",
                 503: "No available model in this group, all eligible endpoints are reserved, or the provider is unavailable.",
                 504: "The selected chat server timed out.",
             }))
