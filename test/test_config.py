"""Configuration precedence and invalid input must remain predictable."""

import sys
import types
from pathlib import Path

import pytest
from pydantic import ValidationError
from src.cli import main
from src.config import ComputeSettings
from src.shared.config.settings import CONFIG_LIMIT, ServerSettings, read_config


def test_defaults_and_environment_override_file_and_cli_overrides_environment(monkeypatch, tmp_path):
    assert ServerSettings().host == "127.0.0.1"
    assert ServerSettings().port == 8042
    assert ComputeSettings().readiness_timeout_seconds == 2
    path = tmp_path / "config.json"
    path.write_text('{"server":{"host":"localhost","port":8100},"compute":{"readiness_timeout_seconds":3}}')
    monkeypatch.setenv("SUSI_SERVER_PORT", "8200")
    monkeypatch.setenv("SUSI_COMPUTE_READINESS_TIMEOUT_SECONDS", "1")
    called = {}
    monkeypatch.setitem(sys.modules, "uvicorn", types.SimpleNamespace(run=lambda app, **kw: called.update(app=app, **kw)))
    assert main(["compute", "--config", str(path), "--port", "8300"]) == 0
    assert called["host"] == "localhost"
    assert called["port"] == 8300
    assert called["app"].state.settings.readiness_timeout_seconds == 1
    assert called["app"].state.runtime.running is False


@pytest.mark.parametrize("text", ["[]", '{"compute":{},"compute":{}}', '{"compute":{"readiness_timeout_seconds":1,"readiness_timeout_seconds":2}}', "{" ])
def test_invalid_json_or_duplicate_fields_are_rejected(tmp_path, text):
    path = tmp_path / "invalid.json"
    path.write_text(text)
    with pytest.raises(ValueError):
        read_config(path)


def test_config_size_is_bounded(tmp_path):
    path = tmp_path / "large.json"
    path.write_bytes(b" " * (CONFIG_LIMIT + 1))
    with pytest.raises(ValueError, match="64 KiB"):
        read_config(path)


@pytest.mark.parametrize("values", [{"port": 0}, {"port": 65536}, {"host": "http://localhost"}])
def test_invalid_server_configuration_is_rejected(values):
    with pytest.raises(ValidationError):
        ServerSettings(**values)


@pytest.mark.parametrize("value", [0, -1, 31, float("inf"), float("nan")])
def test_readiness_timeout_must_be_finite_and_bounded(value):
    with pytest.raises(ValidationError):
        ComputeSettings(readiness_timeout_seconds=value)


def test_unknown_service_environment_is_rejected(monkeypatch):
    monkeypatch.setenv("SUSI_COMPUTE_UNKNOWN", "private-config-value")
    with pytest.raises(ValueError, match="Unknown service configuration variable"):
        ComputeSettings.from_env()


def test_original_api_key_environment_and_cli_options_keep_their_precedence(monkeypatch, tmp_path):
    monkeypatch.setenv("OPENAI_API_KEY", "old-environment-key")
    monkeypatch.setenv("SUSI_API_KEY", "file-key")
    assert ComputeSettings.from_env().openai_api_key.get_secret_value() == "old-environment-key"
    assert ComputeSettings.from_env().susi_api_key.get_secret_value() == "file-key"
    monkeypatch.setenv("SUSI_COMPUTE_OPENAI_API_KEY", "service-key")
    assert ComputeSettings.from_env().openai_api_key.get_secret_value() == "service-key"
    captured = {}
    monkeypatch.setitem(sys.modules, "uvicorn", types.SimpleNamespace(run=lambda app, **kw: captured.update(settings=app.state.settings)))
    assert main(["compute", "--openai_api_key", "cli-key", "--susi_api_key", "cli-file-key", "--data-path", str(tmp_path)]) == 0
    assert captured["settings"].openai_api_key.get_secret_value() == "cli-key"
    assert captured["settings"].susi_api_key.get_secret_value() == "cli-file-key"
    assert captured["settings"].data_path == tmp_path
    assert "cli-key" not in repr(captured["settings"])


def test_source_start_keeps_the_original_project_data_directory_from_another_cwd(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    assert ComputeSettings().data_path == Path(__file__).resolve().parents[1] / "data"
    assert ComputeSettings(data_path="custom-data").data_path == Path("custom-data")
    assert list(tmp_path.iterdir()) == []


@pytest.mark.parametrize("payload", [
    '{"compute":{"identity":{"profile":"authenticated","token":"private-config-value"}}}',
    '{"vault":{}}', '{"server":[]}', '{"server":{"port":"private-config-value"}}',
])
def test_cli_invalid_configuration_is_safe_and_does_not_downgrade_to_anonymous(tmp_path, capsys, payload):
    path = tmp_path / "config.json"
    path.write_text(payload)
    with pytest.raises(SystemExit) as error:
        main(["compute", "--config", str(path)])
    assert error.value.code == 2
    diagnostic = capsys.readouterr().err
    assert "invalid configuration" in diagnostic
    assert "private-config-value" not in diagnostic
