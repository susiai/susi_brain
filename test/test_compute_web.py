"""Exercise local interface delivery, privacy, deployment prefixes and API data."""

import os
import shutil
import subprocess
import types
from html.parser import HTMLParser
from re import findall
from urllib.parse import urljoin

import httpx
import pytest
from fastapi.testclient import TestClient

from src.config import ComputeSettings
from src.main import create_compute_app

PREFIX = '/api/v1/compute'


@pytest.fixture(autouse=True)
def clean_environment(monkeypatch):
    for name in os.environ:
        if name.startswith(('SUSI_COMPUTE_', 'SUSI_SERVER_')) or name in {'OPENAI_API_KEY', 'SUSI_API_KEY'}:
            monkeypatch.delenv(name)


class Assets(HTMLParser):
    def __init__(self, html):
        super().__init__()
        self.paths = []
        self.feed(html)

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag == 'script' and attrs.get('src'):
            self.paths.append(attrs['src'])
        if tag == 'link' and attrs.get('rel') in {'stylesheet', 'icon'}:
            self.paths.append(attrs['href'])


@pytest.mark.parametrize('root_path', ['', '/proxy'])
def test_interface_and_swagger_assets_are_local_and_prefix_aware(root_path):
    def unexpected(request):
        raise AssertionError('Serving static assets must never contact model servers.')
    app = create_compute_app(ComputeSettings(
        endpoints=[{'url': 'https://provider.example/api/v1', 'api_key': 'private-ui-key'}],
        smart=[{'name': 'quality-model', 'ranking': 90}], small=['fast-model'],
    ), chat_transport=httpx.MockTransport(unexpected))
    base = root_path + PREFIX
    with TestClient(app, root_path=root_path) as client:
        page = client.get(root_path + '/')
        assert page.status_code == 200 and 'text/html' in page.headers['content-type']
        assert 'data-prefix="' + base + '"' in page.text
        assert '<h1>SUSI Brain</h1>' in page.text
        assert 'href="swagger.html" data-view="swagger"' in page.text
        assert 'private-ui-key' not in page.text
        assert "script-src 'self';" in page.headers['content-security-policy']
        assert "frame-src 'self';" in page.headers['content-security-policy']
        assert 'unsafe-inline' not in page.headers['content-security-policy']
        assert 'type="module"' in page.text
        assert page.headers['cache-control'] == 'no-store'
        paths = Assets(page.text).paths
        assert set(paths) == {base + '/ui.css', base + '/ui.js', base + '/ui-assets/favicon.svg',
                              base + '/ui-assets/css/home.css'}
        for path in [*paths, base + '/chat.js', base + '/audio.js', base + '/tts.js', base + '/configuration.js']:
            asset = client.get(path)
            assert asset.status_code == 200
            assert asset.headers['x-content-type-options'] == 'nosniff'
        docs = client.get(base + '/docs')
        assert f'id="site-brand" href="{root_path}/"' in docs.text
        assert "frame-ancestors 'none'" in docs.headers['content-security-policy']
        assert 'href="' + base + '/openapi.json"' in docs.text
        embedded = client.get(base + '/docs', params={'embedded': 'true'})
        assert embedded.status_code == 200 and 'SwaggerUIBundle' in embedded.text
        assert 'id="site-nav"' not in embedded.text
        assert "frame-ancestors 'self'" in embedded.headers['content-security-policy']
        assert base + '/openapi.json' in embedded.text
        assert Assets(embedded.text).paths == Assets(docs.text).paths
        assert base + '/docs-assets/theme.css' in Assets(docs.text).paths
        for path in Assets(docs.text).paths:
            assert path.startswith(base + '/docs-assets/')
            assert client.get(path).status_code == 200
        assert 'id="site-page-chooser"' in page.text
        stylesheet = base + '/ui-assets/css/webstation.css'
        for path in [base + '/ui.css', base + '/docs-assets/theme.css']:
            imported = findall(r'@import url\("([^\"]+)"\)', client.get(path).text)
            assert [urljoin(path, url) for url in imported] == [stylesheet]
        shared_assets = findall(r'url\("([^\"]+)"\)', client.get(stylesheet).text)
        assert {urljoin(stylesheet, url).removeprefix(base + '/ui-assets/') for url in shared_assets} == {
            'fonts/geist-latin.woff2', 'fonts/barlow-condensed-800.woff2', 'img/susi26_black_small.png',
        }
        assert "font-src 'self'" in page.headers['content-security-policy']
        from src.shared.web.assets import PUBLIC_ASSETS
        for name, (_, media) in PUBLIC_ASSETS.items():
            asset = client.get(base + '/ui-assets/' + name)
            assert asset.status_code == 200 and asset.content
            assert asset.headers['content-type'].startswith(media)
        for name in ['missing.css', 'amber.css', 'swagger-ui/swagger-ui-bundle.js',
                     '%2e%2e/config.py', '%2e%2e%2f%2e%2e%2fconfig.py']:
            assert client.get(base + '/ui-assets/' + name).status_code == 404
        snapshot = client.get(base + '/calibration').json()
        assert snapshot['run'] is None and snapshot['results'] == {}
        assert snapshot['model_groups'] == {
            'smart': [{'name': 'quality-model', 'ranking': 90}],
            'small': [{'name': 'fast-model', 'ranking': 0}],
        }
        assert 'private-ui-key' not in str(snapshot)
        assert client.get(base + '/chat/connections').json()['active_connections'] == 0


