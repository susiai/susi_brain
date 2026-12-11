"""Private, read-only terminal history and the daily writer used by the console collector."""

import json
import re
from datetime import UTC, datetime
from pathlib import Path

from .shared.observability.daily_log import BufferedDailyLog

LEVELS = ('OUTPUT', 'DEBUG', 'INFO', 'WARNING', 'ERROR', 'CRITICAL')


def valid_line(data):
    return (isinstance(data, dict) and set(data) == {'stream', 'level', 'message', 'continuation'}
            and data.get('stream') in ('stdout', 'stderr')
            and data.get('level') in LEVELS and isinstance(data.get('message'), str)
            and type(data.get('continuation')) is bool)


class TerminalLog(BufferedDailyLog):
    def __init__(self, directory, public_data, **options):
        super().__init__(directory, prefix='terminal', capacity=256, flush_interval=1,
                         validate=valid_line, event_day=True, background_restore=True, **options)
        self.public_data = Path(public_data).resolve()

    def _check_directory(self):
        if self.directory.is_symlink() or self.directory.resolve().is_relative_to(self.public_data):
            raise OSError('Unsafe terminal archive directory')

    def _open(self, path, flags, mode=0o600):
        self._check_directory()
        return super()._open(path, flags, mode)

    def _restore_archive(self):
        self._check_directory()
        super()._restore_archive()

    def page(self, since, until, severity, before, limit):
        """Read committed rows without acquiring the collector's writer lock."""
        first_day = since.astimezone(UTC).date().isoformat() if since else ''
        last_day = until.astimezone(UTC).date().isoformat() if until else '9999-12-31'
        self._check_directory()
        try:
            files = self._paths()
        except FileNotFoundError:
            files = []
        cursor_day, seq = before.split('/') if before else (last_day, None)
        rows = []
        for path in reversed(files):
            day = path.stem.removeprefix('terminal-')
            if not first_day <= day <= min(cursor_day, last_day):
                continue
            for entry in self._reverse(path):
                if day == cursor_day and seq and entry['sequence'] >= int(seq):
                    continue
                at = datetime.fromisoformat(entry['timestamp'])
                if (since and at < since) or (until and at >= until):
                    continue
                data = entry['data']
                if severity == 'errors' and data['level'] not in ('ERROR', 'CRITICAL'):
                    continue
                if severity == 'warnings' and data['level'] != 'WARNING':
                    continue
                if len(rows) == limit:
                    return rows, cursor
                cursor = f"{day}/{entry['sequence']}"
                rows.append({'timestamp': entry['timestamp'], **data})
        return rows, None


# Match the formats used by logging, Uvicorn, Python warnings and native model runtimes.
ANSI = re.compile(r'\x1b\[[0-?]*[ -/]*[@-~]')
LEVEL = re.compile(r'^(?:\d{4}-\d\d-\d\d[ T][\d:.,+Z-]+\s+)?\[?(DEBUG|INFO|WARNING|WARN|ERROR|CRITICAL|FATAL)\b', re.I)
NATIVE = re.compile(r'^([IWEF])\d{4}\s')
FAILURE = re.compile(r'\b(?:failed assertion|assertion failed|segmentation fault|fatal python error|'
                     r'abort trap|terminate called|[\w.]+(?:Error|Exception)(?::|$))', re.I)
TRACE = re.compile(r'(?:Exception Group )?Traceback \(most recent call last\)', re.I)


def severity(text, tracing):
    clean = ANSI.sub('', text).strip()
    if clean.startswith('{'):
        try:
            value = json.loads(clean)
            if isinstance(value, dict) and value.get('level') in LEVELS:
                return value['level'], False
        except (ValueError, RecursionError):
            pass
    match = LEVEL.match(clean)
    if match:
        name = match[1].upper()
        return {'WARN': 'WARNING', 'FATAL': 'CRITICAL'}.get(name, name), False
    if match := NATIVE.match(clean):
        return {'I': 'INFO', 'W': 'WARNING', 'E': 'ERROR', 'F': 'CRITICAL'}[match[1]], False
    if TRACE.search(clean) or clean.startswith(('During handling of the above', 'The above exception was')):
        return 'ERROR', True
    if re.search(r'\b\w*Warning:', clean):
        return 'WARNING', False
    if FAILURE.search(clean):
        return 'ERROR', tracing and text.startswith((' ', '\t'))
    if tracing:
        # Keep source, caret, exception type and chained traceback context together.
        return 'ERROR', not clean or text.startswith((' ', '\t', '|', '+'))
    return 'OUTPUT', False
