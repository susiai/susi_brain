"""Read-only API schemas and routes for Compute's HTTP request monitor."""

from typing import Literal
from datetime import datetime

from fastapi import Query
from fastapi.responses import JSONResponse

from .chat.chat_access import CHAT_LOG_CAPACITY, CHAT_OUTCOMES
from .monitoring import MAX_BUCKETS
from .shared.http.errors import ServiceError

PREFIX = '/api/v1/compute/monitoring'
COUNT = {'type': 'integer', 'minimum': 0}
NULL_STRING = {'type': ['string', 'null']}
RECORD = {'type': 'object', 'required': ['id', 'instance_id', 'completion_id', 'request_id', 'method', 'path', 'started_at',
    'finished_at', 'duration_seconds', 'status_code', 'phase', 'state', 'traffic', 'request_bytes',
    'response_bytes', 'model_group', 'model', 'endpoint_id'], 'properties': {
    'id': {'type': 'integer', 'minimum': 1}, 'instance_id': {'type': 'string'},
    'completion_id': {'type': ['integer', 'null'], 'minimum': 1},
    'request_id': NULL_STRING, 'method': {'type': 'string'}, 'path': {'type': 'string'},
    'started_at': {'type': 'string'}, 'finished_at': NULL_STRING,
    'duration_seconds': {'type': 'number', 'minimum': 0},
    'status_code': {'type': ['integer', 'null'], 'minimum': 100, 'maximum': 599},
    'phase': {'type': 'string', 'enum': ['processing', 'responding', 'streaming', 'finished']},
    'state': {'type': 'string', 'enum': ['active', 'completed', 'failed', 'cancelled', 'disconnected']},
    'traffic': {'type': 'string', 'enum': ['api', 'interface', 'monitoring']},
    'request_bytes': COUNT, 'response_bytes': COUNT,
    'model_group': {'type': ['string', 'null'], 'enum': ['smart', 'small', 'whisper-1', 'speech', 'transcription', None]},
    'model': NULL_STRING, 'endpoint_id': NULL_STRING,
}}
META = {'instance_id': {'type': 'string'}, 'storage': {'type': 'string', 'enum': ['daily-jsonl', 'process-local']},
        'process_started_at': {'type': 'string'}, 'cached_requests': COUNT,
        'log_status': {'type': 'object', 'required': ['buffered_entries', 'flush_interval_seconds', 'last_flush_at', 'error', 'ignored_lines',
                           'buffered_bytes', 'buffer_capacity', 'buffer_byte_capacity', 'dropped_entries', 'read_error'],
                       'properties': {'buffered_entries': COUNT, 'flush_interval_seconds': {'type': 'number', 'exclusiveMinimum': 0},
                           'last_flush_at': NULL_STRING, 'error': {'type': ['string', 'null'], 'enum': ['archive_unavailable', 'append_failed', None]},
                           'ignored_lines': COUNT, 'buffered_bytes': COUNT, 'buffer_capacity': COUNT, 'buffer_byte_capacity': COUNT,
                           'dropped_entries': {**COUNT, 'description': 'New rows excluded from the archive queue since startup. Recent rows can still be cached.'},
                           'read_error': {'type': 'boolean', 'description': 'The last archive search that needed disk encountered a read failure.'}}},
        'observed_since': {'type': 'string'}, 'generated_at': {'type': 'string'}, 'log_capacity': COUNT,
        'retained_requests': COUNT, 'evicted_requests': COUNT, 'exclude_monitoring': {'type': 'boolean'}}
TOTALS = {'type': 'object', 'properties': {name: COUNT for name in ('requests', 'errors', 'cancelled')},
          'required': ['requests', 'errors', 'cancelled']}
