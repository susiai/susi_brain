"""Exercise the lossless fast paths and the boundaries of inference caches."""

import wave

import pytest
import torch

from src.shared.http.errors import ServiceError
from src.stt.local import PCM_FORMAT, WhisperTranscriber, native_wav
from src.stt.whisper_encoder import WindowEncoder


def test_native_wav_samples_limits_and_fallback(tmp_path):
    path = tmp_path / 'fixture.wav'
    pcm = bytes(range(256)) * 125
    with wave.open(str(path), 'wb') as audio:
        audio.setparams((1, 2, 16000, 0, 'NONE', ''))
        audio.writeframes(pcm)
    assert native_wav(path, 1) == pcm
    with pytest.raises(ServiceError) as error:
        native_wav(path, 0)
    assert error.value.status == 413
    original = path.read_bytes()
    path.write_bytes(original.replace(PCM_FORMAT, b'\x03' + PCM_FORMAT[1:], 1))
    assert native_wav(path, 1) is None
    path.write_bytes(original[:-2])
    assert native_wav(path, 1) is None


def test_whisper_window_cache_and_cleanup_on_success_and_failure(monkeypatch):
    import whisper
    from src.stt import local

    class Model:
        encoder = torch.nn.Identity()
        fail = False

        def transcribe(self, mel, **options):
            first = self.encoder(mel)
            assert self.encoder(mel.clone()) is first
            from whisper.model import disable_sdpa
            with disable_sdpa():
                alternate = mel.clone()
                assert self.encoder(alternate) is alternate
            assert self.encoder(mel.double()).dtype == torch.double
            assert torch.equal(self.encoder(mel + 1), mel + 1)
            if self.fail:
                raise ValueError('decoding failed')
            return {'text': 'ok'}

    model = Model()
    monkeypatch.setattr(whisper, 'load_model', lambda *args, **kwargs: model)
    monkeypatch.setattr(local, 'torch_candidates', lambda *args: ['cpu'])
    transcriber = WhisperTranscriber('tiny')
    assert isinstance(model.encoder, WindowEncoder)
    assert transcriber.transcribe(torch.ones(2)) == {'text': 'ok'}
    assert model.encoder.window is model.encoder.features is None
    model.fail = True
    with pytest.raises(ValueError, match='decoding failed'):
        transcriber.transcribe(torch.zeros(2))
    assert model.encoder.window is model.encoder.features is None


def test_vosk_plain_and_timed_requests_use_the_original_pcm(monkeypatch, tmp_path):
    import vosk
    from src.stt.local import VoskTranscriber, transcribe

    pcm = b'\x00\x80\xff\x7f' * 16
    path = tmp_path / 'peaks.wav'
    with wave.open(str(path), 'wb') as audio:
        audio.setparams((1, 2, 16000, 0, 'NONE', ''))
        audio.writeframes(pcm)

    class Recognizer:
        def SetWords(self, enabled):
            flags.append(enabled)

        def AcceptWaveform(self, samples):
            assert samples == pcm
            return False

        def FinalResult(self):
            if flags[-1]:
                return '{"text":"yes","result":[{"word":"yes","start":0,"end":0.002}]}'
            return '{"text":"yes"}'

    flags = []
    monkeypatch.setattr(vosk, 'KaldiRecognizer', lambda model, rate: Recognizer())
    for output in ['json', 'text', 'verbose_json', 'srt', 'vtt']:
        result, duration = transcribe(path, VoskTranscriber(object()), {}, output, ['word'], 1)
        assert duration == .002
        if output == 'verbose_json':
            assert result['words'] == [{'word': 'yes', 'start': 0, 'end': .002}]
        elif output == 'json':
            assert result == {'text': 'yes'}
        else:
            assert b'yes' in result.body
    assert flags == [False, False, True, True, True]
