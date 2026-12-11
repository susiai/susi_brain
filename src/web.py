"""Compute interface and local web assets."""

import html
from typing import NamedTuple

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


class Page(NamedTuple):
    title: str
    description: str


PAGES = {
    'index': Page('SUSI Brain',
        'Open the SUSI Brain home page, choose a service, inspect models or configure inference endpoints.'),
    'dashboard': Page('Operations dashboard',
        'View HTTP workload by function, Realtime sessions, active model reservations, request traffic and host utilization.'),
    'models': Page('Models',
        'Inspect model inventory, active connections and calibration measurements by endpoint.'),
    'model-overview': Page('Model Overview',
        'Watch live chat load balancing, per-target in-flight calls, routed totals, traffic share and latest assignments alongside provider inventory.'),
    'chat': Page('Chat',
        'Send a single prompt, stream the reply and inspect browser timing.'),
    'speech': Page('Speech to text',
        'Transcribe an audio file up to 25 MiB or an explicitly requested microphone recording up to three minutes.'),
    'tts': Page('Text to speech',
        'Generate, play and download WAV speech using a speech synthesis model.'),
    'monitoring': Page('Requests',
        'View active requests, search request history and inspect traffic histograms.'),
    'terminal-log': Page('Application terminal',
        'Read the application and model worker console across days and filter errors by time.'),
    'access-log': Page('Service access logs',
        'Browse daily text, speech synthesis and transcription operations, request bodies and responses.'),
    'chat-requests': Page('Chat access log',
        'View the latest 1,000 chat accesses in memory, newest first.'),
    'connections': Page('Provider performance',
        'View provider throughput, first-token latency and current reservations.'),
    'chat-configuration': Page('Chat Configuration',
        'Configure chat inference endpoints and assign provider models to small or smart.'),
    'stt-configuration': Page('Speech-to-text Configuration',
        'Load and unload local Whisper and Vosk models for OpenAI-compatible transcription.'),
    'tts-configuration': Page('Text-to-speech Configuration',
        'Select local synthesis models, languages and voices, and preview speech.'),
    'stt-monitoring': Page('Speech-to-text monitoring',
        'Inspect resident transcription models and transcription activity.'),
    'tts-monitoring': Page('Text-to-speech monitoring',
        'Monitor enabled synthesis models and local worker activity.'),
    'swagger': Page('Swagger UI',
        'Explore the local Swagger UI below the SUSI Brain navigation.'),
}
PAGE_PATHS = {'/': 'index', **{f'/{page}.html': page for page in PAGES}}


# Public URLs are independent of the layout of the installed assets.
ASSETS = {
    'ui.css': ('interface.css', 'style', 'Compute layout and controls built on the local SUSI Builder stylesheet.'),
    'ui.js': ('compute.js', 'script', 'Compute navigation and page-specific module loading.'),
    'chat.js': ('chat.js', 'chat_script', 'Packaged chat playground for public model aliases, incremental SSE and browser timing.'),
    'audio.js': ('audio.js', 'audio_script', 'Packaged transcription playground for file upload and microphone recording with resident transcription models.'),
    'tts.js': ('tts.js', 'tts_script', 'Packaged speech playground for synthesis models, optional voice, WAV playback and browser timing.'),
    'configuration.js': ('configuration.js', 'configuration_script', 'Packaged chat endpoint and model routing editor.'),
    **{f'ui/{module}.js': (f'ui/{module}.js', module.replace('-', '_') + '_script',
                          f'Packaged Compute {module} module.')
       for module in ('access-log', 'terminal-log', 'chat-log', 'common', 'dashboard', 'models', 'monitoring', 'overview', 'service-monitor',
                      'traffic-chart', 'workload', 'whisper', 'synthesis')},
}
INTERFACE_PATHS = {*PAGE_PATHS, *(f'{PREFIX}/{url}' for url in ASSETS), f'{PREFIX}/openapi.json'}


def render_page(view, prefix):
    """Render a public page with its current navigation link and deployment prefix."""
    if view in ('index', 'model-overview'):
        document = (STATIC / f'{view}.html').read_text(encoding='utf-8')
    else:
        name = 'configuration' if view == 'chat-configuration' else view
        content = (STATIC / 'views' / f'{name}.html').read_text(encoding='utf-8').rstrip()
        layout = (STATIC / 'workspace.html').read_text(encoding='utf-8')
        document = (layout.replace('__TITLE__', html.escape(PAGES[view].title))
                    .replace('__VIEW__', view).replace('__CONTENT__', content))
    navigation = (STATIC / 'navigation.html').read_text(encoding='utf-8').rstrip()
    navigation = navigation.replace(f'data-view="{view}"', f'data-view="{view}" aria-current="page"')
    return document.replace('__NAVIGATION__', navigation).replace('__PREFIX__', html.escape(prefix, quote=True))


def install_compute_web_routes(app):
    def interface(request: Request):
        page = PAGE_PATHS[request.scope['route'].path]
        prefix = request.scope.get('root_path', '') + PREFIX
        return HTMLResponse(render_page(page, prefix), headers=HEADERS)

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
                          description=PAGES[page].description, tags=['Interface'])

    def register_asset(url, filename, name, description):
        media = 'text/css' if filename.endswith('.css') else 'text/javascript'

        def serve():
            return FileResponse(STATIC / filename, media_type=media, headers=HEADERS)

        app.add_api_route(f'{PREFIX}/{url}', serve, methods=['GET'], name=name,
                          operation_id='compute__web_' + name, response_class=FileResponse,
                          description=description, tags=['Interface'],
                          responses={200: {'content': {media: {'schema': {'type': 'string'}}}}})

    for url, asset in ASSETS.items():
        register_asset(url, *asset)
