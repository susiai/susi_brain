"""Operator search of the application terminal archive."""

from datetime import datetime
from typing import Literal

from fastapi import Depends, Query, Response
from pydantic import BaseModel

from .access_api import PRIVATE, authorize
from .shared.http.errors import ServiceError
from .shared.http.responses import problem_responses


class TerminalEntry(BaseModel):
    timestamp: datetime
    stream: Literal['stdout', 'stderr']
    level: Literal['OUTPUT', 'DEBUG', 'INFO', 'WARNING', 'ERROR', 'CRITICAL']
    message: str
    continuation: bool


class TerminalPage(BaseModel):
    entries: list[TerminalEntry]
    next_before: str | None


def install_terminal_route(app, archive):
    @app.get('/api/v1/compute/monitoring/terminal', operation_id='compute__terminal_log',
             tags=['Monitoring'], dependencies=[Depends(authorize)], openapi_extra={'security': [{}]},
             responses=problem_responses(401, 403, 422, 503))
    def history(response: Response, since: datetime | None = None, until: datetime | None = None,
                severity: Literal['all', 'errors', 'warnings'] = 'all',
                before: str | None = Query(None, pattern=r'^\d{4}-\d{2}-\d{2}/[1-9]\d{0,19}$'),
                limit: int = Query(100, ge=1, le=200)) -> TerminalPage:
        """Read archived terminal output newest first across UTC days. Both boundaries must have a timezone.

        since is inclusive and until exclusive. Errors include critical output and recognized traceback
        lines. Warnings selects warnings only. Continue with next_before and the same filters. New
        console rows normally reach disk within one second. Send the configured SUSI bearer key,
        or access the unconfigured server directly on loopback.
        """
        if (since and since.tzinfo is None or until and until.tzinfo is None
                or since and until and since >= until):
            raise ServiceError(422, 'invalid_time_range', 'Use timezone-aware bounds with since earlier than until.')
        try:
            rows, cursor = archive.page(since, until, severity, before, limit)
        except OverflowError:
            raise ServiceError(422, 'invalid_time_range', 'The time range must be representable in UTC.') from None
        except (OSError, RuntimeError):
            raise ServiceError(503, 'terminal_archive_unavailable', 'The terminal archive could not be read.') from None
        response.headers.update(PRIVATE)
        return TerminalPage(entries=rows, next_before=cursor)
