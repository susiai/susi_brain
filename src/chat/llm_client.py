"""Chat client adapted from Project Euler LLM Benchmark for SUSI Brain.

SPDX-License-Identifier: Apache-2.0
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from urllib.parse import urlparse

import httpx


@dataclass
class Endpoint:
    """A concrete provider model and the public name used for its replies."""

    store_name: str
    model_name: str
    key: str = field(repr=False)
    url: str

    @classmethod
    def from_api_base(cls, base_url: str, model_name: str, *, key: str = "", store_name: str | None = None) -> Endpoint:
        """Bind a provider model to its full Chat Completions URL."""
        return cls(store_name if store_name is not None else model_name, model_name, key,
                   base_url.rstrip("/") + "/chat/completions")


def get_openai_models_url(endpoint: Endpoint) -> str:
    """Derive the models URL without discarding a provider-specific API prefix."""
    parsed = urlparse(endpoint.url)
    path = parsed.path.rstrip("/")
    chat_suffix = "/chat/completions"
    if path.endswith(chat_suffix):
        path = path[:-len(chat_suffix)] + "/models"
    else:
        path = path + "/models"
    return parsed._replace(path=path, params="", query="", fragment="").geturl()


@dataclass
class Task:
    """One complete OpenAI conversation and its explicitly requested options."""

    id: str
    messages: list[dict] = field(repr=False)
    options: dict = field(default_factory=dict, repr=False)

    @classmethod
    def from_payload(cls, payload: dict, *, id: str = "") -> Task:
        """Keep client history and explicit options. The selected endpoint supplies the model."""
        return cls(id=id, messages=payload["messages"],
                   options={k: v for k, v in payload.items() if k not in ("messages", "model")})

    def request_body(self, endpoint: Endpoint) -> dict:
        return {**self.options, "messages": self.messages, "model": endpoint.model_name}

    def normalize_ollama_reasoning(self):
        """Resolve the playground's reasoning controls to one Ollama Chat Completions option."""
        reasoning = self.options.get("reasoning")
        if not isinstance(reasoning, dict):
            return
        effort = reasoning.get("effort") or self.options.get("reasoning_effort")
        if effort is None and type(reasoning.get("enabled")) is bool:
            effort = "medium" if reasoning["enabled"] else "none"
        if effort is not None:
            # Ollama gives even an empty nested reasoning object priority over the flat field.
            if reasoning.keys() <= {"enabled", "effort"}:
                self.options.pop("reasoning")
            else:
                self.options["reasoning"] = {**reasoning, "effort": effort}
            self.options["reasoning_effort"] = effort


async def openai_api_chat_async(endpoint: Endpoint, task: Task, *, client: httpx.AsyncClient,
                                headers: dict | None = None, timeout: float | None = None) -> httpx.Response:
    """Send one chat request. The caller owns the response and must close it."""
    body = task.request_body(endpoint)
    request_headers = {**(headers or {}), "Content-Type": "application/json",
                       "Accept": "text/event-stream" if body.get("stream") else "application/json"}
    if endpoint.key:
        request_headers["Authorization"] = f"Bearer {endpoint.key}"
    request = client.build_request("POST", endpoint.url, json=body, headers=request_headers,
                                   timeout=client.timeout if timeout is None else timeout)
    return await client.send(request, stream=True, follow_redirects=False)


def _extract_reasoning_tokens(usage: dict) -> int | None:
    if not isinstance(usage, dict):
        return None
    detail_candidates = [
        usage.get("completion_tokens_details"),
        usage.get("output_tokens_details"),
        usage.get("reasoning"),
        usage.get("details"),
    ]
    for details in detail_candidates:
        if not isinstance(details, dict):
            continue
        for key in ("reasoning_tokens", "reasoning"):
            value = details.get(key)
            if isinstance(value, int):
                return value
    value = usage.get("reasoning_tokens")
    if isinstance(value, int):
        return value
    return None


def _normalize_usage(usage: dict) -> dict:
    if not isinstance(usage, dict):
        usage = {}

    prompt_tokens = usage.get("prompt_tokens")
    if not isinstance(prompt_tokens, int):
        prompt_tokens = None

    completion_tokens = usage.get("completion_tokens")
    if not isinstance(completion_tokens, int):
        completion_tokens = usage.get("output_tokens")
    if not isinstance(completion_tokens, int):
        completion_tokens = None

    total_tokens = usage.get("total_tokens")
    if not isinstance(total_tokens, int):
        total_tokens = None

    reasoning_tokens = _extract_reasoning_tokens(usage)

    if total_tokens is None and prompt_tokens is not None and completion_tokens is not None:
        total_tokens = prompt_tokens + completion_tokens
    if completion_tokens is None and total_tokens is not None and prompt_tokens is not None:
        completion_tokens = total_tokens - prompt_tokens
    if total_tokens is None:
        total_tokens = 0

    return {
        "prompt_tokens": prompt_tokens,
        "completion_tokens": completion_tokens,
        "reasoning_tokens": reasoning_tokens,
        "total_tokens": total_tokens,
    }


@dataclass
class Response:
    """A decoded JSON completion, its usage and the task it belongs to."""

    task: Task
    result: str         # The result of the task processing
    total_tokens: int   # Total tokens used in the response
    token_per_second: float # Tokens per second used in the response
    duration_seconds: float = 0.0
    prompt_tokens: int | None = None
    completion_tokens: int | None = None
    reasoning_tokens: int | None = None
    payload: dict = field(default_factory=dict, repr=False)

    @classmethod
    def from_json(cls, task: Task, content: bytes | str, *, duration_seconds: float) -> Response:
        """Decode a complete reply, retaining every provider choice, tool call and usage field."""
        payload = json.loads(content)
        if not isinstance(payload, dict):
            raise ValueError("Expected a chat completion object.")
        choices = payload.get("choices")
        first = choices[0] if isinstance(choices, list) and choices else None
        message = first.get("message") if isinstance(first, dict) else None
        answer = message.get("content") if isinstance(message, dict) else None
        usage = _normalize_usage(payload.get("usage"))
        total = usage["total_tokens"]
        rate = total / duration_seconds if duration_seconds > 0 and 0 <= total <= 2**53 - 1 else 0.0
        return cls(task=task, result=answer if isinstance(answer, str) else "", total_tokens=total,
                   token_per_second=rate, duration_seconds=duration_seconds, payload=payload,
                   prompt_tokens=usage["prompt_tokens"], completion_tokens=usage["completion_tokens"],
                   reasoning_tokens=usage["reasoning_tokens"])