ACTIVE = {'type': 'object', 'required': [*META, 'totals', 'active_count', 'truncated', 'requests'], 'properties': {
    **META, 'active_count': COUNT, 'truncated': {'type': 'boolean'},
    'totals': {'type': 'object', 'required': ['received', 'finished', 'active', 'errors', 'cancelled'],
               'properties': {name: COUNT for name in ('received', 'finished', 'active', 'errors', 'cancelled')}},
    'requests': {'type': 'array', 'items': RECORD},
}}
LOG = {'type': 'object', 'required': [*META, 'requests', 'next_before', 'partial'], 'properties': {
    **META, 'requests': {'type': 'array', 'items': RECORD},
    'partial': {'type': 'boolean', 'description': 'Archive history was unavailable or a file needed for this search could not be read.'},
    'next_before': {'type': ['integer', 'null'], 'minimum': 1},
}}
CHAT_ENTRY = {
    'id': {'type': 'integer', 'minimum': 1}, 'request_id': NULL_STRING,
    'user_agent': {'type': ['string', 'null'], 'maxLength': 256},
    'mode': {'type': ['string', 'null'], 'enum': ['stream', 'json', None]},
    'duration_seconds': {'type': 'number', 'minimum': 0}, 'request_bytes': COUNT,
    'time_to_target_seconds': {'type': ['number', 'null'], 'minimum': 0},
    'prompt_tokens': {'type': ['integer', 'null'], 'minimum': 0},
    'completion_tokens': {'type': ['integer', 'null'], 'minimum': 0},
    'started_at': {'type': 'string', 'format': 'date-time'}, 'client_ip': NULL_STRING, 'method': {'type': 'string'},
    'requested_model': NULL_STRING, 'target_model': NULL_STRING, 'target_endpoint': NULL_STRING,
    'ttft_seconds': {'type': ['number', 'null'], 'minimum': 0},
    'tokens_per_second': {'type': ['number', 'null'], 'minimum': 0},
    'outcome': {'type': 'string', 'enum': list(CHAT_OUTCOMES)},
    'status_code': {'type': ['integer', 'null'], 'minimum': 100, 'maximum': 599},
}
CHAT_REQUESTS = {'type': 'object', 'required': ['capacity', 'requests', 'generated_at'], 'properties': {
    'generated_at': {'type': 'string', 'format': 'date-time'},
    'capacity': {'type': 'integer', 'const': CHAT_LOG_CAPACITY},
    'requests': {'type': 'array', 'maxItems': CHAT_LOG_CAPACITY,
                 'items': {'type': 'object', 'properties': CHAT_ENTRY, 'required': list(CHAT_ENTRY)}},
}}
HISTOGRAM = {'type': 'object', 'required': [*META, 'interval', 'bucket_seconds', 'retention_buckets', 'totals', 'buckets'],
    'properties': {**META, 'interval': {'type': 'string', 'enum': ['minute', 'ten_minutes', 'hour', 'day']},
    'bucket_seconds': {'type': 'integer', 'enum': [60, 600, 3600, 86400]},
    'retention_buckets': {'type': 'integer', 'const': MAX_BUCKETS}, 'totals': TOTALS,
    'buckets': {'type': 'array', 'items': {'type': 'object',
        'required': ['start', 'end', 'requests', 'errors', 'cancelled', 'observed', 'partial'],
        'properties': {'start': {'type': 'string'}, 'end': {'type': 'string'},
            **TOTALS['properties'], 'observed': {'type': 'boolean'}, 'partial': {'type': 'boolean'}}}},
}}


def response(schema):
    return {200: {'description': 'Request monitoring snapshot with durable daily-log metadata',
                  'content': {'application/json': {'schema': schema}}}}


def snapshot(value):
    return JSONResponse(value, headers={'Cache-Control': 'no-store'})


