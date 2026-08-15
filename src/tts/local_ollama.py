"""Prepare the German speech model on the Mac's loopback Ollama service."""

import asyncio
import json
import re

import httpx

from ..config import LOCAL_OLLAMA_API, LOCAL_SPEECH_MODEL
from ..shared.http.errors import ServiceError
from ..shared.http.upstream import bounded_body


def error_message(body):
    detail = body.get('error') if isinstance(body, dict) else None
    if isinstance(detail, str) and detail.strip():
        # Registry failures can contain a signed download URL.
        detail = re.sub(r'https?://\S+', '[registry URL]', detail)
        return ' '.join(detail.split())[:350]
    return ''


async def local_error_detail(response):
    """Only expose bounded error messages from the credential-free local provider."""
    try:
        detail = error_message(json.loads(await bounded_body(response, 16 * 1024)))
    except (ValueError, RecursionError):
        detail = ''
    status = f'HTTP {response.status_code}'
    return f'{status}: {detail}' if detail else status


class LocalOllamaModel:
    def __init__(self):
        self.pending = None

    async def prepare(self, chat, endpoint, describe):
        if self.pending is None or self.pending.done():
            self.pending = asyncio.create_task(self._prepare(chat, endpoint, describe))
            # A disconnected client may have been the last waiter.
            self.pending.add_done_callback(lambda task: None if task.cancelled() else task.exception())
        return await asyncio.shield(self.pending)

    async def close(self):
        if self.pending is not None:
            self.pending.cancel()
            await asyncio.gather(self.pending, return_exceptions=True)
            self.pending = None

    async def _prepare(self, chat, endpoint, describe):
        try:
            return await describe(endpoint, LOCAL_SPEECH_MODEL)
        except ServiceError as exc:
            if exc.code != 'speech_model_missing':
                raise

        # Confirm this is a speech-capable Ollama before asking it to install anything.
        base = LOCAL_OLLAMA_API.removesuffix('/v1')
        try:
            version = await chat.read_metadata(endpoint, base + '/api/version')
        except ServiceError as exc:
            raise ServiceError(503, 'ollama_version_unavailable',
                               f'Could not verify local Ollama at /api/version ({exc.code}).') from None
        match = re.fullmatch(r'(\d{1,5})\.(\d{1,5})\.(\d{1,5})(?:[-+][\w.-]+)?',
                             str(version.get('version', '')) if isinstance(version, dict) else '')
        if not match or tuple(map(int, match.groups())) < (0, 40, 9):
            raise ServiceError(503, 'ollama_version', 'German speech requires local Ollama 0.40.9 or later.')

        if not chat.settings.automatic_local_speech:
            raise ServiceError(503, 'speech_configuration_changed', 'TTS settings changed before the download started.')
        try:
            # Ollama owns the model files and resumes partial downloads. Wait for manifest publication.
            async with asyncio.timeout(600):
                async with chat.client.stream('POST', base + '/api/pull',
                        json={'model': LOCAL_SPEECH_MODEL, 'stream': False}, timeout=600) as response:
                    if not response.is_success:
                        reason = await local_error_detail(response)
                        raise ServiceError(503, 'ollama_pull_failed', f'Ollama could not pull {LOCAL_SPEECH_MODEL}: {reason}')
                    result = json.loads(await bounded_body(response, 16 * 1024))
                    if reason := error_message(result):
                        raise ServiceError(503, 'ollama_pull_failed', f'Ollama could not pull {LOCAL_SPEECH_MODEL}: {reason}')
                    if not isinstance(result, dict) or result.get('status') != 'success':
                        raise ValueError()
        except (TimeoutError, httpx.TimeoutException):
            raise ServiceError(504, 'ollama_pull_timeout', f'Local Ollama timed out pulling {LOCAL_SPEECH_MODEL}.') from None
        except httpx.HTTPError:
            raise ServiceError(503, 'ollama_pull_connection', f'Lost the local Ollama connection while pulling {LOCAL_SPEECH_MODEL}.') from None
        except (ValueError, RecursionError):
            raise ServiceError(503, 'ollama_pull_invalid', f'Local Ollama did not confirm the download of {LOCAL_SPEECH_MODEL}.') from None
        return await describe(endpoint, LOCAL_SPEECH_MODEL)
