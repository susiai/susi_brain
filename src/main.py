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

from .access_api import install_access_routes
from .access_archive import SERVICES, ServiceArchive
from .access_capture import AccessCaptureMiddleware
from .terminal_api import install_terminal_route
from .terminal_log import TerminalLog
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
from .stt.audio_service import VoiceTranscription
from .system_service import install_system_routes
from .tts.api import install_speech_routes
from .tts.speech_service import SpeechSynthesis
from .web import install_compute_web_routes
from .workload_api import install_workload_route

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

    archives = {service: ServiceArchive(monitor.log_store.directory / service, settings.data_path) for service in SERVICES}

    @asynccontextmanager
    async def lifespan(app):
        registry = app.state.transcription.registry
        async with runtime.lifespan(app), chat.lifespan(), registry.lifespan(app.state.settings.stt.root):
            await asyncio.to_thread(monitor.start)
            try:
                yield
            finally:
                try:
                    await calibration.close()
                    await app.state.speech.close()
                finally:
                    await asyncio.gather(asyncio.to_thread(monitor.close),
                                         *(asyncio.to_thread(archive.close) for archive in archives.values()))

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
    app.add_middleware(AccessCaptureMiddleware, archives=archives)
    app.state.access_archives = archives
    install_access_routes(app, archives)
    install_terminal_route(app, TerminalLog(monitor.log_store.directory / 'terminal', settings.data_path))
    install_system_routes(app)
    install_shared_routes(app, chat)
    install_chat_routes(app, chat)
    app.state.transcription = VoiceTranscription(config_path.parent / "whisper-models", settings)
    install_transcription_routes(app, app.state.transcription)
    app.state.speech = SpeechSynthesis(app, config_path.parent)
    realtime = install_speech_routes(app, app.state.speech)
    install_calibration_routes(app, calibration)
    install_configuration_routes(app, FleetConfiguration(config_path, calibration))
    install_fleet_monitor(app, chat)
    install_compute_web_routes(app)
    install_monitoring_routes(app, app.state.request_monitor)
    install_workload_route(app, monitor, calibration, realtime)

    @app.get(PREFIX + "/capabilities", operation_id="compute__capabilities",
             responses={200: {"content": {"application/json": {"example": {"tasks": ["chat", "transcription", "speech"]}}}}})
    def capabilities() -> dict:
        """List the supported inference tasks."""
        return {"tasks": ["chat", "transcription", "speech"]}

    return app
