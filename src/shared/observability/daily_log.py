"""Buffered JSONL logging, daily append-only files and bounded-memory search."""

import atexit
import fcntl
import heapq
import json
import logging
import os
import re
import stat
import time
from collections import deque
from datetime import UTC, datetime
from itertools import groupby
from pathlib import Path
from threading import Event, Lock, RLock, Thread, current_thread

MAX_LINE_BYTES = 64 * 1024
MAX_PENDING_ENTRIES = 4096
MAX_PENDING_BYTES = 8 * 1024 * 1024
CLOSE_TIMEOUT = 5
STARTUP_TIMEOUT = 5
logger = logging.getLogger(__name__)


class WriterBusy(RuntimeError):
    """Another process owns this archive."""


def utc(value):
    return datetime.fromtimestamp(value, UTC).isoformat()


class BufferedDailyLog:
    """Call log(data); this class owns buffering, rotation, flushing and search.

    A directory has one writer, protected by a lifetime advisory lock. Files are
    named by the UTC day at flush time by default. event_day groups rows by their own UTC date.
    Flushes run periodically and at half capacity. Shutdown waits a bounded time.
    directory=None provides a bounded in-memory store for isolated callers.
    """

    def __init__(self, directory, *, prefix='log', capacity=10000, flush_interval=60,
                 clock=None, sequence_field=None, validate=None, on_restore=None, background_restore=False, event_day=False):
        if not re.fullmatch(r'[A-Za-z0-9_-]{1,64}', prefix) or capacity < 1 or flush_interval <= 0:
            raise ValueError('Invalid daily log configuration.')
        self.directory = Path(directory) if directory is not None else None
        self.prefix, self.capacity, self.flush_interval = prefix, capacity, flush_interval
        self.clock = clock or time.time
        self.background_restore = background_restore
        self.event_day = event_day
        self.sequence_field, self.validate, self.on_restore = sequence_field, validate, on_restore
        self.lock, self.flush_lock, self.stop_event = RLock(), Lock(), Event()
        self.wake = Event()
        self.cache, self.pending = deque(maxlen=capacity), deque()
        self.sequence = self.total = self.ignored_lines = 0
        self.pending_bytes = self.dropped = 0
        self.cache_only = deque()  # Dropped archive writes still visible in the recent cache.
        self.archive_ready = self.read_failed = False
        self.restored_through = {}
        self.files = {}
        self.started = self.closed = self.closing = False
        self.interrupted = None
        self.thread = self.lock_fd = None
        self.last_flush_at = self.last_error = None

    def _paths(self):
        pattern = re.compile(re.escape(self.prefix) + r'-\d{4}-\d{2}-\d{2}\.jsonl')
        return sorted(path for path in self.directory.iterdir()
                      if pattern.fullmatch(path.name) and path.is_file() and not path.is_symlink())

    def _open(self, path, flags, mode=0o600):
        fd = os.open(path, flags | os.O_NOFOLLOW | os.O_NONBLOCK, mode)
        try:
            if not stat.S_ISREG(os.fstat(fd).st_mode):
                raise OSError('A daily log file must be a regular file.')
        except BaseException:
            os.close(fd)
            raise
        return fd

    def _parse(self, line):
        try:
            if len(line) > MAX_LINE_BYTES:
                return None
            entry = json.loads(line)
            if (not isinstance(entry, dict) or set(entry) != {'sequence', 'timestamp', 'data'}
                    or type(entry['sequence']) is not int or entry['sequence'] < 1
                    or not isinstance(entry['timestamp'], str)
                    or datetime.fromisoformat(entry['timestamp']).tzinfo is None
                    or not isinstance(entry['data'], (dict, str))
                    or self.sequence_field is not None and (not isinstance(entry['data'], dict)
                        or entry['data'].get(self.sequence_field) != entry['sequence'])
                    or self.validate is not None and not self.validate(entry['data'])):
                return None
            json.dumps(entry, allow_nan=False)
            return entry
        except (ValueError, TypeError, OverflowError, RecursionError):
            return None

    def _forward(self, path):
        with os.fdopen(self._open(path, os.O_RDONLY), 'rb') as source:
            while line := source.readline(MAX_LINE_BYTES + 1):
                if len(line) > MAX_LINE_BYTES:
                    while line and not line.endswith(b'\n'):
                        line = source.readline(MAX_LINE_BYTES + 1)
                    yield None
                elif line.strip():
                    yield self._parse(line)

    def _reverse(self, path):
        with os.fdopen(self._open(path, os.O_RDONLY), 'rb') as source:
            position, tail, oversized = source.seek(0, os.SEEK_END), b'', False
            while position:
                size = min(MAX_LINE_BYTES, position)
                position -= size
                source.seek(position)
                lines = source.read(size).split(b'\n')
                if len(lines) == 1:
                    if not oversized:
                        tail = lines[0] + tail
                        if len(tail) > MAX_LINE_BYTES:
                            tail, oversized = b'', True
                    continue
                complete = ([lines[-1] + tail] if not oversized else []) + list(reversed(lines[1:-1]))
                for line in complete:
                    if line.strip():
                        entry = self._parse(line)
                        if entry is not None:
                            yield entry
                tail, oversized = lines[0], False
            if tail.strip() and not oversized:
                entry = self._parse(tail)
                if entry is not None:
                    yield entry

    def _restore_archive(self):
        if self.lock_fd is None:
            self.directory.mkdir(parents=True, exist_ok=True, mode=0o700)
            fd = self._open(self.directory / ('.' + self.prefix + '.lock'), os.O_RDWR | os.O_CREAT)
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                os.close(fd)
                raise WriterBusy('The daily log directory already has an active writer.') from None
            except BaseException:
                os.close(fd)
                raise
            self.lock_fd = fd

        latest, files = [], {}
        total = ignored = 0
        for path in self._paths():
            maximum = 0
            for entry in self._forward(path):
                if entry is None or entry['sequence'] <= maximum:
                    ignored += 1
                    continue
                maximum = entry['sequence']
                total += 1
                item = (maximum, total, entry)
                if len(latest) < self.capacity:
                    heapq.heappush(latest, item)
                elif maximum > latest[0][0]:
                    heapq.heapreplace(latest, item)
                # A read error can interrupt replay halfway through this file.
                if self.on_restore and maximum > self.restored_through.get(path, 0):
                    self.on_restore(entry['data'])
                    self.restored_through[path] = maximum
            files[path] = maximum
        with self.lock:
            maximum = max(files.values(), default=0)
            if self.total:
                # RAM-only cursors issued before we could inspect the archive
                # usually exceed its IDs. Reconcile a collision before publishing.
                shift = max(0, maximum - (self.sequence - self.total))
                if shift:
                    self._shift_local_sequences(shift)
            else:
                self.sequence = maximum
            self.total += total
            recent = [item[2] for item in sorted(latest)]
            available = self.capacity - len(self.cache)
            if available:
                self.cache.extendleft(reversed(recent[-available:]))
            self.files, self.ignored_lines = files, ignored
            self.archive_ready, self.last_error = True, None
            self.restored_through.clear()

    def _shift_local_sequences(self, shift):
        def shifted(entry):
            number = entry['sequence'] + shift
            data = entry['data']
            if self.sequence_field:
                data = {**data, self.sequence_field: number}
            return {**entry, 'sequence': number, 'data': data}

        self.cache = deque((shifted(entry) for entry in self.cache), maxlen=self.capacity)
        cache_ids = {entry['sequence'] for entry in self.cache}
        cache_only = {number + shift for number in self.cache_only}
        pending, self.pending = self.pending, deque()
        self.pending_bytes = 0
        for entry, _ in pending:
            updated = shifted(entry)
            if not self._enqueue(updated, self._encode(updated)) and updated['sequence'] in cache_ids:
                cache_only.add(updated['sequence'])
        self.cache_only = deque(sorted(cache_only))
        self.sequence += shift

    def start(self):
        restored = None
        with self.lock:
            if self.closed or self.closing:
                raise RuntimeError('The daily log is closed.')
            if self.started:
                return
            if self.directory is not None:
                if self.background_restore:
                    restored = Event()
                else:
                    try:
                        self._restore_archive()
                    except OSError:
                        logger.warning('Daily log archive unavailable. Recording in memory until retry.')
                    except BaseException:
                        self._release_writer()
                        raise
                if not self.archive_ready:
                    self.sequence = max(0, int(self.clock() * 1_000_000))
                    self.last_error = 'archive_unavailable'
            self.started = True
            if self.directory is not None:
                atexit.register(self.close)
                self.thread = Thread(target=self._run, args=(restored,), name='daily-log-' + self.prefix, daemon=True)
                self.thread.start()
        if restored is not None and not restored.wait(STARTUP_TIMEOUT):
            logger.warning('Daily log restore still in progress. Serving with in-memory history.')

    def _release_writer(self):
        if self.lock_fd is not None:
            fd, self.lock_fd = self.lock_fd, None
            try:
                os.close(fd)
            except OSError:
                logger.warning('Daily log writer lock could not be closed cleanly.')

    def _run(self, restored):
        try:
            if restored is not None:
                try:
                    self.flush()
                except (OSError, WriterBusy):
                    logger.warning('Daily log archive unavailable. Recording in memory until retry.')
                finally:
                    restored.set()
            while not self.stop_event.is_set():
                # Once a write fails, traffic must not accelerate disk retries.
                trigger = self.stop_event if self.last_error else self.wake
                trigger.wait(self.flush_interval)
                self.wake.clear()
                if self.stop_event.is_set():
                    break
                try:
                    self.flush()
                except (OSError, WriterBusy):
                    logger.warning('Daily log archive unavailable. The next flush will retry.')
            try:
                self.flush()
            except (OSError, WriterBusy):
                logger.error('Final daily log flush failed with %d entries unconfirmed.', len(self.pending))
        finally:
            with self.lock:
                self._release_writer()
                self.closed = True

    @staticmethod
    def _encode(entry):
        return (json.dumps(entry, ensure_ascii=False, allow_nan=False, separators=(',', ':')) + '\n').encode()

    def _enqueue(self, entry, encoded):
        size = len(encoded)
        if (len(self.pending) >= MAX_PENDING_ENTRIES or size > MAX_LINE_BYTES
                or self.pending_bytes + size > MAX_PENDING_BYTES):
            self.dropped += 1
            return False
        self.pending.append((entry, encoded))
        self.pending_bytes += size
        if self.last_error is None and (len(self.pending) * 2 >= MAX_PENDING_ENTRIES
                                        or self.pending_bytes * 2 >= MAX_PENDING_BYTES):
            self.wake.set()
        return True

    def log(self, data, *, at=None):
        """Queue a JSON object/string; optional at is its event time in epoch seconds."""
        self.start()
        with self.lock:
            if self.closed or self.closing:
                raise RuntimeError('The daily log is closed.')
            sequence = self.sequence + 1
            # Round trip to detach caller-owned dictionaries and validate JSON values.
            data = json.loads(json.dumps(data, ensure_ascii=False, allow_nan=False))
            if self.sequence_field is not None:
                data[self.sequence_field] = sequence
            entry = {'sequence': sequence, 'timestamp': utc(self.clock() if at is None else at), 'data': data}
            encoded = self._encode(entry)
            if len(encoded) > MAX_LINE_BYTES or self._parse(encoded) is None:
                raise ValueError('A log entry must be valid JSON and fit within 64 KiB.')
            self.sequence = sequence
            self.total += 1
            if len(self.cache) == self.capacity and self.cache_only and self.cache[0]['sequence'] == self.cache_only[0]:
                self.cache_only.popleft()
            self.cache.append(entry)
            if self.directory is not None and not self._enqueue(entry, encoded):
                self.cache_only.append(sequence)
            return sequence

    def _append(self, path, payload):
        with os.fdopen(self._open(path, os.O_RDWR | os.O_APPEND | os.O_CREAT), 'ab', buffering=0) as output:
            size = os.fstat(output.fileno()).st_size
            if size and os.pread(output.fileno(), 1, size - 1) != b'\n':
                payload = b'\n' + payload  # Keep a crash-truncated tail separate; never rewrite it.
            remaining = memoryview(payload)
            while remaining:
                written = output.write(remaining)
                if not written:
                    raise OSError('The daily log append made no progress.')
                remaining = remaining[written:]
            os.fsync(output.fileno())
        fd = os.open(self.directory, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)

    def flush(self):
        """Append pending batches to their daily files, preserving the queue on error."""
        if self.directory is None:
            return
        with self.flush_lock:
            if self.closed or not self.started or (self.closing and current_thread() is not self.thread):
                return
            if not self.archive_ready:
                self._restore_archive()
            with self.lock:
                count = len(self.pending)
            try:
                if self.interrupted:
                    path, size = self.interrupted
                    self._write_batch(path, size, reconcile=True)
                    count -= size
                if count:
                    if self.event_day:
                        with self.lock:
                            days = [entry['timestamp'][:10] for entry, _ in self.pending][:count]
                        for day, group in groupby(days):
                            self._write_batch(self.directory / f'{self.prefix}-{day}.jsonl', sum(1 for _ in group))
                    else:
                        day = datetime.fromtimestamp(self.clock(), UTC).date().isoformat()
                        self._write_batch(self.directory / f'{self.prefix}-{day}.jsonl', count)
            except OSError:
                with self.lock:
                    self.last_error = 'append_failed'
                raise

    def _write_batch(self, path, count, *, reconcile=False):
        with self.lock:
            batch = list(self.pending)[:count]
        self.interrupted = (path, count)
        found = set()
        if reconcile:
            # Only the interrupted file can contain unconfirmed rows. This also
            # works when a retry crosses midnight. Re-sync even a complete batch.
            first = batch[0][0]['sequence']
            try:
                for entry in self._reverse(path):
                    if entry['sequence'] < first:
                        break
                    if entry['sequence'] <= batch[-1][0]['sequence']:
                        found.add(entry['sequence'])
            except FileNotFoundError:
                pass
        self._append(path, b''.join(encoded for entry, encoded in batch if entry['sequence'] not in found))
        with self.lock:
            for _ in batch:
                _, encoded = self.pending.popleft()
                self.pending_bytes -= len(encoded)
            self.files[path] = batch[-1][0]['sequence']
            self.last_flush_at, self.last_error = utc(self.clock()), None
            self.interrupted = None

    def search(self, *, limit=100, before=None, query=None, filters=None, exclude=None, since=None, until=None):
        """Search disk plus RAM, newest sequence first, with a stable exclusive cursor.

        query is a case-insensitive literal JSON-text search, never a regex/shell.
        filters/exclude match dictionary fields; since is inclusive, until exclusive.
        Cached latest pages avoid disk reads; older searches stream bounded blocks.
        """
        if limit < 1:
            raise ValueError('Search limit must be positive.')
        if not self.started and not self.closed:
            self.start()
        with self.lock:
            cache, pending = list(self.cache), list(self.pending)
            files, upper, total = self.files.copy(), self.sequence, self.total
            partial = self.directory is not None and not self.archive_ready
        query = query.casefold() if query else None

        def matches(entry):
            if entry['sequence'] > upper or before is not None and entry['sequence'] >= before:
                return False
            value, at = entry['data'], datetime.fromisoformat(entry['timestamp'])
            if since is not None and at < since or until is not None and at >= until:
                return False
            if filters and (not isinstance(value, dict) or any(value.get(key) != item for key, item in filters.items())):
                return False
            if exclude and isinstance(value, dict) and any(value.get(key) == item for key, item in exclude.items()):
                return False
            return not query or query in json.dumps(value, ensure_ascii=False).casefold()

        rows = []
        for entry in reversed(cache):
            if matches(entry):
                rows.append(entry)
                if len(rows) > limit:
                    break
        if self.directory is not None and len(rows) <= limit and total > len(cache):
            found, best = {}, []

            def offer(entry):
                key = entry['sequence']
                if key in found:
                    return
                if len(best) < limit + 1:
                    heapq.heappush(best, key)
                elif key > best[0]:
                    del found[heapq.heapreplace(best, key)]
                else:
                    return
                found[key] = entry

            for entry in rows:
                offer(entry)
            for entry, _ in pending:
                if matches(entry):
                    offer(entry)
            failed = attempted = False
            for path, maximum in sorted(files.items(), key=lambda item: item[1], reverse=True):
                if len(best) > limit and maximum < best[0]:
                    break
                attempted = True
                try:
                    for entry in self._reverse(path):
                        if len(best) > limit and entry['sequence'] < best[0]:
                            break
                        if matches(entry):
                            offer(entry)
                except OSError:
                    failed = True
            partial |= failed
            if attempted:
                with self.lock:
                    self.read_failed = failed
            rows = [found[key] for key in sorted(found, reverse=True)]
        page = rows[:limit]
        return {'entries': json.loads(json.dumps(page)), 'partial': partial,
                'next_before': page[-1]['sequence'] if len(rows) > limit else None}

    def metadata(self):
        with self.lock:
            durable = self.directory is not None
            evicted = self.dropped - len(self.cache_only) if durable else self.total - len(self.cache)
            return {'storage': 'daily-jsonl' if self.archive_ready else 'process-local', 'cache_entries': len(self.cache),
                    'retained_entries': self.total - evicted, 'evicted_entries': evicted,
                    'buffered_entries': len(self.pending), 'buffered_bytes': self.pending_bytes,
                    'dropped_entries': self.dropped, 'read_error': self.read_failed,
                    'buffer_capacity': MAX_PENDING_ENTRIES, 'buffer_byte_capacity': MAX_PENDING_BYTES,
                    'flush_interval_seconds': self.flush_interval, 'last_flush_at': self.last_flush_at,
                    'error': self.last_error, 'ignored_lines': self.ignored_lines}

    def close(self):
        with self.lock:
            if self.closed or self.closing:
                return
            self.closing = True
            self.stop_event.set()
            self.wake.set()
            atexit.unregister(self.close)
            if self.thread is None:
                self.closed = True
                return
        if self.thread is not current_thread():
            self.thread.join(CLOSE_TIMEOUT)
            if self.thread.is_alive():
                logger.error('Timed out waiting for the final daily log flush.')

    def __enter__(self):
        self.start()
        return self

    def __exit__(self, *_):
        self.close()
