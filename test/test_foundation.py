"""Observable behavior of the native Compute foundation."""

import json
import logging
import subprocess
import sys
from pathlib import Path
from uuid import UUID

import httpx
import pytest
import yaml
from fastapi.testclient import TestClient
from jsonschema import Draft202012Validator
from openapi_spec_validator import validate

from src.config import ComputeSettings
from src.main import PREFIX, create_compute_app
from src.shared.http.errors import ServiceError
from src.shared.observability.correlation import CURRENT, outbound_headers
from src.shared.observability.logging import OperationalFormatter

ROOT = Path(__file__).resolve().parents[1]
WEB_PATHS = {
    "/", "/index.html", "/dashboard.html", "/model-overview.html", "/models.html", "/chat.html", "/speech.html", "/tts.html", "/swagger.html",
    "/terminal-log.html", "/access-log.html", "/monitoring.html", "/connections.html", "/chat-requests.html", "/chat-configuration.html", "/configuration.html",
    "/model-routes.html", "/stt-monitoring.html", "/tts-monitoring.html", "/stt-configuration.html",
    "/tts-configuration.html",
}


def test_lifecycle_status_distinguishes_readiness_from_inference():
    app = create_compute_app()
    with TestClient(app) as client:
        assert client.get(PREFIX + "/health/live").json() == {"status": "ok"}
        assert client.get(PREFIX + "/health/ready").json() == {"status": "ok"}
        status = client.get(PREFIX + "/status").json()
        assert status["stage"] == "migration-step-1"
        assert status["ready"] is True
        assert status["authentication"] == "disabled"
        assert status["dependencies"] == []
        assert {"chat", "audio-transcription", "file-storage", "search", "system-metrics"} <= set(status["implemented"])
        assert client.get(PREFIX + "/capabilities").json() == {"tasks": ["chat", "transcription", "speech"]}
        assert client.post("/v1/chat/completions", json={}).json()["error"]["code"] == "invalid_model"
    assert app.state.runtime.running is False
    assert app.state.runtime.values == {}


def test_readiness_before_startup_is_unavailable_but_liveness_is_available():
    app = create_compute_app()
    client = TestClient(app)
    assert client.get(PREFIX + "/health/live").status_code == 200
    response = client.get(PREFIX + "/health/ready")
    assert response.status_code == 503
    assert response.headers["retry-after"] == "1"
    assert response.json()["code"] == "not_ready"
    assert client.get(PREFIX + "/status").json()["ready"] is False


def test_removed_contract_layer_and_catalog_are_not_exposed():
    assert not (ROOT / "src/shared/contracts").exists()
    with TestClient(create_compute_app()) as client:
        response = client.get(PREFIX + "/contracts")
        schema = client.get(PREFIX + "/openapi.json").json()
        status = client.get(PREFIX + "/status").json()
    assert response.status_code == 404
    assert response.headers["content-type"] == "application/problem+json"
    assert PREFIX + "/contracts" not in schema["paths"]
    assert "contracts" not in status["implemented"]
    assert not {"ContractCatalog", "ServiceStatus", "DependencyStatus", "LiveStatus", "ComputeCapabilities"} & schema["components"]["schemas"].keys()


