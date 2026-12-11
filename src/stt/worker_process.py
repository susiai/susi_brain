"""Private transcription worker: load once, decode bounded audio and return one result per request."""

import json
import logging
from pathlib import Path
import socket
import sys
import time

from starlette.responses import JSONResponse, Response

from ..shared.http.errors import ServiceError
from ..shared.http.upstream import proxy_error
from .local import ModelFiles, transcribe
from .worker import MAX_RESULT_BYTES


def reply(channel, result, rate=None):
    if not isinstance(result, Response):
        result = JSONResponse(result)
    if len(result.body) > MAX_RESULT_BYTES:
        result = proxy_error(413, 'transcript_too_large', 'The transcript exceeds the response limit.')
    channel.sendall(json.dumps([result.status_code, result.media_type, len(result.body), rate]).encode() + b'\n')
    channel.sendall(result.body)


def serve(channel, model):
    with channel, channel.makefile('rb') as requests:
        reply(channel, Response())
        for line in requests:
            path, options, output, granularities, max_seconds = json.loads(line)
            rate = None
            started = time.monotonic()
            try:
                result, duration = transcribe(path, model, options, output, granularities, max_seconds)
                elapsed = time.monotonic() - started
                rate = duration / elapsed if elapsed > 0 else None
            except ServiceError as exc:
                result = proxy_error(exc.status, exc.code, exc.detail)
            reply(channel, result, rate)


if __name__ == '__main__':
    logging.basicConfig(level=logging.INFO)
    fd, directory, data_path, name = sys.argv[1:]
    serve(socket.socket(fileno=int(fd)), ModelFiles(Path(directory), Path(data_path)).load(name))
