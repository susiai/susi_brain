import asyncio
import io
import json
import tempfile
import wave

import httpx
import requests
from fastapi import File, Form, Request, UploadFile
from fastapi.responses import JSONResponse
from requests_toolbelt.multipart.encoder import MultipartEncoder

from ..shared.observability.correlation import outbound_headers
from ..routing import audio_target, endpoint_id
from ..shared.http.upstream import bounded_body, MAX_RESPONSE_BYTES, proxy_error, provider_error
from ..config import MODEL_ALIASES

CLOUD_MODEL = 'gpt-transcribe'
MAX_CLOUD_AUDIO_BYTES = 25_000_000


def transcribe_cloud(file, key):
    audio = file.file.read(MAX_CLOUD_AUDIO_BYTES + 1)
    if len(audio) > MAX_CLOUD_AUDIO_BYTES:
        return proxy_error(413, 'audio_too_large', 'Cloud transcription supports audio files up to 25 MB.')
    payload = MultipartEncoder(fields={
        'file': (file.filename, io.BytesIO(audio), file.content_type or 'application/octet-stream'),
        'model': CLOUD_MODEL,
    })
    try:
        response = requests.post('https://api.openai.com/v1/audio/transcriptions', data=payload,
            headers={'Authorization': 'Bearer ' + key, 'Content-Type': payload.content_type},
            timeout=120, allow_redirects=False)
        if 300 <= response.status_code < 400:
            return proxy_error(502, 'upstream_redirect', 'The transcription service returned a redirect.')
        headers = {'Retry-After': response.headers['Retry-After']} if 'Retry-After' in response.headers else {}
        if not 200 <= response.status_code < 300:
            return provider_error(response)
        return JSONResponse({'text': response.json()['text']}, status_code=response.status_code, headers=headers)
    except requests.Timeout:
        return proxy_error(504, 'upstream_timeout', 'The transcription service timed out.')
    except (requests.RequestException, ValueError, KeyError, TypeError):
        return proxy_error(502, 'upstream_unavailable', 'The transcription service did not return a JSON response.')


class VoiceTranscription:

    def __init__(self, chat):
        self.chat = chat

    async def post(self, request: Request, file: UploadFile | None = File(default=None),
             model: str = Form(default="small")):
        if model not in MODEL_ALIASES:
            return proxy_error(400, 'invalid_model', 'Choose model small or smart.')
        if file is None:
            return proxy_error(400, 'missing_file', 'Choose an audio file to transcribe.')
        settings = self.chat.settings
        if settings.stt is not None:
            routes = settings.active_audio_models('stt')
            if not routes:
                return proxy_error(503, 'model_unavailable', 'No transcription model is enabled.')
            return await self.proxy(request, file, routes, model)
        name = getattr(settings.builtin_transcription, model)
        request.state.compute_target = {'group': model, 'model': name}
        return await asyncio.to_thread(self.local_or_cloud, file, name, settings.openai_api_key.get_secret_value())

    async def proxy(self, request, file, routes, public_model):
        settings, routing = self.chat.settings, self.chat.routing
        audio = await file.read(MAX_CLOUD_AUDIO_BYTES + 1)
        if len(audio) > MAX_CLOUD_AUDIO_BYTES:
            return proxy_error(413, 'audio_too_large', 'Provider transcription supports audio files up to 25 MB.')
        if self.chat.client is None:
            return proxy_error(503, 'transcription_unavailable', 'The transcription transport has not started.')
        target = await audio_target(self.chat, settings, routing, 'stt', routes)
        if target is None:
            return proxy_error(503, 'transcription_unavailable', 'No configured endpoint offers this transcription model.')
        endpoint, model, _, connection = target
        request.state.compute_target = {'group': public_model, 'endpoint_id': endpoint_id(endpoint), 'model': model}
        try:
            async with asyncio.timeout(settings.speech_timeout_seconds):
                async with self.chat.client.stream('POST', endpoint.url + '/audio/transcriptions',
                        headers={**outbound_headers(), **endpoint.authorization_headers()},
                        data={'model': model}, files={'file': (file.filename or 'audio', audio,
                        file.content_type or 'application/octet-stream')},
                        timeout=settings.speech_timeout_seconds) as response:
                    if 300 <= response.status_code < 400:
                        return proxy_error(502, 'upstream_redirect', 'The transcription service returned a redirect.')
                    if not response.is_success:
                        return provider_error(response)
                    value = json.loads(await bounded_body(response, MAX_RESPONSE_BYTES))
                    if not isinstance(value, dict) or not isinstance(value.get('text'), str):
                        raise ValueError('Expected transcript text.')
                    headers = {}
                    if 'Retry-After' in response.headers:
                        headers['Retry-After'] = response.headers['Retry-After']
                    return JSONResponse({'text': value['text']}, status_code=response.status_code, headers=headers)
        except (httpx.TimeoutException, TimeoutError):
            return proxy_error(504, 'upstream_timeout', 'The selected transcription server timed out.')
        except (ValueError, RecursionError, httpx.HTTPError):
            return proxy_error(502, 'upstream_unavailable', 'The transcription service did not return a valid JSON response.')
        finally:
            connection.release()

    @staticmethod
    def local_or_cloud(file, model_name, openai_api_key):
        if model_name == CLOUD_MODEL:
            if not openai_api_key:
                return proxy_error(401, 'missing_api_key', 'Configure an OpenAI key or use a local transcription model.')
            return transcribe_cloud(file, openai_api_key)

        audio_data = file.file.read()
        result = {}

        # check the required technology (whisper or vosk)
        if model_name in {'tiny', 'base', 'small', 'medium', 'large'}:

            # Load the offline model (it is loaded directly from the internet)
            import whisper
            model = whisper.load_model(model_name)

            # Save the received audio file temporarily to disk
            with tempfile.NamedTemporaryFile(suffix=".wav", delete=True) as temp_audio_file:
                temp_audio_file.write(audio_data)
                temp_audio_file.flush()

                # Transcribe using the offline model
                result = model.transcribe(temp_audio_file.name)

            result = {'text': result['text']}

        if model_name in {'en-us', 'de'}:
            # use vosk transcriptions

            wf = wave.open(io.BytesIO(audio_data), "rb")
            if wf.getnchannels() != 1 or wf.getsampwidth() != 2 or wf.getcomptype() != "NONE":
                return {'error': 'Audio file must be WAV format mono PCM.'}

            from vosk import Model, KaldiRecognizer
            rec = KaldiRecognizer(Model(model_name), wf.getframerate())
            rec.SetWords(True)
            segments = []
            while chunk := wf.readframes(4000):
                if rec.AcceptWaveform(chunk):
                    segments.append(json.loads(rec.Result()).get('text', ''))
            segments.append(json.loads(rec.FinalResult()).get('text', ''))
            result = {'text': ' '.join(filter(None, segments))}

        return result
