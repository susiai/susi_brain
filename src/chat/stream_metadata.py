"""Project provider completions onto the public chat API."""

import json
import time

from ..shared.http.sse import SSEDecoder


def is_terminal(payload):
    choices = payload.get('choices') if isinstance(payload, dict) else None
    return isinstance(choices, list) and any(isinstance(choice, dict)
        and choice.get('finish_reason') is not None for choice in choices)


def public_completion(value, alias, request_id, *, streaming=False, created=None):
    if not isinstance(value, dict):
        raise ValueError('Expected a chat completion object.')
    if 'error' in value:
        return {'error': {'code': 'upstream_error', 'message': 'The inference service could not complete the request.'}}
    result = {key: value[key] for key in ('choices', 'usage') if key in value}
    timestamp = value.get('created')
    if type(timestamp) is not int:
        timestamp = created if created is not None else int(time.time())
    return dict(result, id=request_id, created=timestamp, model=alias,
                object='chat.completion.chunk' if streaming else 'chat.completion')


class StreamMetadata:
    """Decode SSE once for both public output and operator timing."""
    def __init__(self, alias, request_id, limit, access=None):
        self.decoder = SSEDecoder(max_frame_bytes=limit)
        self.alias, self.request_id, self.access = alias, request_id, access
        self.created = int(time.time())
        self.done = False

    def feed(self, chunk, *, final=False):
        for event in self.decoder.feed(chunk, final=final):
            if event.strip() == '[DONE]':
                self.done = True
                if self.access:
                    self.access.stream_finished = True
                yield b'data: [DONE]\n\n'
                return
            value = json.loads(event)
            if self.access:
                self.access.observe(value)
            public = public_completion(value, self.alias, self.request_id, streaming=True, created=self.created)
            yield ('data: ' + json.dumps(public, ensure_ascii=False, separators=(',', ':')) + '\n\n').encode()
