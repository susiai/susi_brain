"""Measure Brain's local speech engines in a separate process with installed weights."""

import argparse
import json
import sys
from pathlib import Path
from statistics import median
from threading import Event
from time import perf_counter

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


def report(**values):
    print(json.dumps(values, ensure_ascii=False), flush=True)


def stt(args):
    from src.stt.local import ModelFiles, WhisperTranscriber, transcribe

    started = perf_counter()
    files = ModelFiles(args.directory / 'whisper-models', args.directory / 'data')
    model = files.load(args.model)
    report(model=args.model, load_seconds=perf_counter() - started)
    if args.no_encoder_cache:
        if not isinstance(model, WhisperTranscriber) or model.window_encoder is None:
            raise ValueError('The encoder-cache comparison requires Whisper on CPU.')
        model.model.encoder = model.window_encoder.encoder
        model.window_encoder = None
    options = {'language': args.language} if args.language else {}
    output = 'verbose_json' if args.words else 'json'
    if args.words:
        options['word_timestamps'] = True

    def recognize():
        result, duration = transcribe(args.audio, model, options, output, ['word'], 3600)
        return duration, {'text': result['text'], 'device': getattr(model, 'device', None)}

    return recognize


def tts(args):
    from src.tts.models import CHATTERBOX_MODEL, PIPER_NAME, POCKET_VOICES, ChatterboxLanguage
    from src.tts.worker import SAMPLE_RATE
    from src.tts.worker_process import engine_for

    if args.model == CHATTERBOX_MODEL:
        engine_name = CHATTERBOX_MODEL
        voice = (args.voice or 'builtin', ChatterboxLanguage(args.language or 'de').value)
    else:
        if args.language:
            raise ValueError('Pocket and Piper select the language through the voice or model.')
        if args.model == 'pocket-tts':
            engine_name = args.model
            voice = args.voice or 'juergen'
            if voice not in POCKET_VOICES:
                raise ValueError('Unknown Pocket voice.')
        elif args.model.startswith('piper/') and PIPER_NAME.fullmatch(args.model[6:]):
            engine_name = 'piper'
            voice = (args.model[6:], int(args.voice or 0))
        else:
            raise ValueError('Choose a concrete Pocket, Piper or Chatterbox model ID.')
    engine = engine_for(engine_name, args.directory, args.directory / 'data')

    def generate():
        started = perf_counter()
        first = None
        size = 0
        for chunk in engine.generate(args.text, voice, Event()):
            if first is None and chunk:
                first = perf_counter() - started
            size += len(chunk)
        if not size:
            raise RuntimeError('No audio was generated.')
        return size / (2 * SAMPLE_RATE), {'first_audio_seconds': first, 'device': engine.device}

    return generate


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--directory', type=Path, default=Path.cwd(), help='Parent of the local model directories')
    parser.add_argument('--repeats', type=int, default=3, help='Measured runs after the first request')
    parser.add_argument('--seed', type=int, help='Reset the PyTorch seed before each measured inference')
    parser.add_argument('--threads', type=int, help='Override PyTorch intra-op threads for warm CPU Whisper/Pocket runs')
    commands = parser.add_subparsers(dest='service', required=True)
    speech = commands.add_parser('tts')
    speech.add_argument('model')
    speech.add_argument('text')
    speech.add_argument('--voice')
    speech.add_argument('--language')
    recognition = commands.add_parser('stt')
    recognition.add_argument('model')
    recognition.add_argument('audio', type=Path)
    recognition.add_argument('--language')
    recognition.add_argument('--words', action='store_true')
    recognition.add_argument('--no-encoder-cache', action='store_true', help='Compare the original Whisper CPU encoder')
    args = parser.parse_args()
    if args.repeats < 1 or args.threads is not None and args.threads < 1:
        parser.error('Thread and repeat counts must be positive.')
    if args.threads and not (args.model == 'pocket-tts' or args.service == 'stt' and '/' not in args.model):
        parser.error('--threads requires Pocket TTS or Whisper.')
    measure = stt(args) if args.service == 'stt' else tts(args)
    warm = []
    for index in range(args.repeats + 1):
        if args.seed is not None:
            import torch
            torch.manual_seed(args.seed)
        if index == 1 and args.threads:
            if details['device'] != 'cpu':
                parser.error('--threads requires a CPU run.')
            import torch
            torch.set_num_threads(args.threads)
        started = perf_counter()
        duration, details = measure()
        elapsed = perf_counter() - started
        report(model=args.model, run=index, phase='warm' if index else 'first',
               seconds=elapsed, audio_seconds=duration, realtime=duration / elapsed, **details)
        if index:
            warm.append(elapsed)
    report(model=args.model, warm_runs=len(warm), median_warm_seconds=median(warm))


if __name__ == '__main__':
    main()
