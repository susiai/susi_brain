# Local speech performance

When the caller knows the language of a recording, pass its code in the multipart `language` field or enter it under **Spoken language (Whisper)** in the transcription playground. A German or English hint cut 23–43% from the warm recognition time of the three multilingual Whisper checkpoints measured here. Leave the field empty to detect the language. A wrong language hint can change the transcript.

## Model order in the interface

The playgrounds and configuration pages place faster models first using warm CPU inference on Apple Silicon as the reference. A browser on another computer sees the same order. The selected model and saved synthesis default take precedence when a selector opens.

| Service | Estimated order, fastest first |
| --- | --- |
| Transcription, short recordings | Whisper Tiny → Whisper Base → Vosk Small → Whisper Small → Whisper Turbo → Whisper Medium → Whisper Large |
| Synthesis, sustained audio throughput | Piper → Pocket TTS → Chatterbox Multilingual |

The synthesis comparison measured Thorsten High and Pocket with real weights. Other Piper models share the Piper estimate, with the measured preset first. Chatterbox's position is provisional. For streaming, Pocket delivered its first PCM chunk sooner than Piper in the warm runs, even though Piper finished the utterance sooner.

The recognition order uses the real transcription times below. To place the unmeasured Whisper sizes, an additional CPU comparison ran the corresponding architectures with synthetic weights, one 30-second input window and 16 decoder calls. Median compute times across three runs were 0.13 s (Tiny), 0.29 s (Base), 0.71 s (Small), 1.65 s (Turbo) and 2.24 s (Medium). These timings estimate relative computational cost. Actual recordings can change the order, as the longer Turbo trial below illustrates. English-only variants and aliases share their model family's position. Uploaded checkpoints, Vosk IDs that do not identify a small model and third-party engines appear under unknown speed. [Whisper model families](https://github.com/openai/whisper#available-models-and-languages)

## Recognition

Measurements used Python 3.12.16 on Apple Silicon with PyTorch 2.14.1 on CPU, openai-whisper 20250625 and Vosk 0.3.44. The short German recording lasted 3.90 seconds and the short English recording 2.59 seconds. Each Whisper entry is the median of four warm recognitions across both recordings with the same model. Model load is a separate single measurement from local weight files.

| Whisper checkpoint | Load | Detect language | Supply language | Time saved |
| --- | ---: | ---: | ---: | ---: |
| Tiny | 0.30 s | 0.197 s | 0.152 s | 23% |
| Large-v3 Turbo | 3.41 s | 3.004 s | 1.701 s | 43% |
| Large-v3 | 6.30 s | 5.519 s | 3.943 s | 29% |

Both language settings produced the same transcript for each model on each recording. Large-v3 matched both reference sentences. Tiny and Turbo made recognition errors on these tongue twisters. Reducing the number of CPU threads from the host default of 16 to four slowed the two large models.

Whisper can run its acoustic encoder more than once for the same audio window during language detection and decoding retries. The CPU worker now reuses the most recent identical window within one transcription. It releases the features after every request, including failures. Word alignment runs with Whisper's own attention kernel. Each accelerator retains its native execution path.

In an alternating baseline/optimized/optimized/baseline trial on Turbo, a 32.7-second input built by repeating the German recording took **4.97 → 3.55 seconds** with auto-detection. The encoder ran twice instead of three times. On the same recording Tiny took 6.89 → 6.58 seconds, and Large-v3 took 114.66 → 106.21 seconds. Both reduced eight encoder calls to two. All three checkpoints returned identical token sequences to their respective baselines. For a short clip with a forced second decoding attempt the median was **3.45 → 2.26 seconds** with identical output tokens. The forced retry measures its cost when it occurs. Short auto-detected clips with different padding in the two passes showed essentially equal times, about 3.0 seconds. A repeated sentence exercises overlapping windows and fallback but is a poor proxy for conversational accuracy.

For mono 16 kHz, signed 16-bit PCM WAV uploads, the worker can read the original samples directly. On a fixture, median decoding took **0.055 ms** across 25 runs compared with **38.8 ms** through FFmpeg and returned identical samples. Other formats still use the bounded FFmpeg decoder. Vosk also consumes those PCM bytes directly and requests word alignment only for output formats with timings. With the English small model and four paired runs per recording, transcription fell from **653 to 601 ms** for the “clam” recording and **681 to 621 ms** for “Peter Piper”. Each pair returned the same text.

## Synthesis

