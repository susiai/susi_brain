"""Local transcription model loaders, audio decoding and response formats."""

import json
import logging
import os
import struct
import subprocess
from pathlib import Path

from fastapi.responses import PlainTextResponse

from ..shared.devices import on_device, torch_candidates
from .models import CHECKPOINT_NAME, VOSK_NAME
from .extensions import InstalledEngines
from ..shared.http.errors import ServiceError


logger = logging.getLogger(__name__)


class ModelFiles:
    def __init__(self, directory: Path, data_path: Path):
        self.data_path = data_path.resolve()
        self.directory = directory
        self.vosk_directory = directory.with_name('vosk-models')
        self.extensions = InstalledEngines(directory.with_name('stt-models'))

    def private_directory(self, directory=None):
        directory = directory or self.directory
        return not directory.is_symlink() and not directory.resolve().is_relative_to(self.data_path)

    def checkpoints(self):
        if not self.private_directory():
            return []
        return sorted(p.name for p in self.directory.glob('*.pt')
                      if CHECKPOINT_NAME.fullmatch(p.name) and not p.is_symlink() and p.is_file())

    def vosk_models(self):
        if not self.private_directory(self.vosk_directory):
            return []
        return sorted('vosk/' + p.name for p in self.vosk_directory.glob('*')
                      if VOSK_NAME.fullmatch('vosk/' + p.name) and not p.is_symlink() and p.is_dir())

    def available(self):
        import whisper
        extensions = self.extensions.catalogue() if self.private_directory(self.extensions.directory) else {}
        return {'presets': whisper.available_models(), 'checkpoints': self.checkpoints(),
                'vosk_models': self.vosk_models(), 'engine_models': extensions}

    def load(self, name):
        if name.startswith('vosk/'):
            from vosk import Model
            path = self.vosk_directory / name.split('/')[1]
            if name not in self.vosk_models() or any(p.is_symlink() for p in path.rglob('*')):
                raise ValueError('Choose an installed Vosk directory without symbolic links.')
            return VoskTranscriber(Model(str(path)))
        if '/' in name:
            if not self.private_directory(self.extensions.directory):
                raise ValueError('The transcription model directory must be private.')
            return self.extensions.load(name)
        import whisper
        if name.endswith('.pt'):
            if name not in self.checkpoints():
                raise FileNotFoundError(name)
            name = str(self.directory / name)
        elif name not in whisper.available_models():
            raise ValueError('Unknown Whisper preset.')
        return WhisperTranscriber(name)


class WhisperTranscriber:
    def __init__(self, name):
        self.name = name
        self.device = None
        on_device(torch_candidates(), self.load)

    def load(self, device):
        import whisper
        if device == 'mps':
            # Sparse alignment-head indices are read by Python for word timestamps.
            # Keep that buffer on CPU while moving all inference weights to Metal.
            model = whisper.load_model(self.name, device='cpu')
            heads = model.alignment_heads
            model.alignment_heads = None
            model.to(device)
            model.alignment_heads = heads
        else:
            model = whisper.load_model(self.name, device=device)
        self.window_encoder = None
        if device == 'cpu' and getattr(model, 'encoder', None) is not None:
            from .whisper_encoder import WindowEncoder
            self.window_encoder = model.encoder = WindowEncoder(model.encoder)
        self.model, self.device = model, device
        logger.info('Loaded Whisper %s on %s', self.name, device)

    def transcribe(self, samples, **options):
        from whisper.tokenizer import LANGUAGES
        if 'language' in options and options['language'] not in LANGUAGES:
            raise ServiceError(400, 'invalid_language', 'Choose a language code supported by Whisper.')
        def recognize(device):
            if device != self.device:
                self.load(device)
            decode_options = options | {'fp16': False} if device in ('mps', 'cpu') else options
            try:
                return self.model.transcribe(samples, **decode_options)
            finally:
                if self.window_encoder is not None:
                    self.window_encoder.clear()

        return on_device(torch_candidates(self.device), recognize)


class VoskTranscriber:
    def __init__(self, model):
        self.model = model

    def transcribe(self, samples, **options):
        pcm = (samples.clip(-1, 1) * 32767).round().astype('<i2').tobytes()
        return self.recognize_pcm(pcm, True, options)

    def recognize_pcm(self, pcm, timed, options):
        from vosk import KaldiRecognizer
        if set(options) - {'word_timestamps'}:
            raise ServiceError(400, 'unsupported_option', 'Vosk uses its model language and accepts no decoding overrides.')
        recognizer = KaldiRecognizer(self.model, SAMPLE_RATE)
        recognizer.SetWords(timed)
        texts, segments = [], []

        def add_result(raw):
            value = json.loads(raw)
            if value.get('text'):
                texts.append(value['text'])
            words = value.get('result', [])
            if words:
                segments.append({'id': len(segments), 'text': value['text'], 'start': words[0]['start'],
                                 'end': words[-1]['end'], 'words': words})
        for offset in range(0, len(pcm), 16000):
            if recognizer.AcceptWaveform(pcm[offset:offset + 16000]):
                add_result(recognizer.Result())
        add_result(recognizer.FinalResult())
        return {'text': ' '.join(texts), 'segments': segments}


