"""Explicitly published assets for the SUSI Builder design."""

from pathlib import Path

from fastapi import HTTPException
from fastapi.responses import FileResponse

STATIC = Path(__file__).resolve().with_name('docs')
if not STATIC.is_dir():
    # In a source checkout or Docker, the assets live at the project root.
    STATIC = STATIC.parents[3] / 'docs'
PUBLIC_ASSETS = {
    'css/home.css': (STATIC / 'css' / 'home.css', 'text/css'),
    'css/webstation.css': (STATIC / 'css' / 'webstation.css', 'text/css'),
    'fonts/geist-latin.woff2': (STATIC / 'fonts' / 'geist-latin.woff2', 'font/woff2'),
    'fonts/barlow-condensed-800.woff2': (STATIC / 'fonts' / 'barlow-condensed-800.woff2', 'font/woff2'),
    'img/susi26_black_small.png': (STATIC / 'img' / 'susi26_black_small.png', 'image/png'),
    'img/brain-hero.webp': (STATIC / 'img' / 'brain-hero.webp', 'image/webp'),
    'img/brain-hero-mobile.webp': (STATIC / 'img' / 'brain-hero-mobile.webp', 'image/webp'),
    'favicon.svg': (STATIC / 'favicon.svg', 'image/svg+xml'),
}


def install_theme_assets(app, owner):
    @app.get(f'/api/v1/{owner}/ui-assets/{{asset_path:path}}',
             operation_id=owner + '__theme_asset', tags=['Interface'],
             responses={200: {'description': 'Local SUSI Builder stylesheet, font or brand asset',
                              'content': {'text/css': {'schema': {'type': 'string'}},
                                          'font/woff2': {'schema': {'type': 'string', 'format': 'binary'}},
                                          'image/png': {'schema': {'type': 'string', 'format': 'binary'}},
                                          'image/webp': {'schema': {'type': 'string', 'format': 'binary'}},
                                          'image/svg+xml': {'schema': {'type': 'string'}}}},
                        404: {'description': 'Asset is not in the packaged public allowlist'}})
    def theme_asset(asset_path: str):
        """Serve local stylesheets, Geist and Barlow Condensed fonts, the SUSI logo, favicon and responsive home artwork. Relative stylesheet URLs honor deployment prefixes. Unknown paths and traversal return 404."""
        asset = PUBLIC_ASSETS.get(asset_path)
        if asset is None:
            raise HTTPException(status_code=404, detail='Theme asset not found.')
        path, media = asset
        return FileResponse(path, media_type=media, headers={
            'Cache-Control': 'no-store', 'X-Content-Type-Options': 'nosniff'})
