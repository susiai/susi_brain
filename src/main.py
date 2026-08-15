"""Native Compute factory and direct file entrypoint."""

if __name__ == "__main__":
    import sys
    from importlib import import_module
    from pathlib import Path

    # Direct file starts also work outside the checkout or from an installed wheel.
    package = Path(__file__).resolve().parent
    sys.path.insert(0, str(package.parent))
    raise SystemExit(import_module(f"{package.name}.cli").compute_main())

import asyncio
from contextlib import asynccontextmanager
from pathlib import Path

from .api import install_shared_routes
from .calibration import EndpointCalibration
from .calibration_api import install_calibration_routes
from .chat.api import install_chat_routes
from .chat.text_service import ChatCompletion
from .config import ComputeSettings, default_config_path, startup_config
from .fleet_config import FleetConfiguration, install_configuration_routes
from .fleet_monitor import install_fleet_monitor
from .monitoring import RequestMonitor, RequestMonitoringMiddleware
from .monitoring_api import install_monitoring_routes
from .shared.http.application import create_scaffold_app
from .shared.http.runtime import ApplicationRuntime
from .stt.api import install_transcription_routes
from .system_service import install_system_routes
from .tts.api import install_speech_routes
from .web import install_compute_web_routes

PREFIX = "/api/v1/compute"
PENDING = [
    "resident-model-lifecycle", "decision-interface",
    "resource-admission-control", "embedding",
]

DESCRIPTION = "Self-hosted chat, transcription and speech for SUSI Builder and OpenAI-compatible clients."


def create_compute_app(settings=None, *, resources=None, chat_transport=None, config_path=None):
    config_path = Path(config_path).resolve() if config_path is not None else default_config_path()
    if settings is None:
        settings = ComputeSettings.from_env(base=startup_config(config_path).get('compute'))
    runtime = ApplicationRuntime(
        resources if resources is not None else [], settings.readiness_timeout_seconds,
    )
    chat = ChatCompletion(settings, transport=chat_transport)
    calibration = EndpointCalibration(chat)
    monitor = RequestMonitor(settings.request_log_capacity, log_directory=settings.request_log_directory)

    @asynccontextmanager
    async def lifespan(app):
        async with runtime.lifespan(app), chat.lifespan():
            await asyncio.to_thread(monitor.start)
            try:
                yield
            finally:
                try:
                    await calibration.close()
                finally:
                    await asyncio.to_thread(monitor.close)

    app = create_scaffold_app(
        "compute", settings, runtime, pending=PENDING, stage="migration-step-1",
        implemented=["health", "status", "capabilities", "offline-docs", "chat",
                     "audio-transcription", "speech", "file-storage", "search", "system-metrics", "provider-selection",
                     "endpoint-calibration", "web-interface", "request-monitoring"],
        description=DESCRIPTION,
    )
    app.title = 'SUSI Brain'
    app.router.lifespan_context = lifespan
    app.state.calibration = calibration
    app.state.request_monitor = monitor
    app.add_middleware(RequestMonitoringMiddleware, monitor=app.state.request_monitor)
    install_system_routes(app)
    install_shared_routes(app, chat)
    install_chat_routes(app, chat)
    install_transcription_routes(app, chat)
    install_speech_routes(app, calibration.speech)
    install_calibration_routes(app, calibration)
    install_configuration_routes(app, FleetConfiguration(config_path, calibration))
    install_fleet_monitor(app, chat)
    install_compute_web_routes(app)
    install_monitoring_routes(app, app.state.request_monitor)

    @app.get(PREFIX + "/capabilities", operation_id="compute__capabilities",
             responses={200: {"content": {"application/json": {"example": {"tasks": ["chat", "transcription", "speech"]}}}}})
    def capabilities() -> dict:
        """List the supported inference tasks."""
        return {"tasks": ["chat", "transcription", "speech"]}

    return app