Pocket TTS 4.0.1 and Piper 1.9.0 with ONNX Runtime 1.32.0 synthesized fixed two-sentence inputs. Each warm time is the median of three generations after model and voice preparation. Throughput means seconds of generated audio per second of computation. Time to first audio is measured at the first nonempty PCM chunk. HTTP transfer, queuing and MP3 encoding are outside these measurements. For playback as synthesis progresses, use the Realtime interface or request `response_format=pcm` or `wav`. The default MP3 response collects the full utterance before encoding.

| Pocket voice on CPU | Warm time, 1 → 4 threads | First audio, 1 → 4 threads | Warm throughput, 4 threads |
| --- | ---: | ---: | ---: |
| German, Juergen | 952 → 909 ms | 65 → 62 ms | 3.78× |
| English, Alba | 849 → 815 ms | 65 → 64 ms | 3.73× |

The Apple Silicon CPU worker now uses up to four intra-op threads for Pocket. Two and eight threads were also tested. Both were slower than four for these sentences. INT8 took 1.29 seconds for German and 0.88 seconds for English at four threads. The shipped floating-point model, sampling parameters and voice embeddings remain the defaults. With the same seed, the warm one- and four-thread runs produced byte-identical PCM for both sentences.

For **Piper Thorsten High**, ONNX Runtime's automatic CPU thread count reached **10.1×** real time in the thread sweep. Fixed counts of one, four and eight reached **1.5×**, **5.3×** and **9.9×** respectively. The worker uses ONNX's automatic sizing. On a host advertising CoreML, it now requests CoreML and CPU during initial session creation, saving a redundant CPU session initialization. In four alternating fresh processes (old/new/new/old), median time to first audio on the local CoreML-to-CPU fallback fell from 1.52 to 1.20 seconds. Warm throughput was 9.84× before and 9.76× after. CoreML could not create its compiler working directory in this environment, including with a writable model cache. CUDA was unavailable.

As a content check, Whisper Turbo transcribed the German Piper and German/English Pocket samples from both sides of the comparison. All words in all six samples matched the input after normalizing punctuation, case and the numeral eight. This check covers the two test sentences. Listening quality across voices and longer texts needs a broader evaluation.

For **Chatterbox Multilingual**, the worker retains the conditioning for the most recently used reference WAV. Repeated sentences and requests for the same voice and language can reuse it. Replacing the WAV, changing language or reloading the model invalidates the entry. The built-in voice is restored after each request. The runtime and model weights were unavailable locally, so the reference-reuse behavior was tested with an instrumented model. Its latency and synthesis quality still need measurement with real weights. Only the German and English Pocket models, Thorsten High, the three listed Whisper checkpoints and the small English Vosk model had local weights for these trials.

## Repeat the measurements

Run from the checkout with installed weights and an idle host. Each invocation starts a separate process and leaves the server configuration alone. The probe calls the same engine and decoding functions as the workers. It prints JSON lines for model load (STT), the first request, each warm request, time to first audio (TTS), total time, audio duration and throughput. On STT the first request follows model loading. On TTS it includes lazy model and voice loading. To measure a user's wait including queue and transport, use the service access log alongside the engine measurements.

```sh
.venv/bin/python scripts/benchmark_speech.py --seed 121 stt large-v3-turbo test/wav/test_german_markus_franz.wav
.venv/bin/python scripts/benchmark_speech.py --seed 121 stt large-v3-turbo test/wav/test_german_markus_franz.wav --language de
.venv/bin/python scripts/benchmark_speech.py --seed 121 --threads 1 tts pocket-tts "Guten Morgen. Der nächste Zug fährt um acht Uhr nach Berlin." --voice juergen
.venv/bin/python scripts/benchmark_speech.py --seed 121 --threads 4 tts pocket-tts "Guten Morgen. Der nächste Zug fährt um acht Uhr nach Berlin." --voice juergen
.venv/bin/python scripts/benchmark_speech.py tts piper/de_DE-thorsten-high "Guten Morgen. Der nächste Zug fährt um acht Uhr nach Berlin."
.venv/bin/python scripts/benchmark_speech.py tts chatterbox-multilingual "Guten Morgen. Der nächste Zug fährt um acht Uhr nach Berlin." --language de --voice builtin
```

Use a recording longer than 30 seconds with and without `--no-encoder-cache` to compare Whisper's CPU encoder paths. Add `--words` to measure word timestamps. To measure Vosk, use an installed model ID such as `vosk/english` and omit the language hint. For Chatterbox, compare the first and warm requests with an installed reference voice. On Linux/NVIDIA and unrestricted Apple hardware, the reported device identifies the backend that actually completed each request.
