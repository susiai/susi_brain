"""Private subprocess entry point for Brain's local speech synthesizers."""

import json
import logging
import os
import socket
import sys
import time
from contextlib import closing
from pathlib import Path
from threading import Event

from ..shared.http.errors import ServiceError
from . import INSTALLATION_HINT
from .worker import FRAME, DURATION, MAX_AUDIO_BYTES


def engine_for(name, directory, public_data):
    if name == 'pocket-tts':
        from .bundles import PocketBundles
        from .speech_service import PocketEngine
        return PocketEngine(PocketBundles(directory / 'pocket-models', public_data))
    if name == 'piper':
        from .piper import PiperEngine, PiperFiles
        return PiperEngine(PiperFiles(directory / 'piper-models', public_data))
    if name == 'chatterbox-multilingual':
        from .chatterbox import ChatterboxEngine
        return ChatterboxEngine(directory / 'chatterbox-voices', public_data)
    raise ValueError('Unknown synthesis engine.')


def serve(channel, engine):
    with channel, channel.makefile('rb') as requests:
        for request in requests:
            text, voice = json.loads(request)
            try:
                elapsed = 0.0
                started = time.monotonic()
                with closing(engine.generate(text, voice, Event())) as chunks:
                    for chunk in chunks:
                        elapsed += time.monotonic() - started
                        if not chunk:
                            started = time.monotonic()
                            continue
                        if len(chunk) > MAX_AUDIO_BYTES:
                            raise ServiceError(413, 'audio_too_large', 'Generated audio exceeds 32 MiB. Shorten the text.')
                        channel.sendall(FRAME.pack(b'A', len(chunk)))
                        channel.sendall(chunk)
                        started = time.monotonic()
                elapsed += time.monotonic() - started
                channel.sendall(FRAME.pack(b'D', DURATION.size) + DURATION.pack(elapsed))
            except ServiceError as exc:
                payload = json.dumps([exc.status, exc.code, exc.detail]).encode()
                channel.sendall(FRAME.pack(b'E', len(payload)) + payload)
                return


def validate(engine, path=None):
    if engine == 'chatterbox-multilingual':
        from .chatterbox import multilingual_runtime
        multilingual_runtime()
    elif engine == 'piper':
        from ..shared.devices import on_device
        from .piper import load_piper, piper_devices, piper_voice_class
        try:
            if path is None:
                piper_voice_class()
            else:
                on_device(piper_devices(), lambda device: load_piper(path, device))
        except ImportError as exc:
            raise ServiceError(503, 'piper_unavailable', f'The Piper runtime is unavailable. {INSTALLATION_HINT}') from exc
        except Exception as exc:
            raise ServiceError(422, 'invalid_piper_model', 'Piper could not load this ONNX model and configuration.') from exc
    else:
        raise ValueError('Unknown synthesis engine.')


def main():
    logging.basicConfig(level=logging.INFO)
    if sys.argv[1] == '--check':
        # Keep native-library diagnostics out of the structured result.
        with os.fdopen(os.dup(1), 'w') as result:
            os.dup2(2, 1)
            try:
                validate(sys.argv[2], Path(sys.argv[3]) if len(sys.argv) > 3 else None)
            except ServiceError as exc:
                json.dump([exc.status, exc.code, exc.detail], result)
            else:
                json.dump(None, result)
        return
    name, directory, data, fd = sys.argv[1:]
    try:
        serve(socket.socket(fileno=int(fd)), engine_for(name, Path(directory), Path(data)))
    except (BrokenPipeError, ConnectionResetError):
        pass


if __name__ == '__main__':
    main()