def test_interface_reports_expected_asset_types_and_documented_routes():
    app = create_compute_app(ComputeSettings())
    with TestClient(app) as client:
        assets = [('/ui.css', 'text/css'), ('/ui.js', 'text/javascript'), ('/chat.js', 'text/javascript'),
                  ('/audio.js', 'text/javascript'), ('/tts.js', 'text/javascript'), ('/docs-assets/theme.css', 'text/css')]
        for path, media in [('/', 'text/html'), *((PREFIX + path, media) for path, media in assets)]:
            response = client.get(path)
            assert response.headers['content-type'].startswith(media)
            assert response.content
            assert path in app.openapi()['paths']
            assert client.post(path).status_code == 405
        assert client.get(PREFIX + '/ui', follow_redirects=False).status_code == 404
        assert PREFIX + '/ui' not in app.openapi()['paths']
        assert client.get(PREFIX + '/docs-assets/not-packaged.js').status_code == 404
        assert client.get(PREFIX + '/calibration').json()['model_groups'] == {'smart': [], 'small': []}


def test_prefix_values_are_escaped_in_the_interface_html():
    with TestClient(create_compute_app(ComputeSettings()), root_path='/proxy\"<unsafe>') as client:
        page = client.get('/')
        assert page.status_code == 200
        assert '/proxy&quot;&lt;unsafe&gt;' in page.text
        assert '<unsafe>' not in page.text


@pytest.mark.parametrize('root_path', ['', '/proxy'])
def test_each_menu_link_loads_its_own_html_document(root_path):
    app = create_compute_app(ComputeSettings())
    with TestClient(app, root_path=root_path) as client:
        home = client.get(root_path + '/')
        links = findall(r'href="([^"]+)" data-view="([^"]+)"', home.text)
        assert {view for _, view in links} == {
            'model-overview', 'models', 'chat', 'speech', 'tts', 'swagger', 'monitoring', 'chat-requests', 'connections',
            'chat-configuration', 'stt-configuration', 'stt-monitoring', 'tts-configuration', 'tts-monitoring',
        }
        for href, view in links:
            assert href == f'{view}.html'
            page = client.get(urljoin(str(home.url), href), follow_redirects=False)
            assert page.status_code == 200
            assert f'<body id="compute-page" data-owner="compute" data-view="{view}"' in page.text
            assert f'data-view="{view}" aria-current="page"' in page.text
            assert f'src="{root_path}{PREFIX}/ui.js"' in page.text
            assert '__NAVIGATION__' not in page.text and '__PREFIX__' not in page.text
            assert '/' + href in app.openapi()['paths']
        assert client.get(root_path + '/index.html').text == home.text
        assert 'data-view="index" aria-current="page"' in home.text
        for old_page in ('/configuration.html', '/model-routes.html'):
            bookmark = client.get(root_path + old_page, follow_redirects=False)
            assert bookmark.status_code == 307 and bookmark.headers['location'] == 'chat-configuration.html'
        assert 'id="connect-builder"' in home.text and 'id="hero"' in home.text
        assert 'id="hero"' not in client.get(root_path + '/models.html').text
        for image in ('brain-hero.webp', 'brain-hero-mobile.webp'):
            url = f'{root_path}{PREFIX}/ui-assets/img/{image}'
            assert url in home.text
            artwork = client.get(url)
            assert artwork.headers['content-type'] == 'image/webp'
            assert artwork.content[:4] == b'RIFF' and artwork.content[8:12] == b'WEBP'
        assert 'id="swagger-frame"' in client.get(root_path + '/swagger.html').text
        assert client.get(root_path + '/navigation.html').status_code == 404
        assert client.get(root_path + '/unknown.html').status_code == 404
        assert {entry['path'] for entry in app.state.request_monitor.log()['requests']
                if entry['traffic'] == 'interface'} >= {'/' + href for href, _ in links}