SAMPLE_RATE = 16000


PCM_FORMAT = struct.pack('<HHIIHH', 1, 1, SAMPLE_RATE, SAMPLE_RATE * 2, 2, 16)


def native_wav(path, max_seconds):
    """Read an unambiguous mono s16le WAV directly. Other layouts go through FFmpeg."""
    with open(path, 'rb') as source:
        size = os.fstat(source.fileno()).st_size
        header = source.read(12)
        if len(header) != 12 or struct.unpack('<4sI4s', header) != (b'RIFF', size - 8, b'WAVE'):
            return None
        matched = False
        for _ in range(64):
            header = source.read(8)
            if len(header) != 8:
                break
            kind, length = struct.unpack('<4sI', header)
            end = source.tell() + length
            if end > size:
                break
            if kind == b'fmt ':
                if matched or length != 16 or source.read(16) != PCM_FORMAT:
                    break
                matched = True
            elif kind == b'data':
                if not matched or not length or length % 2 or end != size:
                    break
                if length > max_seconds * SAMPLE_RATE * 2:
                    raise ServiceError(413, 'audio_too_long', f'The recording exceeds {max_seconds} seconds of decoded audio.')
                pcm = source.read(length)
                return pcm if len(pcm) == length else None
            elif kind not in (b'JUNK', b'FLLR', b'PAD '):
                break
            source.seek(end + length % 2)
    return None


def decode_pcm(path, max_seconds):
    limit = max_seconds * SAMPLE_RATE * 2
    pcm = native_wav(path, max_seconds)
    if pcm is not None:
        return pcm
    command = ['ffmpeg', '-nostdin', '-v', 'error', '-threads', '1', '-protocol_whitelist', 'file,pipe', '-i', str(path),
               '-map', '0:a:0', '-f', 's16le', '-ac', '1', '-ar', str(SAMPLE_RATE), 'pipe:1']
    with subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL) as decoder:
        try:
            pcm = decoder.stdout.read(limit + 2)
            if len(pcm) > limit:
                raise ServiceError(413, 'audio_too_long', f'The recording exceeds {max_seconds} seconds of decoded audio.')
            if decoder.wait() or not pcm:
                raise ServiceError(400, 'invalid_audio', 'FFmpeg could not decode audio samples from the uploaded file.')
        finally:
            if decoder.poll() is None:
                decoder.kill()
    return pcm


def decode_audio(path, max_seconds):
    import numpy as np
    samples = np.frombuffer(decode_pcm(path, max_seconds), dtype='<i2').astype('float32')
    samples /= 32768
    return samples


def transcribe(path, model, options, output, granularities, max_seconds):
    if isinstance(model, VoskTranscriber):
        pcm = decode_pcm(path, max_seconds)
        duration = len(pcm) / (2 * SAMPLE_RATE)
        result = model.recognize_pcm(pcm, output not in ('json', 'text'), options)
    else:
        samples = decode_audio(path, max_seconds)
        duration = len(samples) / SAMPLE_RATE
        result = model.transcribe(samples, **options)
    if output not in ('json', 'text') and 'segments' not in result:
        raise ServiceError(400, 'unsupported_format', 'This model returns plain transcripts without timestamps.')
    return format_transcript(result, output, duration, granularities), duration


def format_transcript(result, output, duration, granularities):
    text = result['text']
    if output == 'json':
        return {'text': text}
    if output == 'text':
        return PlainTextResponse(text)
    segments = result['segments']
    if output == 'verbose_json':
        transcript = dict(task='transcribe', text=text, duration=duration)
        if 'language' in result:
            transcript['language'] = result['language']
        if 'segment' in granularities:
            transcript['segments'] = [{k: v for k, v in segment.items() if k != 'words'} for segment in segments]
        if 'word' in granularities:
            transcript['words'] = [{k: word[k] for k in ('word', 'start', 'end')}
                                   for segment in segments for word in segment.get('words', [])]
        return transcript

    from whisper.utils import format_timestamp
    srt = output == 'srt'
    lines = [] if srt else ['WEBVTT', '']
    for index, segment in enumerate(segments, 1):
        start, end = [format_timestamp(segment[key], always_include_hours=True, decimal_marker=',' if srt else '.')
                      for key in ('start', 'end')]
        if srt:
            lines.append(str(index))
        lines.extend([f'{start} --> {end}', segment['text'].strip(), ''])
    return PlainTextResponse('\n'.join(lines) + '\n', media_type='application/x-subrip' if srt else 'text/vtt')
