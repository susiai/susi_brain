"""Check accelerator selection independently of the test host's hardware."""

from pathlib import Path
import sys
from threading import Event
from types import SimpleNamespace

import pytest
import torch

from src.shared.devices import stream_on_device, torch_candidates
from src.stt.local import WhisperTranscriber
from src.tts import chatterbox, piper, speech_service


@pytest.mark.parametrize('cuda,metal,expected', [
    (True, True, ['cuda', 'mps', 'cpu']), (True, False, ['cuda', 'cpu']),
    (False, True, ['mps', 'cpu']), (False, False, ['cpu']),
])
def test_device_order(monkeypatch, cuda, metal, expected):
    monkeypatch.setattr(torch.cuda, 'is_available', lambda: cuda)
    monkeypatch.setattr(torch.backends.mps, 'is_available', lambda: metal)
    assert torch_candidates() == expected


def test_whisper_keeps_alignment_indices_on_cpu_and_falls_back_on_inference(monkeypatch):
    import whisper
    attempts = []
    heads = torch.tensor([[False, True]]).to_sparse()

    class Model:
        alignment_heads = heads

        def to(self, device):
            assert self.alignment_heads is None
            self.device = device

        def transcribe(self, samples, **options):
            assert self.alignment_heads is heads
            attempts.append((self.device, options))
            if self.device == 'mps':
                raise RuntimeError('operator unavailable on MPS')
            return {'text': 'hello'}

    def load(name, device):
        assert name == 'tiny'
        if device == 'cuda':
            raise RuntimeError('CUDA out of memory')
        model = Model()
        model.device = device
        return model

    monkeypatch.setattr(torch.cuda, 'is_available', lambda: True)
    monkeypatch.setattr(torch.backends.mps, 'is_available', lambda: True)
    monkeypatch.setattr(whisper, 'load_model', load)
    model = WhisperTranscriber('tiny')
    assert model.device == 'mps'
    for _ in range(2):
        assert model.transcribe([]) == {'text': 'hello'}
    assert attempts == [('mps', {'fp16': False}), ('cpu', {'fp16': False}), ('cpu', {'fp16': False})]


@pytest.mark.parametrize('offline', [True, False])
@pytest.mark.parametrize('cuda,expected', [(True, 'cuda'), (False, 'cpu')])
def test_pocket_avoids_metal_and_caches_voice(monkeypatch, tmp_path, offline, cuda, expected):
    events = []
    class Model:
        sample_rate = 24000

        def to(self, device):
            events.append(('move', device))
            return self

        def get_state_for_audio_prompt(self, source):
            events.append(('voice', str(source)))
            return {}

        def generate_audio_stream(self, state, text, stop):
            yield torch.ones(8)

    folder = tmp_path if offline else None
    if offline:
        (tmp_path / 'voices').mkdir()
        (tmp_path / 'voices/juergen.safetensors').touch()
    engine = speech_service.PocketEngine(SimpleNamespace(locate=lambda lang: folder))
    monkeypatch.setattr(torch.cuda, 'is_available', lambda: cuda)
    monkeypatch.setattr(torch.backends.mps, 'is_available', lambda: True)
    if offline:
        monkeypatch.setattr(speech_service, 'load_bundle', lambda folder, language: Model())
    else:
        monkeypatch.setattr(speech_service, 'load_pocket', lambda language: Model())
    for _ in range(2):
        assert list(engine.generate('Hallo.', 'juergen', Event()))
    assert [event for event, _ in events] == (['move', 'voice'] if cuda else ['voice'])
    assert engine.device == expected


def test_chatterbox_reuses_working_device_after_first_sentence_fails(monkeypatch, tmp_path):
    loads = []
    def load(device):
        loads.append(device)
        def generate(*args, **kwargs):
            if device == 'cuda':
                raise RuntimeError('CUDA kernel unavailable')
            return torch.ones(8)
        return SimpleNamespace(sr=24000, conds='builtin', generate=generate)
    monkeypatch.setattr(chatterbox, 'load_model', load)
    monkeypatch.setattr(torch.cuda, 'is_available', lambda: True)
    monkeypatch.setattr(torch.backends.mps, 'is_available', lambda: False)
    engine = chatterbox.ChatterboxEngine(tmp_path, tmp_path / 'public')
    for _ in range(2):
        assert list(engine.generate('Hello.', ('builtin', 'en'), Event()))
    assert loads == ['cuda', 'cpu'] and engine.device == 'cpu'


def test_piper_respects_onnx_providers_and_detects_silent_cuda_fallback(tmp_path, monkeypatch):
    from src.shared.devices import on_device
    attempts = []
    class Session:
        providers = ['CPUExecutionProvider']

        def get_providers(self):
            return self.providers

    def load(path, use_cuda, download_dir):
        attempts.append(use_cuda)
        return SimpleNamespace(session=Session())

    def session(path, providers):
        assert Path(path) == tmp_path / 'voice.onnx'
        attempts.append(providers)
        return SimpleNamespace(get_providers=lambda: ['CoreMLExecutionProvider', 'CPUExecutionProvider'])

    class Voice(SimpleNamespace):
        pass

    Voice.load = staticmethod(load)
    ort = SimpleNamespace(InferenceSession=session, get_available_providers=lambda: [
        'CPUExecutionProvider', 'CoreMLExecutionProvider', 'CUDAExecutionProvider'])
    monkeypatch.setitem(sys.modules, 'onnxruntime', ort)
    monkeypatch.setitem(sys.modules, 'piper_tts', SimpleNamespace(PiperVoice=Voice, PiperConfig=SimpleNamespace(from_dict=dict)))
    (tmp_path / 'voice.onnx.json').write_text('{}')
    voice = on_device(piper.piper_devices(), lambda device: piper.load_piper(tmp_path / 'voice.onnx', device))
    assert attempts == [True, [('CoreMLExecutionProvider', {'MLComputeUnits': 'CPUAndGPU'}), 'CPUExecutionProvider']]
    assert voice.session.get_providers()[0] == 'CoreMLExecutionProvider'


def test_device_fallback_never_replays_published_audio_or_retries_invalid_input():
    devices = []
    def generate(device):
        devices.append(device)
        yield b'first'
        raise RuntimeError('CUDA error')
    stream = stream_on_device(['cuda', 'cpu'], generate)
    assert next(stream) == b'first'
    with pytest.raises(RuntimeError, match='CUDA'):
        next(stream)
    assert devices == ['cuda']

    def invalid(device):
        devices.append(device)
        raise ValueError('Invalid text')
    with pytest.raises(ValueError, match='Invalid text'):
        list(stream_on_device(['cuda', 'cpu'], invalid))
    assert devices == ['cuda', 'cuda']