def install_monitoring_routes(app, monitor):
    @app.get(PREFIX + '/chat-requests', operation_id='compute__chat_access_log', tags=['Monitoring'],
             responses={200: {'description': 'Newest-first Chat Completions requests in process memory',
                              'content': {'application/json': {'schema': CHAT_REQUESTS}}}})
    async def chat_requests():
        """Read the latest 1,000 chat accesses in this process, newest arrival first.

        Rows include in-progress requests. Duration runs from arrival to the snapshot or completion.
        TTFT ends at the first streamed content, reasoning or tool-call delta. Tokens per second uses
        provider-reported completion tokens over the full elapsed time of a successful response.
        Missing measurements are null. User-Agent is limited to 256 printable characters.
        Prompts, replies and credentials are omitted.
        """
        return snapshot(monitor.chat_requests())

    @app.get(PREFIX + '/active', operation_id='compute__active_requests', tags=['Monitoring'], responses=response(ACTIVE))
    def active(
        limit: int = Query(default=100, ge=1, le=1000, description='Maximum active rows, oldest started first.'),
        exclude_monitoring: bool = Query(default=False, description='Hide requests to these monitoring APIs from the rows and active_count.'),
    ):
        """Read ongoing HTTP requests, including time spent waiting for headers and streaming.

        Rows use route templates. The arrival id is scoped to the instance, and request_id is the
        correlation header when available. Totals include all traffic even when rows are filtered.
        This read is itself active unless excluded. When active_count exceeds the limit, truncated
        is true. Active state resets when the process restarts.
        """
        return snapshot(monitor.activity(limit, exclude_monitoring))

    @app.get(PREFIX + '/requests', operation_id='compute__request_log', tags=['Monitoring'], responses=response(LOG))
    def requests(
        limit: int = Query(default=100, ge=1, le=500, description='Maximum completed log rows.'),
        before: int | None = Query(default=None, ge=1, description='Exclusive completion_id cursor from next_before; persisted IDs remain valid after restart in the same log directory.'),
        exclude_monitoring: bool = Query(default=False, description='Hide monitoring API requests; recording still includes them.'),
        method: str | None = Query(default=None, min_length=1, max_length=16, pattern='^[A-Z]+$', description='Exact uppercase HTTP method filter.'),
        status_code: int | None = Query(default=None, ge=100, le=599, description='Exact HTTP status filter.'),
        path: str | None = Query(default=None, min_length=1, max_length=512, description='Exact API route template filter, not a concrete document path.'),
        q: str | None = Query(default=None, max_length=256, description='Case-insensitive literal substring of JSON request metadata; no regex or shell.'),
        since: datetime | None = Query(default=None, description='Inclusive log timestamp, ISO 8601 with timezone, for example 2026-10-25T00:00:00Z.'),
        until: datetime | None = Query(default=None, description='Exclusive log timestamp, ISO 8601 with timezone; must not precede since.'),
    ):
        """Search completed requests across the archive and buffered rows, newest completion first.

        Filters are combined with AND. Use next_before for the next page. A null cursor means the
        available matches are exhausted. A partial page can omit matches from unreadable files.
        Persisted completion IDs remain stable. Cursors issued during a process-local fallback
        can change if the recovered archive already contains those IDs. retained_requests includes archived and buffered records. cached_requests
        counts recent rows in RAM. log_status reports archive availability, buffer limits, dropped writes, read failures and invalid rows. The archive
        stores route templates and distinct failure, cancellation and disconnection outcomes.
        """
        if (since is not None and since.tzinfo is None or until is not None and until.tzinfo is None
                or since is not None and until is not None and since > until):
            raise ServiceError(422, 'invalid_time_range', 'Use timezone-aware timestamps with since no later than until.')
        return snapshot(monitor.log(limit, before, exclude_monitoring, method, status_code, path, q, since, until))

    @app.get(PREFIX + '/histogram', operation_id='compute__request_histogram', tags=['Monitoring'], responses=response(HISTOGRAM))
    def histogram(
        interval: Literal['minute', 'ten_minutes', 'hour', 'day'] = Query(default='minute', description='UTC-aligned buckets of 60, 600, 3600 or 86400 seconds.'),
        buckets: int | None = Query(default=None, ge=1, le=MAX_BUCKETS, description='Bucket count; omitted defaults to 60 minutes, 144 ten-minute buckets, 168 hours or 30 days.'),
        exclude_monitoring: bool = Query(default=False, description='Subtract monitoring API traffic from each bucket and totals.'),
    ):
        """Read UTC completion buckets, oldest first, including zeros and the current partial bucket.

        requests counts all finished outcomes. errors and cancelled are disjoint subsets.
        observed_since is the earliest restored request start, or this process's start for an empty
        archive. observed and partial describe bucket coverage. Each resolution retains up to 1,440
        buckets reconstructed from the archive. Monitoring reads enter the histogram on completion.
        """
        return snapshot(monitor.histogram(interval, buckets, exclude_monitoring))
