"""Serve the locally packaged Swagger UI for any native application."""

import html

from fastapi import Query, Request
from fastapi.openapi.docs import get_swagger_ui_html
from fastapi.responses import HTMLResponse, FileResponse
from fastapi.staticfiles import StaticFiles
from .assets import STATIC, install_theme_assets

VENDOR = STATIC / "vendor" / "swagger-ui"


def install_swagger_routes(app, owner):
    """Install this application's documentation using the shared UI assets."""
    prefix = f"/api/v1/{owner}"
    install_theme_assets(app, owner)

    @app.get(prefix + '/docs-assets/theme.css', response_class=FileResponse,
             operation_id=owner + '__swagger_theme',
             responses={200: {'content': {'text/css': {'schema': {'type': 'string'}}}}})
    def theme():
        """Local Swagger theme using the SUSI Builder palette, typography and navigation."""
        return FileResponse(STATIC / 'swagger.css', media_type='text/css', headers={
            'Cache-Control': 'no-store', 'X-Content-Type-Options': 'nosniff'})

    app.mount(
        prefix + "/docs-assets",
        StaticFiles(directory=VENDOR),
        name=owner + "__docs_assets",
    )

    @app.get(prefix + "/docs", response_class=HTMLResponse, operation_id=owner + "__docs")
    def documentation(request: Request, embedded: bool = Query(default=False, description="Show only Swagger and allow same-origin framing.")):
        """Explore and execute API requests in Swagger UI with the SUSI Builder design. JavaScript, CSS, theme and icons are served locally from docs-assets, with shared CSS, fonts and branding in ui-assets. Requests target the current origin and deployment prefix. Standalone Compute documentation links to the interface. Embedded documentation uses its parent page's navigation."""
        root = request.scope.get("root_path", "")
        base = root + prefix
        response = get_swagger_ui_html(
            openapi_url=base + "/openapi.json", title=app.title + " - Swagger UI",
            swagger_js_url=base + "/docs-assets/swagger-ui-bundle.js",
            swagger_css_url=base + "/docs-assets/swagger-ui.css",
            swagger_favicon_url=base + "/docs-assets/favicon-32x32.png",
            swagger_ui_parameters={"validatorUrl": None, "persistAuthorization": False,
                                   "displayRequestDuration": True, "defaultModelsExpandDepth": -1,
                                   "deepLinking": not embedded},
        )
        body = response.body.decode('utf-8')
        body = body.replace('</head>', '<link rel="stylesheet" href="' + html.escape(base, quote=True) + '/docs-assets/theme.css"></head>')
        if not embedded:
            brand = (f'<a id="site-brand" href="{html.escape(root, quote=True)}/" aria-label="SUSI Brain home"><span>Brain</span></a>'
                     if owner == 'compute' else f'<span id="site-brand"><span>{html.escape(app.title)}</span></span>')
            navigation = (f'<nav id="site-nav" aria-label="Documentation">{brand}'
                          f'<a href="{html.escape(base, quote=True)}/openapi.json">OpenAPI specification</a></nav>')
            body = body.replace('<body>', '<body>' + navigation)
        response = HTMLResponse(body)
        frame_ancestors = "'self'" if embedded else "'none'"
        response.headers.update({
            "Content-Security-Policy": "default-src 'none'; script-src 'self' 'unsafe-inline'; style-src 'self' 'unsafe-inline'; "
                                       "font-src 'self'; img-src 'self' data:; connect-src 'self'; base-uri 'none'; "
                                       f"frame-ancestors {frame_ancestors}",
            "X-Content-Type-Options": "nosniff",
        })
        return response
