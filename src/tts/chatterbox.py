"""Local Chatterbox Multilingual synthesis with the bundled or an operator-provided voice."""

import errno
import logging
import re
from importlib.util import find_spec
from textwrap import wrap

from huggingface_hub.errors import HfHubHTTPError, LocalEntryNotFoundError, OfflineModeIsEnabled

from ..shared.devices import stream_on_device, torch_candidates
from ..shared.http.errors import ServiceError
from . import INSTALLATION_HINT
from .models import CHATTERBOX_VOICE_NAME, DEFAULT_VOICE_ALIASES
from .worker import SAMPLE_RATE

logger = logging.getLogger(__name__)


RUNTIME_MESSAGE = f'Chatterbox Multilingual requires a working videopython-chatterbox runtime. {INSTALLATION_HINT}'


def multilingual_runtime():
    """Check the native imports before downloading weights or enabling the engine."""
    try:
        from chatterbox.mtl_tts import ChatterboxMultilingualTTS
        from perth import PerthImplicitWatermarker
        if not callable(PerthImplicitWatermarker):
            raise ImportError('PerthImplicitWatermarker is unavailable.')
    except Exception as exc:
        logger.exception('Could not import the Chatterbox Multilingual runtime')
        raise ServiceError(503, 'chatterbox_unavailable', RUNTIME_MESSAGE) from exc
    return ChatterboxMultilingualTTS


def load_model(device):
    return multilingual_runtime().from_pretrained(device=device)


class ChatterboxEngine:
    def __init__(self, directory, public_data):
        self.directory = directory
        self.public_data = public_data.resolve()
        self.model = None
        self.device = None
        self.last_reference = None

    @staticmethod
    def runtime_installed():
        return find_spec('chatterbox') is not None and find_spec('perth') is not None

    def reference(self, name):
        if not isinstance(name, str) or not CHATTERBOX_VOICE_NAME.fullmatch(name):
            return None
        if name == 'builtin' or name in DEFAULT_VOICE_ALIASES or self.directory.is_symlink():
            return None
        path = self.directory / (name + '.wav')
        if path.is_symlink() or path.resolve().is_relative_to(self.public_data):
            return None
        return path if path.is_file() else None

    def voices(self):
        names = sorted(p.stem for p in self.directory.glob('*.wav') if self.reference(p.stem))
        return ['builtin', *names]

    def generate(self, text, selection, stop):
        yield from stream_on_device(torch_candidates(self.device), lambda device: self._generate(text, selection, stop, device))

    def _generate(self, text, selection, stop, device):
        voice, language = selection
        reference = None
        if voice != 'builtin':
            reference = self.reference(voice)
            if reference is None:
                raise ServiceError(503, 'voice_unavailable', 'The selected Chatterbox reference WAV is unavailable.')
        if self.model is None or self.device != device:
            try:
                model = load_model(device)
                if model.sr != SAMPLE_RATE or model.conds is None:
                    raise ValueError('Expected a 24 kHz model with its bundled voice.')
                self.model, self.device = model, device
                self.last_reference = None
                logger.info('Loaded Chatterbox on %s', device)
            except ServiceError:
                raise
            except ImportError as exc:
                logger.exception('Could not import a dependency while initializing Chatterbox')
                raise ServiceError(503, 'chatterbox_unavailable', RUNTIME_MESSAGE) from exc
            except Exception as exc:
                logger.exception('Could not load Chatterbox Multilingual on %s', device)
                if isinstance(exc, (LocalEntryNotFoundError, OfflineModeIsEnabled, HfHubHTTPError)):
                    detail = ('Chatterbox weights could not be retrieved from ResembleAI/chatterbox. '
                              'Allow access to Hugging Face or provision the model cache for offline use.')
                elif isinstance(exc, PermissionError):
                    detail = 'Brain cannot access the Chatterbox model files. Check the permissions of its model cache.'
                elif isinstance(exc, OSError) and exc.errno == errno.ENOSPC:
                    detail = 'There is insufficient free space for the Chatterbox model files.'
                elif isinstance(exc, FileNotFoundError):
                    detail = 'The Chatterbox model cache is incomplete. Download the multilingual weights again.'
                else:
                    detail = (f'Chatterbox initialization failed ({type(exc).__name__}). '
                              'See the Brain server log for the traceback.')
                raise ServiceError(503, 'model_unavailable', detail) from exc

        # Chatterbox stores the active reference on the model. The worker serializes
        # requests and restores the original voice even when a stream is cancelled.
        original = self.model.conds
        try:
            reference_key = None
            if reference is not None:
                info = reference.stat()
                reference_key = (reference, language, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)
                if self.last_reference and self.last_reference[0] == reference_key:
                    self.model.conds = self.last_reference[1]
                    reference = None
            for sentence in re.split(r'(?<=[.!?。！？])\s+|\n+', text):
                for part in wrap(sentence, width=160, break_on_hyphens=False):
                    if stop.is_set():
                        return
                    samples = self.model.generate(part, language_id=language, audio_prompt_path=reference)
                    if reference is not None:
                        self.last_reference = (reference_key, self.model.conds)
                        reference = None
                    if stop.is_set():
                        return
                    pcm = samples.detach().cpu().numpy().clip(-1, 1)
                    if pcm.size:
                        yield (pcm * 32767).round().astype('<i2').tobytes()
        except Exception as exc:
            logger.exception('Chatterbox synthesis failed')
            raise ServiceError(500, 'synthesis_failed', 'Chatterbox Multilingual could not finish generating speech.') from exc
        finally:
            self.model.conds = original
