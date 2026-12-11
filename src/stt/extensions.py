"""Discover locally installed speech recognition runtimes through package entry points."""

import logging
from importlib.metadata import entry_points

from ..shared.devices import on_device, torch_candidates
from .models import ENGINE_NAME, valid_extension_id

logger = logging.getLogger(__name__)


class InstalledEngines:
    def __init__(self, directory):
        self.directory = directory

    def providers(self):
        providers = {}
        for entry in entry_points(group='susi_brain.stt'):
            if ENGINE_NAME.fullmatch(entry.name) and entry.name not in ('vosk', 'whisper'):
                if entry.name in providers:
                    raise ValueError(f'Two installed STT engines use the name {entry.name}.')
                providers[entry.name] = entry
        return providers

    def directory_for(self, engine):
        path = self.directory / engine
        if self.directory.is_symlink() or path.is_symlink():
            raise ValueError('The STT engine model directory must not be a symbolic link.')
        return path

    def catalogue(self):
        models = {}
        for engine, entry in self.providers().items():
            try:
                names = entry.load().available_models(self.directory_for(engine))
                ids = [f'{engine}/{name}' for name in names]
                if not all(valid_extension_id(id_) for id_ in ids):
                    raise ValueError('Invalid model identifier.')
                models[engine] = sorted(set(ids))
            except Exception:
                logger.exception('Could not read the %s transcription catalogue', engine)
        return models

    def load(self, model_id):
        engine, name = model_id.split('/', 1)
        entry = self.providers().get(engine)
        if entry is None:
            raise ValueError(f'Transcription engine {engine} is not installed.')
        provider = entry.load()
        directory = self.directory_for(engine)
        if name not in provider.available_models(directory):
            raise ValueError(f'{model_id} is unavailable.')
        loader = getattr(provider, 'load_model_on_device', None)
        if loader is None:
            model = provider.load_model(directory, name)
        else:
            model = on_device(torch_candidates(), lambda device: loader(directory, name, device=device))
        if not callable(getattr(model, 'transcribe', None)):
            raise ValueError('The STT engine returned a model without a transcribe method.')
        return model
