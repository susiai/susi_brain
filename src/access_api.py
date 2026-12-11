"""Private operator views of the text, transcription and synthesis archives."""

import hmac
import sqlite3
from datetime import UTC, date, datetime
from ipaddress import ip_address
from typing import Literal
from uuid import UUID

from fastapi import Depends, Query, Request, Response
from fastapi.responses import StreamingResponse
from pydantic import BaseModel

from .shared.http.auth import bearer_header
from .shared.http.errors import ServiceError
from .shared.http.responses import problem_responses

Service = Literal['text', 'stt', 'tts']
Side = Literal['request', 'response']
BASE = '/api/v1/compute/monitoring/access/{service}'
PRIVATE = {'Cache-Control': 'no-store', 'X-Content-Type-Options': 'nosniff'}


class ArchivedBody(BaseModel):
    content_type: str
    bytes: int
    stored_bytes: int
    complete: bool
    redacted: bool


class ArchivedOperation(BaseModel):
    id: str
    started_at: datetime
    finished_at: datetime | None
    duration_seconds: float | None
    ip: str | None
    method: str
    path: str
    model: str | None
    query_model: str | None = None
    status: int | None
    close_code: int | None
    outcome: str
    endpoint_id: str | None
    correlation_id: str | None
    request: ArchivedBody
    response: ArchivedBody


class ArchiveStatus(BaseModel):
    pending: int
    dropped_writes: int
    error: str | None


class ArchivePage(BaseModel):
    service: Service
    day: date
    days: list[date]
    operations: list[ArchivedOperation]
    next_before: int | None
    storage: ArchiveStatus


def is_loopback(host):
    try:
        return ip_address(host).is_loopback
    except ValueError:
        return False


def authorize(request: Request, authorization: str | None = Depends(bearer_header)):
    origin = request.headers.get('origin')
    if origin and origin != f'{request.url.scheme}://{request.url.netloc}':
        raise ServiceError(403, 'foreign_origin', 'Open the archive on the Brain server origin.')
    key = request.app.state.settings.susi_api_key.get_secret_value()
    if key:
        if not hmac.compare_digest((authorization or '').encode(), ('Bearer ' + key).encode()):
            raise ServiceError(401, 'archive_key_required', 'Enter the configured SUSI bearer key.')
    elif not (request.client and is_loopback(request.client.host)
              and (request.url.hostname == 'localhost' or is_loopback(request.url.hostname))
              and not any(h in request.headers for h in ('forwarded', 'x-forwarded-for', 'x-forwarded-host'))):
        raise ServiceError(403, 'archive_local_only', 'Remote archive access requires a configured SUSI bearer key.')


def install_access_routes(app, archives):
    options = dict(tags=['Monitoring'], dependencies=[Depends(authorize)],
                   openapi_extra={'security': [{}]})
    errors = problem_responses(401, 403, 422, 503)

    @app.get(BASE, operation_id='compute__service_access_log', responses=errors, **options)
    def access_log(service: Service, response: Response, day: date | None = None,
                   ip: str | None = Query(None, max_length=64),
                   min_seconds: float | None = Query(None, ge=0, allow_inf_nan=False),
                   max_seconds: float | None = Query(None, ge=0, allow_inf_nan=False),
                   status: int | None = Query(None, ge=100, le=599),
                   before: int | None = Query(None, ge=1, le=2**63 - 1),
                   limit: int = Query(50, ge=1, le=200)) -> ArchivePage:
        """List service operations by UTC start day (today by default), newest arrival first.

        Filters combine by exact client IP, inclusive duration bounds and HTTP status. Follow
        next_before with unchanged filters. Open rows have no final duration. The writer reports
        pending and dropped writes since startup. A configured SUSI bearer key is required;
        an unconfigured server permits direct loopback access only.
        """
        if min_seconds is not None and max_seconds is not None and min_seconds > max_seconds:
            raise ServiceError(422, 'invalid_duration_range', 'Minimum duration exceeds maximum duration.')
        if ip is not None:
            try:
                ip = str(ip_address(ip))
            except ValueError:
                raise ServiceError(422, 'invalid_ip', 'Enter a single IPv4 or IPv6 address.') from None
        day = day or datetime.now(UTC).date()
        archive = archives[service]
        try:
            rows, cursor = archive.search(day, ip, min_seconds, max_seconds, status, before, limit)
            days = archive.days()
        except (OSError, sqlite3.Error, ValueError):
            raise ServiceError(503, 'archive_unavailable', 'The service access archive could not be read.') from None
        response.headers.update(PRIVATE)
        return ArchivePage(service=service, day=day, days=days, operations=rows, next_before=cursor,
                           storage=archive.status())

    @app.get(BASE + '/{day}/{uid}/{side}', operation_id='compute__service_access_body',
             response_class=StreamingResponse, responses={**errors, **problem_responses(404), 200: {
                 'description': 'Archived bytes as a download, optionally limited to a byte window.',
                 'content': {'application/octet-stream': {'schema': {'type': 'string', 'format': 'binary'}}}}}, **options)
    def access_body(service: Service, day: date, uid: UUID, side: Side,
                    limit_bytes: int | None = Query(None, ge=1, le=2**63 - 1),
                    offset_bytes: int = Query(0, ge=0, le=2**63 - 1)):
        """Download the captured bytes of one request or response with the same access rules as the log.

        HTTP bodies preserve their representation, including multipart uploads, SSE and synthesized
        audio. WebSocket directions are newline-delimited JSON events. Issued Realtime credentials
        are redacted. Consult the list entry for media type, stored size and completeness.
        offset_bytes skips a prefix, limit_bytes bounds the download. An offset past the end returns an empty body.
        """
        archive = archives[service]
        try:
            info = archive.body_info(day, uid.hex, side)
        except FileNotFoundError:
            raise ServiceError(404, 'archive_entry_missing', 'The requested access entry was not found.') from None
        except (OSError, sqlite3.Error, ValueError):
            raise ServiceError(503, 'archive_unavailable', 'The service access archive could not be read.') from None
        length = max(0, info['stored_bytes'] - offset_bytes)
        if limit_bytes is not None:
            length = min(length, limit_bytes)
        return StreamingResponse(archive.chunks(day, uid.hex, side, length, offset_bytes), media_type='application/octet-stream',
            headers={**PRIVATE, 'Content-Length': str(length),
                     'Content-Disposition': f'attachment; filename="{service}-{uid.hex}-{side}.bin"'})
