"""Supervise a resident transcription model and its FFmpeg descendants."""

import asyncio
import json
import logging
import os
from pathlib import Path
import signal
import socket
import subprocess
import sys

from starlette.responses import Response

from ..shared.http.errors import ServiceError

MAX_RESULT_BYTES = 16 * 1024 * 1024


class TranscriptionWorker:
    def __init__(self, files, name):
        self.files, self.name = files, name
        self.process = self.reader = self.writer = None
        self.initialized = self.busy = self.retired = False

    @property
    def loaded(self):
        return self.initialized and not self.reader.at_eof() and self.reader.exception() is None

    def launch(self, channel):
        # Direct script starts can import the source package from outside its checkout.
        root = str(Path(__file__).resolve().parents[2])
        paths = os.pathsep.join(filter(None, (root, os.environ.get('PYTHONPATH'))))
        return subprocess.Popen(
            [sys.executable, '-m', __package__ + '.worker_process', str(channel.fileno()),
             str(self.files.directory), str(self.files.data_path), self.name],
            pass_fds=(channel.fileno(),), start_new_session=True, stdin=subprocess.DEVNULL,
            env={**os.environ, 'PYTHONPATH': paths})

    async def receive(self):
        header = await self.reader.readline()
        if not header:
            raise EOFError
        status, media, size, *rate = json.loads(header)
        if not 0 <= size <= MAX_RESULT_BYTES:
            raise ValueError('Invalid transcription response length.')
        body = await self.reader.readexactly(size)
        response = Response(body, status_code=status, media_type=media,
                            headers={'Retry-After': '1'} if status == 503 else None)
        response.audio_rate = rate[0] if rate else None
        return response

    async def start(self):
        if self.loaded:
            return
        await self.close()
        parent, child = socket.socketpair()
        try:
            with child:
                self.process = self.launch(child)
            self.reader, self.writer = await asyncio.open_connection(sock=parent)
            reply = await self.receive()
            if reply.status_code != 200:
                raise ValueError('Could not initialize transcription model.')
            self.initialized = True
        except BaseException:
            if self.writer is None:
                parent.close()
            await self.close()
            raise

    async def infer(self, path, options, output, granularities, max_seconds):
        self.busy = True
        try:
            await self.start()
            self.writer.write(json.dumps([str(path), options, output, granularities, max_seconds]).encode() + b'\n')
            await self.writer.drain()
            return await self.receive()
        except (OSError, EOFError, ValueError) as exc:
            await self.close()
            raise ServiceError(503, 'transcription_worker_failed', 'The transcription worker stopped. Retry the request.') from exc
        except BaseException:
            await self.close()
            raise
        finally:
            self.busy = False
            if self.retired:
                await self.close()

    async def retire(self):
        self.retired = True
        if not self.busy:
            await self.close()

    def kill_group(self, process):
        # FFmpeg inherits the worker's process group, including on macOS.
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        except PermissionError:
            # macOS can return EPERM for the group of an already exited child.
            if process.poll() is None:
                raise

    async def close(self):
        process, self.process = self.process, None
        self.initialized = False
        if self.writer:
            self.writer.close()
            self.writer = self.reader = None
        if process is not None:
            self.kill_group(process)
            try:
                await asyncio.to_thread(process.wait, 2)
            except subprocess.TimeoutExpired:
                logging.getLogger(__name__).warning("Transcription worker %s is still exiting after SIGKILL", self.name)
