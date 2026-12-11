"""Read-only process workload and host utilization for the operations dashboard."""

import asyncio
from datetime import datetime
from typing import Literal

from fastapi import Response
from pydantic import BaseModel, NonNegativeInt
from psutil import Error as SystemMetricsError

from .system_service import host_utilization


class AreaWorkload(BaseModel):
    active: NonNegativeInt
    finished: NonNegativeInt
    failed: NonNegativeInt


class HostUtilization(BaseModel):
    cpu_percent: float
    memory_percent: float
    disk_percent: float


class WorkloadSnapshot(BaseModel):
    generated_at: datetime
    process_started_at: datetime
    areas: dict[str, AreaWorkload]
    open_realtime_sessions: NonNegativeInt
    model_reservations: NonNegativeInt
    calibration_phase: str
    transcription_mode: Literal['local']
    synthesis_mode: Literal['local', 'disabled']
    host: HostUtilization | None


def install_workload_route(app, monitor, calibration, realtime):
    @app.get('/api/v1/compute/monitoring/workload', operation_id='compute__workload', tags=['Monitoring'])
    async def workload(response: Response) -> WorkloadSnapshot:
        """Read live HTTP counts by function, accepted Realtime sockets, model reservations and host usage.

        For each area, active counts in-flight HTTP requests including streams. Finished counts all
        outcomes since process startup and failed is its HTTP or application error subset. Workload
        and histogram reads are excluded. Open Realtime sessions are counted from acceptance through
        close. Reservations include calibration probes. Routes and calibration phase are local state.
        Host percentages are measured on the Brain host. Host is null if measurements are unavailable.
        """
        try:
            host = await asyncio.to_thread(host_utilization)
        except (OSError, SystemMetricsError, NotImplementedError):
            host = None
        routing = calibration.chat.routing
        response.headers['Cache-Control'] = 'no-store'
        return WorkloadSnapshot(**monitor.workload(), host=host, open_realtime_sessions=realtime.open_sessions,
            model_reservations=sum(item['count'] for models in routing.active.values() for item in models.values()),
            calibration_phase=calibration.run['phase'] if calibration.run else 'idle',
            transcription_mode='local',
            synthesis_mode='local' if app.state.settings.tts.enabled else 'disabled')
