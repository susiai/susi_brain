"""Process-local timing and outcomes for individual Chat Completions requests."""

import asyncio
from ipaddress import ip_address

from starlette.requests import ClientDisconnect

from .stream_metadata import is_terminal

CHAT_COMPLETIONS_PATH = '/v1/chat/completions'
CHAT_LOG_CAPACITY = 1000
CHAT_OUTCOMES = ('in_progress', 'ok', 'http_error', 'error', 'aborted', 'client_closed', 'server_closed')


def client_address(client):
    if not client:
        return None
    try:
        return str(ip_address(client[0]))
    except ValueError:
        return None


def has_output(delta):
    if not isinstance(delta, dict):
        return False
    if any(isinstance(delta.get(key), str) and delta[key] for key in ('content', 'reasoning_content', 'reasoning')):
        return True
    details = delta.get('reasoning_details')
    return (bool(delta.get('tool_calls') or delta.get('function_call'))
            or isinstance(details, list) and any(isinstance(item, dict)
                and any(isinstance(item.get(key), str) and item[key] for key in ('text', 'summary')) for item in details))


class ChatAccess:
    def __init__(self, scope, *, arrival_id, clock, started, started_at):
        self.clock, self.started = clock, started
        agent = next((value for name, value in scope.get('headers', ()) if name.lower() == b'user-agent'), b'')
        agent = ''.join(char if char.isprintable() else ' ' for char in agent[:256].decode('latin-1')).strip()
        self.entry = {
            'id': arrival_id, 'request_id': None, 'user_agent': agent or None, 'mode': None,
            'started_at': started_at, 'client_ip': client_address(scope.get('client')), 'method': scope['method'],
            'requested_model': None, 'target_model': None, 'target_endpoint': None,
            'duration_seconds': 0, 'request_bytes': 0, 'time_to_target_seconds': None,
            'prompt_tokens': None, 'completion_tokens': None,
            'ttft_seconds': None, 'tokens_per_second': None, 'outcome': 'in_progress', 'status_code': None,
        }
        self.streaming = self.stream_finished = self.server_closed = self.response_error = False
        self.client_closed = self.final_body_started = False

    def requested(self, model, stream=None):
        if isinstance(model, str) and 0 < len(model) <= 256 and model.isprintable():
            self.entry['requested_model'] = model
        if type(stream) is bool:
            self.entry['mode'] = 'stream' if stream else 'json'

    def selected(self, model, endpoint):
        self.entry.update(target_model=model, target_endpoint=endpoint,
                          time_to_target_seconds=max(0, self.clock() - self.started))

    def observe(self, value):
        """Read only timing and outcome signals, keeping upstream payloads out of the log."""
        if not isinstance(value, dict) or value.get('error') is not None:
            self.response_error = True
            return

        usage = value.get('usage')
        if isinstance(usage, dict):
            for field in ('prompt_tokens', 'completion_tokens'):
                count = usage.get(field)
                if type(count) is int and 0 <= count <= (1 << 53) - 1:
                    self.entry[field] = count

        if self.streaming:
            self.stream_finished |= is_terminal(value)
            choices = value.get('choices', [])
            if not isinstance(choices, list):
                self.response_error = True
            elif self.entry['ttft_seconds'] is None and any(isinstance(choice, dict) and has_output(choice.get('delta'))
                                                             for choice in choices):
                self.entry['ttft_seconds'] = max(0, self.clock() - self.started)

    def finish(self, *, status, body_finished, disconnected, error):
        if self.client_closed or (disconnected and not body_finished) or isinstance(error, ClientDisconnect):
            outcome = 'client_closed'
        elif isinstance(error, asyncio.CancelledError):
            outcome = 'aborted'
        elif status is not None and not 200 <= status < 300:
            outcome = 'http_error'
        elif self.server_closed:
            outcome = 'server_closed'
        elif self.response_error or error is not None:
            outcome = 'error'
        elif not body_finished or (self.streaming and not self.stream_finished):
            outcome = 'server_closed'
        else:
            outcome = 'ok'

        elapsed = self.entry['duration_seconds']
        tokens = self.entry['completion_tokens']
        rate = tokens / elapsed if outcome == 'ok' and tokens is not None and elapsed > 0 else None
        self.entry.update(outcome=outcome, status_code=status, tokens_per_second=rate)
