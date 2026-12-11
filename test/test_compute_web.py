"""Exercise local interface delivery, privacy, deployment prefixes and API data."""

from html.parser import HTMLParser
from re import findall
from urllib.parse import urljoin

import httpx
import pytest
from fastapi.testclient import TestClient

from src.config import ComputeSettings
from src.main import create_compute_app

PREFIX = '/api/v1/compute'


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
        for path in paths:
            asset = client.get(path)
            assert asset.status_code == 200
            assert asset.headers['x-content-type-options'] == 'nosniff'
        # Follow static and page-specific imports exactly as the browser resolves them.
        pending, modules = [base + '/ui.js'], set()
        while pending:
            path = pending.pop()
            if path in modules:
                continue
            modules.add(path)
            script = client.get(path)
            assert script.status_code == 200 and script.headers['content-type'].startswith('text/javascript'), path
            assert script.headers['x-content-type-options'] == 'nosniff'
            assert path.removeprefix(root_path) in app.openapi()['paths']
            for relative in findall(r"""(?:from\s+|import\(\s*)['"]([^'"]+)['"]""", script.text):
                imported = urljoin(path, relative)
                assert imported.startswith(base + '/')
                pending.append(imported)
        assert {base + name for name in ('/chat.js', '/audio.js', '/tts.js', '/configuration.js')} <= modules
        assert client.get(base + '/ui/missing.js').status_code == 404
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
            'dashboard', 'model-overview', 'models', 'chat', 'speech', 'tts', 'swagger', 'monitoring', 'terminal-log', 'access-log', 'chat-requests', 'connections',
            'chat-configuration', 'stt-configuration', 'stt-monitoring', 'tts-configuration', 'tts-monitoring',
        }
        for href, view in links:
            assert href == f'{view}.html'
            page = client.get(urljoin(str(home.url), href), follow_redirects=False)
            assert page.status_code == 200
            assert f'<body id="compute-page" data-owner="compute" data-view="{view}"' in page.text
            assert f'data-view="{view}" aria-current="page"' in page.text
            assert f'src="{root_path}{PREFIX}/ui.js"' in page.text
            assert not findall(r'__[A-Z_]+__', page.text)
            assert page.text.count('<main ') == 1 and page.text.count('id="panel"') == 1
            if view == 'stt-configuration':
                assert 'whisper-selection' in page.text and 'remove-chat-endpoint' not in page.text
            elif view == 'tts-configuration':
                assert all(control in page.text for control in ('pocket-preview', 'synthesis-default', 'piper-install', 'piper-models'))
                assert 'remove-chat-endpoint' not in page.text
            elif view.endswith('-configuration'):
                assert page.text.count('id="remove-chat-endpoint"') == 1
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
        for template in ('navigation.html', 'workspace.html', 'views/configuration.html'):
            assert client.get(root_path + '/' + template).status_code == 404
        assert client.get(root_path + '/unknown.html').status_code == 404
        assert {entry['path'] for entry in app.state.request_monitor.log()['requests']
                if entry['traffic'] == 'interface'} >= {'/' + href for href, _ in links}
