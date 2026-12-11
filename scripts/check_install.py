"""Check the installed Brain package and its offline assets without starting a server."""

import argparse
from importlib.util import find_spec
from pathlib import Path
from tempfile import TemporaryDirectory

from susi_brain.calibration import VISION_IMAGE
from susi_brain.config import ComputeSettings
from susi_brain.main import create_compute_app
from susi_brain.shared.web.assets import PUBLIC_ASSETS, STATIC
from susi_brain.shared.web.swagger import VENDOR
from susi_brain.terminal_capture import capture_terminal
from susi_brain.web import ASSETS, PAGES, PREFIX, render_page


def check_speech_runtimes():
    import soundfile
    import torchaudio
    import vosk
    import whisper
    from huggingface_hub import hf_hub_download
    from scipy.signal import resample_poly
    from onnxruntime import InferenceSession
    from piper_tts import PiperConfig, PiperVoice, SynthesisConfig
    from pocket_tts import TTSModel
    from susi_brain.stt.whisper_encoder import WindowEncoder
    from susi_brain.tts.chatterbox import multilingual_runtime
    from susi_brain.tts.models import ChatterboxLanguage

    assert callable(hf_hub_download) and callable(resample_poly) and callable(WindowEncoder)
    assert callable(soundfile.read) and callable(torchaudio.load)
    assert 'base' in whisper.available_models() and callable(vosk.KaldiRecognizer)
    assert callable(TTSModel.load_model) and callable(InferenceSession)
    assert callable(PiperConfig.from_dict) and callable(PiperVoice.synthesize)
    assert SynthesisConfig(speaker_id=0).speaker_id == 0
    for module in ('pyopenjtalk', 'tltk', 'g2pw', 'unicode_rbnf'):
        if find_spec(module) is None:
            raise ModuleNotFoundError(f'Missing Piper language dependency: {module}')
    assert set(multilingual_runtime().get_supported_languages()) == set(ChatterboxLanguage)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--check-terminal', action='store_true', help='Exercise inherited pipes as the runtime user.')
    options = parser.parse_args()
    check_speech_runtimes()
    with TemporaryDirectory() as directory:
        app = create_compute_app(ComputeSettings(endpoints=[], speech=[]),
                                 config_path=Path(directory) / 'config.json')
        if options.check_terminal:
            terminal = Path(directory) / 'terminal'
            with capture_terminal(terminal, Path(directory) / 'data'):
                print('Terminal archive smoke test', flush=True)
            assert 'Terminal archive smoke test' in next(terminal.glob('terminal-*.jsonl')).read_text()
        paths = app.openapi()['paths']
        for view in PAGES:
            assert f'/{view}.html' in paths
            render_page(view, PREFIX)

    files = [VISION_IMAGE, STATIC / 'swagger.css']
    files.extend(STATIC / filename for filename, _, _ in ASSETS.values())
    files.extend(path for path, _ in PUBLIC_ASSETS.values())
    files.extend(VENDOR / name for name in ('swagger-ui-bundle.js', 'swagger-ui.css', 'favicon-32x32.png'))
    for path in files:
        if not path.is_file():
            raise FileNotFoundError(path)


if __name__ == '__main__':
    main()