def test_builder_transcription_uploads_use_the_current_cloud_model_and_local_json(monkeypatch):
    import whisper

    from src.stt import audio_service

    monkeypatch.setattr(whisper, 'load_model', lambda model: types.SimpleNamespace(
        transcribe=lambda _: {'text': f'Grüße von {model}'}))
    calls = []

    def cloud(url, **kwargs):
        calls.append(url)
        assert kwargs['headers']['Authorization'] == 'Bearer openai-test-key'
        assert kwargs['data'].fields['model'] == 'gpt-transcribe'
        assert kwargs['data'].fields['file'][0] == 'sample.webm'
        assert kwargs['data'].fields['file'][2] == 'audio/webm'
        assert kwargs['allow_redirects'] is False
        return types.SimpleNamespace(status_code=200, headers={}, json=lambda: {'text': 'Cloud transcript'})

    monkeypatch.setattr(audio_service.requests, 'post', cloud)
    headers = {'Origin': 'https://builder.example'}
    path = '/v1/audio/transcriptions'
    files = {'file': ('sample.webm', b'example', 'audio/webm')}
    with TestClient(create_compute_app(ComputeSettings(builtin_transcription={'smart': 'gpt-transcribe'}, openai_api_key='openai-test-key'))) as client:
        local = client.post(path, files=files, data={'model': 'small'}, headers=headers)
        assert local.json() == {'text': 'Grüße von tiny'}
        assert local.headers['access-control-allow-origin'] == '*'
        assert client.post(path, files=files, data={'model': 'gpt-transcribe'}, headers=headers).status_code == 400
        assert calls == []
        result = client.post(path, files=files, data={'model': 'smart'},
                             headers={**headers, 'Authorization': 'Bearer unrelated-builder-key'})
        assert result.json() == {'text': 'Cloud transcript'}
        assert calls == ['https://api.openai.com/v1/audio/transcriptions']

        monkeypatch.setattr(audio_service.requests, 'post', lambda *args, **kwargs: (
            types.SimpleNamespace(status_code=429, headers={'Retry-After': '5'},
                                  json=lambda: {'error': {'message': 'Rate limit'}})))
        limited = client.post(path, files=files, data={'model': 'smart'},
                              headers={**headers, 'Authorization': 'Bearer unrelated-builder-key'})
        assert limited.status_code == 429
        assert limited.headers['retry-after'] == '5'
        assert limited.json()['error']['code'] == 'upstream_error'


@pytest.mark.parametrize('root_path', ['', '/proxy'])
@pytest.mark.parametrize('container,codec,media', [('wav', 'pcm_s16le', 'audio/wav'),
    ('webm', 'libopus', 'audio/webm;codecs=opus'), ('m4a', 'aac', 'audio/mp4')])
def test_speech_files_and_browser_containers_use_the_existing_local_decoder(monkeypatch, tmp_path, root_path, container, codec, media):
    """Decode real audio containers while keeping model inference offline and mocked."""
    if not shutil.which('ffmpeg'):
        pytest.skip('FFmpeg is required for the local Whisper decoder.')
    from whisper import audio
    import whisper
    file = tmp_path / ('speech.' + container)
    subprocess.run(['ffmpeg', '-nostdin', '-v', 'error', '-f', 'lavfi', '-i',
                    'sine=frequency=440:sample_rate=16000', '-t', '0.2', '-c:a', codec, str(file)], check=True)
    calls = []
    def transcribe(path):
        samples = audio.load_audio(path)
        assert len(samples) >= 3000 and abs(samples).max() > 0
        return {'text': 'Grüße aus dem Mikrofon. <b>Plain text</b>'}
    def model(name):
        calls.append(name)
        return types.SimpleNamespace(transcribe=transcribe)
    monkeypatch.setattr(whisper, 'load_model', model)
    with TestClient(create_compute_app(ComputeSettings()), root_path=root_path) as client:
        response = client.post(root_path + '/v1/audio/transcriptions',
            files={'file': (file.name, file.read_bytes(), media)}, data={'model': 'small'})
    assert response.status_code == 200
    assert response.json() == {'text': 'Grüße aus dem Mikrofon. <b>Plain text</b>'}
    assert calls == ['tiny']
