"""Serialize each native synthesis engine and normalize the streamed audio contract."""

import asyncio
import json
import logging
import socket
import struct
import subprocess
import sys
from contextlib import asynccontextmanager

from ..shared.http.errors import ServiceError
from .models import POCKET_VOICES

logger = logging.getLogger(__name__)

MAX_AUDIO_BYTES = 32 * 1024 * 1024
SAMPLE_RATE = 24000
# A streamed WAV has no final frame count when the header is sent.
WAV_HEADER = struct.pack('<4sI4s4sIHHIIHH4sI', b'RIFF', 0xffffffff, b'WAVE', b'fmt ', 16,
                         1, 1, SAMPLE_RATE, SAMPLE_RATE * 2, 2, 16, b'data', 0xffffffff)


FRAME = struct.Struct('!cI')
DURATION = struct.Struct('!d')
WORKER_MODULE = __package__ + '.worker_process'


def worker_failed():
    return ServiceError(503, 'speech_worker_failed', 'The synthesis worker stopped. Retry the request.')


def check_native(engine, timeout, path=None):
    """Run native validation before publishing a model or saving its configuration."""
    command = [sys.executable, '-m', WORKER_MODULE, '--check', engine]
    if path is not None:
        command.append(str(path))
    try:
        result = subprocess.run(command, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                check=True, timeout=timeout)
        error = json.loads(result.stdout)
    except subprocess.TimeoutExpired as exc:
        raise ServiceError(504, 'speech_timeout', 'The synthesis runtime check timed out.') from exc
    except (OSError, ValueError, subprocess.CalledProcessError) as exc:
        raise worker_failed() from exc
    if error is not None:
        raise ServiceError(*error)


@asynccontextmanager
async def worker_deadline(engine, timeout):
    try:
        async with asyncio.timeout(timeout):
            yield
    except TimeoutError as exc:
        logger.warning('%s worker timed out waiting for audio after %s seconds', engine, timeout)
        raise ServiceError(504, 'speech_timeout', 'The synthesizer timed out waiting for audio.') from exc
    except (OSError, EOFError, ValueError) as exc:
        logger.warning('Lost connection to %s worker: %s', engine, exc)
        raise worker_failed() from exc


class WorkerBusyTimeout(ServiceError):
    """The request expired before the worker started inference."""


class SynthesisWorker:
    """One warm subprocess per engine. Only complete streams may reuse it."""

    def __init__(self, engine, directory, public_data):
        self.engine = engine
        self.directory = directory
        self.public_data = public_data
        self.process = None
        self.reader = self.writer = None
        self._resident = None
        self.active_selection = None
        self.lock = asyncio.Lock()

    @property
    def resident(self):
        if self.process is not None and self.process.poll() is None:
            return self._resident
        return None

    def _launch(self, channel):
        return subprocess.Popen(
            [sys.executable, '-m', WORKER_MODULE, self.engine, str(self.directory),
             str(self.public_data), str(channel.fileno())],
            stdin=subprocess.DEVNULL, pass_fds=(channel.fileno(),))

    async def _start(self):
        if self.process is not None and self.process.poll() is None:
            return
        await self.close()
        parent, child = socket.socketpair()
        try:
            with child:
                self.process = self._launch(child)
            self.reader, self.writer = await asyncio.open_connection(sock=parent)
        except BaseException:
            parent.close()
            raise

    async def close(self):
        process, self.process = self.process, None
        self._resident = None
        if self.writer is not None:
            self.writer.close()
            self.writer = self.reader = None
        if process is not None:
            process.kill()
            try:
                await asyncio.to_thread(process.wait, 2)
            except subprocess.TimeoutExpired:
                logger.warning('Worker %s has not exited two seconds after SIGKILL', self.engine)

    @asynccontextmanager
    async def stream(self, text, voice, timeout, *, on_complete=None):
        size = len(WAV_HEADER)
        complete = False

        async def read(reader):
            nonlocal size, complete
            kind, length = FRAME.unpack(await reader.readexactly(FRAME.size))
            if kind == b'D' and length == DURATION.size:
                elapsed, = DURATION.unpack(await reader.readexactly(length))
                audio_seconds = (size - len(WAV_HEADER)) / (2 * SAMPLE_RATE)
                if on_complete and audio_seconds > 0 and elapsed > 0:
                    on_complete(audio_seconds / elapsed)
                complete = True
                return None
            if kind == b'E' and 0 < length <= 8192:
                status, code, detail = json.loads(await reader.readexactly(length))
                raise ServiceError(status, code, detail)
            if kind != b'A' or not length:
                raise worker_failed()
            size += length
            if size > MAX_AUDIO_BYTES:
                raise ServiceError(413, 'audio_too_large', 'Generated audio exceeds 32 MiB. Shorten the text.')
            return await reader.readexactly(length)

        try:
            await asyncio.wait_for(self.lock.acquire(), timeout)
        except TimeoutError as exc:
            raise WorkerBusyTimeout(504, 'speech_timeout', 'Timed out waiting for the synthesis worker.') from exc
        self.active_selection = voice
        try:
            async with worker_deadline(self.engine, timeout):
                await self._start()
                reader = self.reader
                self.writer.write(json.dumps([text, voice]).encode() + b'\n')
                await self.writer.drain()
                first = await read(reader)
            if first is None:
                complete = False
                raise ServiceError(503, 'empty_audio', 'The synthesizer generated no audio.')
            self._resident = POCKET_VOICES[voice] if self.engine == 'pocket-tts' else voice[0]

            async def chunks():
                yield first
                while True:
                    async with worker_deadline(self.engine, timeout):
                        chunk = await read(reader)
                    if chunk is None:
                        return
                    yield chunk

            yield chunks()
        finally:
            try:
                if not complete:
                    await self.close()
            finally:
                self.active_selection = None
                self.lock.release()
