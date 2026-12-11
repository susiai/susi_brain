"""Native entrypoints; defaults < JSON file < environment < CLI."""

import argparse


def main(argv=None):
    parser = argparse.ArgumentParser(prog="susi-brain")
    commands = parser.add_subparsers(dest="application", required=True)
    compute = commands.add_parser("compute", help="Run the native Compute foundation.")
    compute.add_argument("--config", help="JSON file with server and compute groups.")
    compute.add_argument("--host", help="Bind address; default 127.0.0.1.")
    compute.add_argument("--port", type=int, help="Server port; default 8042.")
    compute.add_argument("--openai_api_key", "--openai-api-key", help="Legacy OpenAI key accepted for configuration compatibility.")
    compute.add_argument("--susi_api_key", "--susi-api-key", help="Bearer token for service access logs, file mutations and Realtime client secrets; defaults to SUSI_API_KEY.")
    compute.add_argument("--data-path", help="File storage directory; source checkouts default to the project's data/.")
    compute.add_argument("--endpoints", nargs="+", help="Chat/TTS targets as host:port values; use --config for URL/key objects.")
    compute.add_argument("--smart", nargs="+", help="Concrete smart model names with ranking 0; use --config for rankings.")
    compute.add_argument("--small", nargs="+", help="Concrete small model names; measured speed determines priority.")
    compute.add_argument("--speech", nargs="+", help="Allowed Ollama speech model names; use --config for default voices.")
    args = parser.parse_args(argv)

    from pydantic import ValidationError
    from .config import ComputeSettings, default_config_path, startup_config
    from .shared.config.settings import ServerSettings

    try:
        data = startup_config(default_config_path(), args.config)
        server = ServerSettings.from_env(
            "SUSI_SERVER_", base=data.get("server"), host=args.host, port=args.port,
        )
        settings = ComputeSettings.from_env(
            base=data.get("compute"), openai_api_key=args.openai_api_key,
            susi_api_key=args.susi_api_key, data_path=args.data_path,
            endpoints=args.endpoints, smart=args.smart, small=args.small, speech=args.speech,
        )
    except (ValidationError, ValueError, OSError):
        parser.error("invalid configuration; check JSON fields, CLI options and SUSI_* variables")

    import sys
    from contextlib import ExitStack
    from .terminal_capture import capture_terminal

    with ExitStack() as capture:
        try:
            capture.enter_context(capture_terminal(settings.request_log_directory / 'terminal', settings.data_path))
        except OSError as exc:
            print(f'WARNING: Terminal archive capture unavailable: {exc}', file=sys.stderr)
        try:
            run_server(settings, server)
        except Exception:
            sys.excepthook(*sys.exc_info())
            return 1
    return 0


def run_server(settings, server):
    import uvicorn
    from .main import create_compute_app
    from .tts.realtime import MAX_EVENT_BYTES
    from .shared.http.application import install_startup_hints
    from .shared.observability.logging import configure_logging

    configure_logging()
    app = create_compute_app(settings)
    install_startup_hints(app, "compute", server, examples=("health/ready", "status", "capabilities"))
    uvicorn.run(app, host=server.host, port=server.port, access_log=False, ws_max_size=MAX_EVENT_BYTES)


def compute_main():
    import sys
    return main(["compute", *sys.argv[1:]])
