"""Inspect local TTS prerequisites without importing engines or downloading weights."""

from ..readiness import ModelReadiness, ServiceReadiness, package_present, service_state
from .chatterbox import RUNTIME_MESSAGE
from .models import CHATTERBOX_MODEL, DEFAULT_MODEL_ALIAS, POCKET_VOICES


def nonempty_file(path):
    try:
        return path.is_file() and path.stat().st_size > 0
    except OSError:
        return False


def model_readiness(speech, model, route):
    config = speech.settings.tts
    files = 'unknown'
    issue = None
    loading = False
    if model == 'pocket-tts':
        installed = package_present('pocket_tts')
        language = POCKET_VOICES[config.default_voice]
        folder = speech.bundles.locate(language)
        if folder:
            required = ['model.safetensors', 'tokenizer.json', f'voices/{config.default_voice}.safetensors']
            missing = [name for name in required if not nonempty_file(folder / name)]
            files = 'missing' if missing else 'present'
            if missing:
                issue = 'Missing or empty Pocket bundle files: ' + ', '.join(missing)
        loaded = speech.pocket_worker.resident == language
        loading = POCKET_VOICES.get(speech.pocket_worker.active_selection) == language
    elif model == CHATTERBOX_MODEL:
        installed = speech.chatterbox.runtime_installed()
        loaded = speech.chatterbox_worker.resident is not None
        loading = speech.chatterbox_worker.active_selection is not None
        if config.chatterbox_voice != 'builtin' and speech.chatterbox.reference(config.chatterbox_voice) is None:
            files, issue = 'missing', 'The configured Chatterbox reference voice is missing.'
        if not installed:
            issue = RUNTIME_MESSAGE
    else:
        installed = package_present('piper_tts') and package_present('onnxruntime')
        name = model.removeprefix('piper/')
        loaded = speech.piper_worker.resident == name
        selection = speech.piper_worker.active_selection
        loading = bool(selection and selection[0] == name)
        path = speech.piper_files.locate(name)
        files = 'present' if route and path and nonempty_file(path) else 'missing'
        if files == 'missing':
            issue = 'The Piper weights or their matching configuration are missing or invalid.'
    if route and route.default_voice not in route.voices:
        issue = issue or 'The configured default voice or speaker is unavailable.'
    previous = speech.inference_results.get(model)
    result = previous[0] if previous else None
    verified = bool(result and result.success and route and route.worker.process is previous[1]
                    and route.worker.resident is not None)
    runtime = 'verified' if loaded or verified else 'detected' if installed else 'missing'
    if not config.enabled:
        status, detail = 'disabled', 'Speech synthesis is disabled.'
    elif not installed or issue:
        status, detail = 'unavailable', issue or 'The local synthesis runtime is missing.'
    elif loading and not loaded:
        status, detail = 'loading', 'Waiting for first audio from the synthesis worker.'
    elif result and not result.success:
        status, detail = 'unavailable', result.detail
    elif verified:
        status, detail = 'ready', 'Completed synthesis with the configured default voice.'
        files = 'present'
    else:
        status, detail = 'unverified', 'The current worker has not completed synthesis with this default voice.'
    return ModelReadiness(id=model, status=status, runtime=runtime, files=files, loaded=loaded,
                               last_inference=result, detail=detail, aliases=[DEFAULT_MODEL_ALIAS] if model == config.default_model else [])


def synthesis_readiness(speech):
    config = speech.settings.tts
    rows = [model_readiness(speech, model, speech._route(model, config)) for model in config.model_ids()]
    default = next(row.status for row in rows if row.id == config.default_model)
    return ServiceReadiness(service='tts', status=service_state(row.status for row in rows),
                            models=rows, default_model=config.default_model, selectors={DEFAULT_MODEL_ALIAS: default})
