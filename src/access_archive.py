"""Daily service access archives. Body chunks and searchable metadata share one SQLite file."""

import asyncio
import json
import logging
import os
import sqlite3
import stat
import time
from collections import deque
from contextlib import closing
from datetime import date
from itertools import islice
from pathlib import Path
from threading import Condition, Thread

CHUNK = 64 * 1024
QUEUE_LIMIT = 256
SERVICES = ('text', 'stt', 'tts')
logger = logging.getLogger(__name__)

SCHEMA = """
CREATE TABLE IF NOT EXISTS operations (
    seq INTEGER PRIMARY KEY, id TEXT UNIQUE NOT NULL, ip TEXT, duration REAL, status INTEGER, metadata TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS operations_ip ON operations(ip, seq);
CREATE INDEX IF NOT EXISTS operations_duration ON operations(duration);
CREATE TABLE IF NOT EXISTS bodies (
    id TEXT NOT NULL, side TEXT NOT NULL, offset INTEGER NOT NULL, data BLOB NOT NULL,
    PRIMARY KEY (id, side, offset)
) WITHOUT ROWID;
"""


class ServiceArchive:
    def __init__(self, directory: Path, public_data: Path):
        self.directory = directory
        self.public_data = public_data.resolve()
        self.pending = deque()
        self.condition = Condition()
        self.thread = None
        self.closed = False
        self.error = None
        self.dropped = 0

    def _private_directory(self):
        if self.directory.is_symlink() or self.directory.resolve().is_relative_to(self.public_data):
            raise OSError('Unsafe service archive directory')
        return self.directory

    def _path(self, day):
        path = self._private_directory() / (day.isoformat() + '.sqlite3')
        if path.is_symlink():
            raise OSError('Unsafe service archive file')
        return path

    async def put(self, day, uid, blocks=(), metadata=None):
        # Keep a few slots for completion records even when payload storage stalls.
        limit = QUEUE_LIMIT if metadata is not None else QUEUE_LIMIT - 16
        until = time.monotonic() + .25
        while True:
            with self.condition:
                if not self.closed and len(self.pending) < limit:
                    self.pending.append((day, uid, blocks, metadata))
                    if self.thread is None:
                        self.thread = Thread(target=self._run, daemon=True, name='access-' + self.directory.name)
                        try:
                            self.thread.start()
                        except RuntimeError:
                            self.thread = None
                            self.pending.pop()
                            self.dropped += 1
                            self.error = 'write_failed'
                            logger.exception('Could not start the %s archive writer', self.directory.name)
                            return False
                    self.condition.notify_all()
                    return True
                if self.closed or self.error or time.monotonic() >= until:
                    self.dropped += 1
                    return False
            await asyncio.sleep(.005)

    def _write(self, batch):
        path = self._path(batch[0][0])
        path.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
        fd = os.open(path, os.O_CREAT | os.O_WRONLY | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
        try:
            if not stat.S_ISREG(os.fstat(fd).st_mode):
                raise OSError('Unsafe service archive file')
        finally:
            os.close(fd)
        with closing(sqlite3.connect(path, timeout=1)) as db:
            db.executescript(SCHEMA)
            with db:
                for _, uid, blocks, meta in batch:
                    if meta is not None:
                        db.execute("""INSERT INTO operations(id,ip,duration,status,metadata) VALUES(?,?,?,?,?)
                            ON CONFLICT(id) DO UPDATE SET duration=excluded.duration, status=excluded.status,
                            metadata=excluded.metadata""", (uid, meta['ip'], meta['duration_seconds'],
                            meta['status'], json.dumps(meta, ensure_ascii=True)))
                    db.executemany('INSERT OR IGNORE INTO bodies VALUES(?,?,?,?)',
                                   ((uid, side, offset, data) for side, offset, data in blocks))

    def _run(self):
        while True:
            with self.condition:
                if not self.pending and not self.closed:
                    self.condition.wait_for(lambda: self.pending or self.closed, timeout=1)
                if not self.pending:
                    self.thread = None
                    self.condition.notify_all()
                    return
                day = self.pending[0][0]
                batch = []
                for item in islice(self.pending, 64):
                    if item[0] != day:
                        break
                    batch.append(item)
            try:
                self._write(batch)
            except (OSError, sqlite3.Error):
                with self.condition:
                    if self.error is None:
                        logger.warning('Access archive unavailable for %s. Pending writes will be retried.', self.directory.name)
                    self.error = 'write_failed'
                    if self.closed:
                        logger.error('Unconfirmed access archive writes for %s: %d', self.directory.name, len(self.pending))
                        self.thread = None
                        return
                    self.condition.wait_for(lambda: self.closed, timeout=1)
            else:
                with self.condition:
                    for _ in batch:
                        self.pending.popleft()
                    self.error = None
                    self.condition.notify_all()

    def close(self):
        with self.condition:
            self.closed = True
            self.condition.notify_all()
            thread = self.thread
        if thread:
            thread.join(2)
            if thread.is_alive():
                logger.error('Access archive shutdown deadline exceeded for %s', self.directory.name)

    def status(self):
        with self.condition:
            return dict(pending=len(self.pending), dropped_writes=self.dropped, error=self.error)

    def days(self):
        directory = self._private_directory()
        if not directory.exists():
            return []
        days = []
        for path in directory.iterdir():
            if path.suffix != '.sqlite3' or path.is_symlink() or not path.is_file():
                continue
            try:
                parsed = date.fromisoformat(path.stem)
            except ValueError:
                continue
            if parsed.isoformat() == path.stem:
                days.append(path.stem)
        return sorted(days, reverse=True)

    def reader(self, day: date):
        path = self._path(day)
        if not path.is_file():
            raise FileNotFoundError
        db = sqlite3.connect(path.absolute().as_uri() + '?mode=ro', uri=True, timeout=1)
        db.row_factory = sqlite3.Row
        return db

    @staticmethod
    def _record(db, row):
        meta = json.loads(row['metadata'])
        if meta['outcome'] == 'open':
            # A running stream or interrupted worker may already have durable body chunks.
            for side in ('request', 'response'):
                last = db.execute("""SELECT offset + length(data) FROM bodies WHERE id=? AND side=?
                                     ORDER BY offset DESC LIMIT 1""", (meta['id'], side)).fetchone()
                if last:
                    meta[side]['bytes'] = max(meta[side]['bytes'], last[0])
                    meta[side]['stored_bytes'] = last[0]
                if not meta[side]['redacted'] and meta[side]['stored_bytes'] < meta[side]['bytes']:
                    meta[side]['complete'] = False
        return meta

    def search(self, day, ip, minimum, maximum, status, before, limit):
        with self.condition:
            self.condition.wait_for(lambda: not self.pending or self.error, timeout=.2)
        try:
            db = self.reader(day)
        except FileNotFoundError:
            return [], None
        terms, params = [], []
        for term, value in [('ip = ?', ip), ('duration >= ?', minimum), ('duration <= ?', maximum),
                            ('status = ?', status), ('seq < ?', before)]:
            if value is not None:
                terms.append(term)
                params.append(value)
        where = ' WHERE ' + ' AND '.join(terms) if terms else ''
        with closing(db):
            rows = db.execute('SELECT seq, metadata FROM operations' + where + ' ORDER BY seq DESC LIMIT ?',
                              [*params, limit + 1]).fetchall()
            records = [self._record(db, row) for row in rows[:limit]]
        return records, rows[limit - 1]['seq'] if len(rows) > limit else None

    def body_info(self, day, uid, side):
        with closing(self.reader(day)) as db:
            row = db.execute('SELECT metadata FROM operations WHERE id=?', (uid,)).fetchone()
            if row is None:
                raise FileNotFoundError
            return self._record(db, row)[side]

    def chunks(self, day, uid, side, length, start=0):
        # Release each read transaction before yielding to a potentially slow client.
        offset, end = start, start + length
        while offset < end:
            with closing(self.reader(day)) as db:
                rows = db.execute("""SELECT offset, data FROM bodies WHERE id=? AND side=?
                                     AND offset>=? AND offset<? ORDER BY offset LIMIT 16""",
                                  (uid, side, offset - offset % CHUNK, end)).fetchall()
            if not rows:
                raise OSError('Expected archive bytes are unavailable')
            for row in rows:
                skip = offset - row['offset']
                if skip < 0 or skip >= len(row['data']):
                    raise OSError('Non-contiguous archive body')
                data = row['data'][skip:skip + end - offset]
                offset += len(data)
                yield data
