"""Compute interface and local web assets."""

import html

from fastapi import Request
from fastapi.responses import HTMLResponse, FileResponse, RedirectResponse

from .shared.web.assets import STATIC

PREFIX = '/api/v1/compute'
HEADERS = {
    'Cache-Control': 'no-store', 'X-Content-Type-Options': 'nosniff',
    'Content-Security-Policy': "default-src 'none'; script-src 'self'; style-src 'self'; connect-src 'self'; "
                             "font-src 'self'; img-src 'self' data:; media-src 'self' blob:; frame-src 'self'; "
                             "base-uri 'none'; frame-ancestors 'none'; form-action 'none'",
}


# Only these documents are public. Each page is backed by its own file in docs/.
PAGES = {
    'index': 'Open the SUSI Brain home page, choose a service, inspect models or configure inference endpoints.',
    'models': 'Inspect model inventory, active connections and calibration measurements by endpoint.',
    'model-overview': 'Watch live chat and speech load balancing, per-target in-flight calls, routed totals, traffic share and latest assignments alongside provider inventory.',
    'chat': 'Send a single prompt, stream the reply and inspect browser timing.',
    'speech': 'Transcribe an audio file up to 25 MiB or an explicitly requested microphone recording up to three minutes.',
    'tts': 'Generate, play and download WAV speech using small or smart.',
    'monitoring': 'View active requests, search request history and inspect traffic histograms.',
    'chat-requests': 'View the latest 1,000 chat accesses in memory, newest first.',
    'connections': 'View active requests per inference endpoint and model.',
    'chat-configuration': 'Configure chat inference endpoints and assign provider models to small or smart.',
    'stt-configuration': 'Configure transcription endpoints and model routes.',
    'tts-configuration': 'Configure synthesis endpoints, model routes and default voices.',
    'stt-monitoring': 'Monitor transcription endpoints and their assigned models.',
    'tts-monitoring': 'Monitor synthesis endpoints and their assigned models.',
    'swagger': 'Explore the local Swagger UI below the SUSI Brain navigation.',
}
PAGE_PATHS = {'/': 'index', **{f'/{page}.html': page for page in PAGES}}


def install_compute_web_routes(app):
    def interface(request: Request):
        page = PAGE_PATHS[request.scope['route'].path]
        prefix = html.escape(request.scope.get('root_path', '') + PREFIX, quote=True)
        document = (STATIC / f'{page}.html').read_text(encoding='utf-8')
        navigation = (STATIC / 'navigation.html').read_text(encoding='utf-8').rstrip()
        navigation = navigation.replace(f'data-view="{page}"', f'data-view="{page}" aria-current="page"')
        body = document.replace('__NAVIGATION__', navigation).replace('__PREFIX__', prefix)
        return HTMLResponse(body, headers=HEADERS)

    @app.get('/configuration.html', response_class=RedirectResponse, status_code=307, tags=['Interface'],
             operation_id='compute__web_configuration')
    @app.get('/model-routes.html', response_class=RedirectResponse, status_code=307, tags=['Interface'],
             operation_id='compute__web_model_routes')
    async def chat_routes_bookmark():
        """Open the combined chat endpoint and model routing editor."""
        return RedirectResponse('chat-configuration.html')

    for path, page in PAGE_PATHS.items():
        name = 'ui' if path == '/' else path[1:-5].replace('-', '_')
        app.add_api_route(path, interface, methods=['GET'], response_class=HTMLResponse,
                          name=f'compute__web_{name}', operation_id=f'compute__web_{name}',
                          summary='Home page' if page == 'index' else f'{page.replace("-", " ").title()} page',
                          description=PAGES[page], tags=['Interface'])

    @app.get(PREFIX + '/ui.css', response_class=FileResponse, operation_id='compute__web_style',
             tags=['Interface'], responses={200: {'content': {'text/css': {'schema': {'type': 'string'}}}}})
    def style():
        """Compute layout and controls built on the local SUSI Builder stylesheet. The stylesheet and branding are served from the allowlisted ui-assets route."""
        return FileResponse(STATIC / 'interface.css', media_type='text/css', headers=HEADERS)

    @app.get(PREFIX + '/ui.js', response_class=FileResponse, operation_id='compute__web_script',
             tags=['Interface'], responses={200: {'content': {'text/javascript': {'schema': {'type': 'string'}}}}})
    def script():
        """Packaged Compute interface script. Dynamic API values are rendered as text, never executable HTML. The models pane polls provider inventory and Ollama residency via Compute; mutations are explicit and never automatically retried."""
        return FileResponse(STATIC / 'compute.js', media_type='text/javascript', headers=HEADERS)

    @app.get(PREFIX + '/chat.js', response_class=FileResponse, operation_id='compute__web_chat_script',
             tags=['Interface'], responses={200: {'content': {'text/javascript': {'schema': {'type': 'string'}}}}})
    def chat_script():
        """Packaged chat playground for public model aliases, incremental SSE and browser timing."""
        return FileResponse(STATIC / 'chat.js', media_type='text/javascript', headers=HEADERS)

    @app.get(PREFIX + '/audio.js', response_class=FileResponse, operation_id='compute__web_audio_script',
             tags=['Interface'], responses={200: {'content': {'text/javascript': {'schema': {'type': 'string'}}}}})
    def audio_script():
        """Packaged transcription playground for file upload and microphone recording with small or smart."""
        return FileResponse(STATIC / 'audio.js', media_type='text/javascript', headers=HEADERS)

    @app.get(PREFIX + '/tts.js', response_class=FileResponse, operation_id='compute__web_tts_script',
             tags=['Interface'], responses={200: {'content': {'text/javascript': {'schema': {'type': 'string'}}}}})
    def tts_script():
        """Packaged speech playground for public aliases, optional voice, WAV playback and browser timing."""
        return FileResponse(STATIC / 'tts.js', media_type='text/javascript', headers=HEADERS)

    @app.get(PREFIX + '/configuration.js', response_class=FileResponse, operation_id='compute__web_configuration_script',
             tags=['Interface'], responses={200: {'content': {'text/javascript': {'schema': {'type': 'string'}}}}})
    def configuration_script():
        """Packaged chat, transcription and synthesis endpoint and model routing editors."""
        return FileResponse(STATIC / 'configuration.js', media_type='text/javascript', headers=HEADERS)