@pytest.mark.parametrize("root_path", ["", "/proxy"])
def test_offline_docs_schema_and_checked_in_specification_agree(root_path):
    app = create_compute_app()
    with TestClient(app, root_path=root_path) as client:
        response = client.get(PREFIX + "/docs")
        assert response.status_code == 200
        assert "SwaggerUIBundle" in response.text
        assert root_path + PREFIX + "/openapi.json" in response.text
        assert '"validatorUrl": null' in response.text
        assert "https://" not in response.text
        for filename, media_type in [
            ("swagger-ui-bundle.js", "javascript"),
            ("swagger-ui.css", "text/css"),
            ("favicon-32x32.png", "image/png"),
        ]:
            asset_path = root_path + PREFIX + "/docs-assets/" + filename
            assert asset_path in response.text
            asset = client.get(asset_path)
            assert asset.status_code == 200
            assert media_type in asset.headers["content-type"]
            assert asset.content == (ROOT / "docs/vendor/swagger-ui" / filename).read_bytes()
        assert response.headers["content-security-policy"].startswith("default-src 'none'")
        assert "connect-src 'self'" in response.headers["content-security-policy"]
        schema = client.get(PREFIX + "/openapi.json").json()
        current_status = client.get(PREFIX + "/status").json()
    validate(schema)
    assert schema == {**app.openapi(), "servers": [{"url": root_path or "/"}]}
    assert app.openapi() == yaml.safe_load((ROOT / "src/swagger.yaml").read_text())
    assert "/v1/chat/completions" in schema["paths"]
    chat_schema = schema["paths"]["/v1/chat/completions"]["post"]["requestBody"]["content"]["application/json"]["schema"]
    assert chat_schema["required"] == ["messages", "model"]
    list_ref = schema["paths"]["/v1/models"]["get"]["responses"]["200"]["content"]["application/json"]["schema"]["$ref"]
    schemas = schema["components"]["schemas"]
    card_ref = schemas[list_ref.split("/")[-1]]["properties"]["data"]["items"]["$ref"]
    advertised_ids = schemas[card_ref.split("/")[-1]]["properties"]["id"]["enum"]
    assert chat_schema["properties"]["model"]["enum"] == advertised_ids == ["small", "smart"]
    assert "default" not in chat_schema["properties"]["temperature"]
    assert "default" not in chat_schema["properties"]["max_tokens"]
    assert PREFIX + "/inference/chat" not in schema["paths"]
    assert {path for path in schema["paths"] if not path.startswith(PREFIX + "/")} == WEB_PATHS | {
        "/v1/models", "/v1/chat/completions", "/v1/audio/transcriptions", "/v1/audio/speech", "/v1/realtime/client_secrets",
    }
    assert PREFIX + "/inference/transcriptions" not in schema["paths"]
    audio_schema = schema["paths"]["/v1/audio/transcriptions"]["post"]["requestBody"]["content"]["multipart/form-data"]["schema"]
    assert set(audio_schema["properties"]) == {"file", "model", "language", "prompt", "temperature", "response_format", "timestamp_granularities[]"}
    assert audio_schema["required"] == ["file", "model"]
    for path in ("/v1/chat/completions", "/v1/audio/transcriptions", PREFIX + "/speech",
                 PREFIX + "/data/{req_path}", PREFIX + "/data/search"):
        assert schema["paths"][path]["post"]["requestBody"]["required"] is True
    assert schema["servers"] == [{"url": root_path or "/"}]
    assert schema["security"] == []
    assert schema["components"]["securitySchemes"]["BearerToken"]["name"] == "Authorization"
    assert {"BearerToken": []} in schema["paths"][PREFIX + "/data/{req_path}"]["post"]["security"]
    assert "security" not in schema["paths"]["/v1/audio/transcriptions"]["post"]
    assert {} not in schema["paths"][PREFIX + "/data/{req_path}"]["post"]["security"]
    assert schema["paths"][PREFIX + "/status"]["get"]["responses"]["200"]["content"]["application/json"]["example"] == current_status
    ready = schema["paths"][PREFIX + "/health/ready"]["get"]
    assert "application/problem+json" in ready["responses"]["503"]["content"]
    assert "Retry-After" in ready["responses"]["503"]["headers"]
    for path in ("/chat/completions", "/audio/transcriptions"):
        operation = schema["paths"]["/v1" + path]["post"]
        assert "200" in operation["responses"]
        assert "503" in operation["responses"]
        assert "requestBody" in operation


def test_contract_describes_both_sources_of_http_422():
    def provider(request):
        if request.url.path == "/v1/models":
            return httpx.Response(200, json={"data": [{"id": "test-model"}]})
        assert request.url.path == "/v1/chat/completions"
        return httpx.Response(422, headers={"Retry-After": "19"})

    settings = ComputeSettings(endpoints=["provider.test:8000"], small=["test-model"])
    with TestClient(create_compute_app(settings, chat_transport=httpx.MockTransport(provider))) as client:
        schema = client.get(PREFIX + "/openapi.json").json()
        path = "/v1/chat/completions"
        operation = schema["paths"][path]["post"]
        example = operation["requestBody"]["content"]["application/json"]["example"]
        upstream = client.post(path, json=example)
        invalid = client.post(path, json="wrong body type")
    response = operation["responses"]["422"]
    for result, media in ((upstream, "application/json"), (invalid, "application/problem+json")):
        assert result.status_code == 422 and result.headers["content-type"] == media
        payload = response["content"][media]["schema"]
        Draft202012Validator({"components": schema["components"], "allOf": [payload]}).validate(result.json())
    assert upstream.json()["error"]["code"] == "upstream_error"
    assert invalid.json()["code"] == "invalid_request"
    assert upstream.headers["Retry-After"] == "19"
    Draft202012Validator(response["headers"]["Retry-After"]["schema"]).validate(upstream.headers["Retry-After"])


