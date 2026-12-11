"""Publish transcription workers only after their weights load successfully."""

import asyncio
import logging
from contextlib import asynccontextmanager

from ..shared.http.errors import ServiceError
from .worker import TranscriptionWorker

logger = logging.getLogger(__name__)


class TranscriptionRegistry:
    def __init__(self, files, load_timeout):
        self.files = files
        self.load_timeout = load_timeout
        self.models = {}
        self.errors = {}
        self.inference_results = {}
        self.progress = {}
        self.edits = asyncio.Lock()

    @property
    def loaded(self):
        return {name: worker for name, worker in self.models.items() if worker.loaded}

    def status(self):
        return dict(loaded=list(self.loaded), errors=self.errors.copy(), progress=self.progress.copy(),
                    loading=next((name for name, phase in self.progress.items() if phase == 'loading'), None))

    @asynccontextmanager
    async def changing(self, names):
        async with self.edits:
            self.progress = {name: 'queued' for name in names if name not in self.loaded}
            try:
                yield
            finally:
                self.progress.clear()

    async def load(self, name):
        self.progress[name] = 'loading'
        self.errors.pop(name, None)
        worker = TranscriptionWorker(self.files, name)
        try:
            async with asyncio.timeout(self.load_timeout):
                await worker.start()
            return worker
        except TimeoutError as exc:
            detail = f'Loading {name} exceeded the transcription model load deadline.'
            self.errors[name] = detail
            raise ServiceError(504, 'model_load_timeout', detail) from exc
        except Exception as exc:
            logger.exception('Could not load transcription model %s', name)
            detail = f'Could not load {name}. Check the weights and available memory.'
            self.errors[name] = detail
            raise ServiceError(503, 'model_unavailable', detail) from exc
        finally:
            self.progress.pop(name, None)

    @asynccontextmanager
    async def lifespan(self, names):
        restore = asyncio.create_task(self.restore(names))
        await asyncio.sleep(0)
        try:
            yield
        finally:
            restore.cancel()
            await asyncio.gather(restore, return_exceptions=True)
            await asyncio.gather(*(worker.close() for worker in self.models.values()))
            self.models.clear()
            self.inference_results.clear()
            self.errors.clear()

    async def restore(self, names):
        async with self.changing(names):
            for name in names:
                try:
                    self.models[name] = await self.load(name)
                except ServiceError:
                    continue

    async def change_one(self, name, load, persist):
        if self.edits.locked():
            raise ServiceError(409, 'model_change_active', 'A transcription model operation is already in progress.')
        async with self.changing([name] if load else []):
            await self.commit([name] if load else [], [] if load else [name], persist)
            self.errors.pop(name, None)

    async def replace(self, names, persist):
        async with self.changing(names):
            await self.commit(names, self.models.keys() - set(names), persist)
            self.models = {name: self.models[name] for name in names}
            self.errors.clear()

    async def commit(self, names, removed, persist):
        # Keep the old selection live until all loads and the revision check succeed.
        staged = {}
        try:
            for name in names:
                if name not in self.loaded:
                    staged[name] = await self.load(name)
                    self.progress[name] = 'staged'
            persist()
        except BaseException:
            await asyncio.gather(*(worker.close() for worker in staged.values()))
            raise
        retiring = []
        for name in [*removed, *staged]:
            previous = self.models.pop(name, None)
            if previous:
                retiring.append(previous)
            self.inference_results.pop(name, None)
        self.models.update(staged)
        await asyncio.gather(*(worker.retire() for worker in retiring))
