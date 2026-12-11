"""Local Piper ONNX voice files and synthesis."""

import errno
import json
import logging
import math
import shutil
from functools import lru_cache
from pathlib import Path
from tempfile import TemporaryDirectory

import httpx
from huggingface_hub import hf_hub_download
from pydantic import BaseModel

from ..shared.devices import stream_on_device
from ..shared.http.errors import ServiceError
from . import INSTALLATION_HINT
from .models import PIPER_NAME
from .worker import check_native

logger = logging.getLogger(__name__)
MAX_CONFIG_BYTES = 2 * 1024**2
MAX_MODEL_BYTES = 1024**3
THORSTEN_HIGH = 'de_DE-thorsten-high'
PIPER_VOICES_REVISION = '375a0fe641dea077c2a47b4e9a056d6da521eed3'  # rhasspy/piper-voices v1.0.0


class PiperMetadata(BaseModel):
    language: str
    speakers: dict[str, str]


def metadata(config):
    if config.stat().st_size > MAX_CONFIG_BYTES:
        raise ValueError('The Piper configuration exceeds 2 MiB.')
    value = json.loads(config.read_bytes())
    count = value['num_speakers']
    if type(count) is not int or not 1 <= count <= 65536:
        raise ValueError('Invalid Piper speaker count.')
    rate = value['audio']['sample_rate']
    if not isinstance(value['phoneme_id_map'], dict) or type(rate) is not int or not 8000 <= rate <= 192000:
        raise ValueError('Invalid Piper audio configuration.')
    speakers = value.get('speaker_id_map') or {}
    if not isinstance(speakers, dict) or any(type(i) is not int or not 0 <= i < count for i in speakers.values()):
        raise ValueError('Invalid Piper speaker map.')
    labels = {i: label for label, i in speakers.items()}
    return PiperMetadata(language=(value.get('language') or {}).get('code') or value['espeak']['voice'],
                         speakers={str(i): labels.get(i, str(i)) for i in range(count)})


@lru_cache(maxsize=64)
def cached_metadata(config, inode, modified, size):
    """Reuse the speaker catalogue until the local configuration changes."""
    return metadata(config)


class PiperFiles:
    def __init__(self, directory, public_data):
        self.directory = directory
        self.public_data = public_data.resolve()

    def private(self):
        return not self.directory.is_symlink() and not self.directory.resolve().is_relative_to(self.public_data)

    def locate(self, name):
        if not PIPER_NAME.fullmatch(name) or not self.private():
            return None
        for parent in (self.directory / name, self.directory):
            model = parent / (name + '.onnx')
            config = parent / (name + '.onnx.json')
            if not parent.is_symlink() and all(p.is_file() and not p.is_symlink() for p in (model, config)):
                return model
        return None

    def info(self, name):
        path = self.locate(name)
        if path:
            try:
                config = path.with_suffix('.onnx.json')
                stat = config.stat()
                return cached_metadata(config, stat.st_ino, stat.st_mtime_ns, stat.st_size)
            except (ValueError, KeyError, TypeError, OSError, AttributeError):
                logger.warning('Invalid Piper voice configuration for %s', name)
        return None

    def inventory(self):
        if not self.private() or not self.directory.is_dir():
            return {}
        names = {path.stem if path.is_file() else path.name for path in self.directory.iterdir()
                 if path.is_dir() or path.suffix == '.onnx'}
        return {name: info for name in sorted(names) if (info := self.info(name))}

    def install_target(self, name):
        if not self.private():
            raise ServiceError(409, 'public_model_path', 'Use a private configuration directory for Piper weights.')
        target = self.directory / name
        if target.exists() or target.is_symlink() or self.locate(name):
            raise ServiceError(409, 'model_exists', 'A Piper model with this ID is already installed.')
        return target

    def install_thorsten_high(self, timeout=120):
        self.install_target(THORSTEN_HIGH)
        check_native('piper', timeout)

        def download(suffix):
            return Path(hf_hub_download('rhasspy/piper-voices', revision=PIPER_VOICES_REVISION,
                                        filename=f'de/de_DE/thorsten/high/{THORSTEN_HIGH}{suffix}', token=False))
        try:
            config = download('.onnx.json')
            model = download('.onnx')
        except (OSError, httpx.HTTPError) as exc:
            raise ServiceError(503, 'piper_download_failed', 'Could not retrieve Thorsten High. Check the Hugging Face connection and model cache, or upload the Piper files.') from exc
        with model.open('rb') as weights, config.open('rb') as metadata_file:
            self.install(THORSTEN_HIGH, weights, metadata_file, timeout)

    def install(self, name, model_file, config_file, timeout=120):
        target = self.install_target(name)
        self.directory.mkdir(mode=0o700, exist_ok=True)
        with TemporaryDirectory(dir=self.directory, prefix='.install-') as tmp:
            stage = Path(tmp) / name
            stage.mkdir()
            config = stage / (name + '.onnx.json')
            with config.open('xb') as out:
                shutil.copyfileobj(config_file, out)
            try:
                metadata(config)
            except (ValueError, KeyError, TypeError, AttributeError) as exc:
                raise ServiceError(422, 'invalid_piper_config', 'Choose the Piper configuration supplied with this model.') from exc
            weights = stage / (name + '.onnx')
            with weights.open('xb') as out:
                shutil.copyfileobj(model_file, out)
            check_native('piper', timeout, weights)
            try:
                stage.rename(target)
            except OSError as exc:
                if exc.errno not in (errno.ENOTEMPTY, errno.EEXIST):
                    raise
                raise ServiceError(409, 'model_exists', 'A Piper model with this ID is already installed.') from None