def test_contract_export_is_independent_of_operator_configuration(tmp_path):
    config = tmp_path / "config.json"
    config.write_text("invalid operator configuration")
    subprocess.run([sys.executable, str(ROOT / "scripts/export_compute_openapi.py"), "--check"],
                   cwd=tmp_path, check=True)
    assert config.read_text() == "invalid operator configuration"


@pytest.mark.parametrize("path", [
    "/docs", "/openapi.json", "/api/not-a-route",
])
def test_app_does_not_register_unversioned_documentation_or_unknown_api_routes(path):
    with TestClient(create_compute_app()) as client:
        response = client.get(path)
    assert response.status_code == 404
    assert response.headers["content-type"] == "application/problem+json"


def test_legacy_api_and_documentation_routes_return_404():
    app = create_compute_app()
    assert all(route.path.startswith(PREFIX + "/") or route.path in WEB_PATHS | {
        "/v1/models", "/v1/chat/completions", "/v1/audio/transcriptions", "/v1/audio/speech", "/v1/realtime/client_secrets", "/v1/realtime",
    } for route in app.routes)
    with TestClient(app) as client:
        for path in (PREFIX + "/inference/chat", PREFIX + "/inference/transcriptions", "/api/system/ready.json", "/api/system/status.json", "/api/audio/transcriptions",
                     "/api/audio/voice/transcriptions", PREFIX + "/chat/completions", PREFIX + "/audio/transcriptions", "/api/data/file.txt",
                     "/api/data/search", "/api/text/chat/completions", "/api/docs/", "/swagger.json"):
            for method in ("GET", "POST", "DELETE"):
                response = client.request(method, path, follow_redirects=False)
                assert response.status_code == 404, (method, path)
                assert response.headers["content-type"] == "application/problem+json"


def test_missing_chat_targets_are_reported_without_leaking_input():
    with TestClient(create_compute_app()) as client:
        response = client.post(
            "/v1/chat/completions", json={"model": "small", "messages": [{"role": "user", "content": "private-prompt"}]},
            headers={"X-Request-ID": "chat-configuration"},
        )
    assert response.status_code == 503
    assert response.headers["content-type"] == "application/json"
    assert response.json()["error"]["code"] == "model_unavailable"
    assert response.headers["x-request-id"] == "chat-configuration"
    assert "private-prompt" not in response.text


def test_unsupported_methods_preserve_the_allow_header():
    with TestClient(create_compute_app()) as client:
        response = client.post(PREFIX + "/health/live")
    assert response.status_code == 405
    assert "GET" in response.headers["allow"]
    assert response.json()["code"] == "http_error"


def test_request_correlation_propagates_and_resets_after_errors():
    app = create_compute_app()

    @app.get(PREFIX + "/test-error")
    def error():
        assert outbound_headers() == {"X-Request-ID": "demo-request"}
        raise ServiceError(429, "overloaded", "Capacity is occupied.")

    with TestClient(app) as client:
        response = client.get(PREFIX + "/test-error", headers={"X-Request-ID": "demo-request"})
        assert response.status_code == 429
        assert response.headers["retry-after"] == "1"
        assert response.headers["x-request-id"] == response.json()["correlation_id"] == "demo-request"
        invalid = client.get(PREFIX + "/status", headers={"X-Request-ID": "invalid value"})
        UUID(invalid.headers["x-request-id"])
    assert CURRENT.get() is None


def test_unexpected_and_validation_errors_do_not_leak_private_values():
    app = create_compute_app()

    @app.get(PREFIX + "/failure")
    def failure():
        raise RuntimeError("private-backend-secret")

    @app.get(PREFIX + "/validation")
    def validation(value: int):
        return value

    with TestClient(app) as client:
        response = client.get(PREFIX + "/failure", headers={"X-Request-ID": "failure-1"})
        assert response.status_code == 500
        assert response.json()["code"] == "internal_error"
        assert response.json()["correlation_id"] == "failure-1"
        assert response.headers["x-request-id"] == "failure-1"
        assert "private-backend-secret" not in response.text
        invalid = client.get(PREFIX + "/validation", params={"value": "private-input"})
        assert invalid.status_code == 422
        assert invalid.json()["code"] == "invalid_request"
        assert "private-input" not in invalid.text


def test_log_formatter_keeps_only_safe_operational_fields():
    record = logging.LogRecord("susi_brain", logging.ERROR, "private/path", 1, "private-payload", (), None)
    record.event, record.code, record.correlation_id = "request_failed", "internal_error", "request-1"
    assert json.loads(OperationalFormatter().format(record)) == {
        "level": "ERROR", "event": "request_failed", "code": "internal_error", "correlation_id": "request-1",
    }