def piper_devices():
    import onnxruntime

    providers = onnxruntime.get_available_providers()
    devices = [device for device, provider in [('cuda', 'CUDAExecutionProvider'), ('coreml', 'CoreMLExecutionProvider')]
               if provider in providers]
    return [*devices, 'cpu']


def piper_voice_class():
    from piper_tts import PiperVoice
    return PiperVoice


def load_piper(path, device):
    if device == 'coreml':
        # set_providers() rebuilds an already initialized CPU session and reloads the weights.
        import onnxruntime
        from piper_tts import PiperConfig, PiperVoice
        providers = [('CoreMLExecutionProvider', {'MLComputeUnits': 'CPUAndGPU'}), 'CPUExecutionProvider']
        config = PiperConfig.from_dict(json.loads(Path(str(path) + '.json').read_text(encoding='utf-8')))
        voice = PiperVoice(session=onnxruntime.InferenceSession(str(path), providers=providers),
                           config=config, download_dir=path.parent)
    else:
        voice = piper_voice_class().load(path, use_cuda=device == 'cuda', download_dir=path.parent)
    if device != 'cpu':
        expected = 'CUDAExecutionProvider' if device == 'cuda' else 'CoreMLExecutionProvider'
        if expected not in voice.session.get_providers():
            raise RuntimeError(f'{device} execution provider could not initialize.')
    return voice


def synthesize(model, text, speaker):
    from piper_tts import SynthesisConfig
    return model.synthesize(text, SynthesisConfig(speaker_id=speaker))


class PiperEngine:
    def __init__(self, files):
        self.files = files
        self.loaded = self.model = self.device = None

    def generate(self, text, selection, stop):
        try:
            devices = piper_devices()
        except ImportError as exc:
            raise ServiceError(503, 'piper_unavailable', f'ONNX Runtime is unavailable for Piper. {INSTALLATION_HINT}') from exc
        if self.loaded == selection[0] and self.device in devices:
            devices = devices[devices.index(self.device):]
        yield from stream_on_device(devices, lambda device: self._generate(text, selection, stop, device))

    def _generate(self, text, selection, stop, device):
        import numpy as np
        from .worker import SAMPLE_RATE
        name, speaker = selection
        if name != self.loaded or self.device != device:
            path = self.files.locate(name)
            if not path:
                raise ServiceError(503, 'model_unavailable', 'The selected Piper model files are missing.')
            try:
                self.model = load_piper(path, device)
            except Exception as exc:
                logger.exception('Could not load Piper model %s', name)
                raise ServiceError(503, 'model_unavailable', 'Could not load the Piper model. Check its weights and runtime.') from exc
            self.loaded, self.device = name, device
            logger.info('Loaded Piper %s on %s', name, device)
        try:
            if stop.is_set():
                return
            for chunk in synthesize(self.model, text, speaker):
                if stop.is_set():
                    break
                samples = chunk.audio_float_array
                if chunk.sample_rate != SAMPLE_RATE:
                    from scipy.signal import resample_poly
                    divisor = math.gcd(chunk.sample_rate, SAMPLE_RATE)
                    samples = resample_poly(samples, SAMPLE_RATE // divisor, chunk.sample_rate // divisor)
                if samples.size:
                    yield (np.clip(samples, -1, 1) * 32767).round().astype('<i2').tobytes()
        except Exception as exc:
            logger.exception('Piper synthesis failed for %s', name)
            raise ServiceError(500, 'synthesis_failed', 'Piper could not finish generating speech.') from exc
