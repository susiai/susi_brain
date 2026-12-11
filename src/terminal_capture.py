"""Mirror the server's inherited terminal descriptors, including native and worker output."""

import codecs
import errno
import os
import re
import select
import subprocess
import sys
import time
import termios
import tty
from contextlib import ExitStack, contextmanager
from pathlib import Path
from threading import Thread

from .terminal_log import TerminalLog, severity

# Even a line made entirely of escaped control characters fits the daily JSONL limit.
MAX_FRAGMENT = 8192
BREAKS = re.compile(r'(\r\n|\n|\r)')


class Lines:
    def __init__(self, log, stream):
        self.log, self.stream = log, stream
        self.pending = ''
        self.tracing = self.continuation = self.after_cr = False
        self.level = 'OUTPUT'
        self.at = None

    def emit(self, continues):
        if not self.continuation:
            self.level, self.tracing = severity(self.pending, self.tracing)
        self.log.log(dict(stream=self.stream, level=self.level, message=self.pending,
                          continuation=self.continuation), at=self.at)
        self.continuation, self.pending = continues, ''
        if not continues:
            self.at = None

    def feed(self, text):
        if not text:
            return
        if self.after_cr and text.startswith('\n'):
            text = text[1:]
        self.after_cr = text.endswith('\r')
        for part in BREAKS.split(text):
            if not part:
                continue
            if self.at is None:
                self.at = time.time()
            if part in ('\r', '\n', '\r\n'):
                if self.continuation and not self.pending:
                    self.continuation, self.at = False, None
                else:
                    self.emit(False)
                continue
            self.pending += part
            while len(self.pending) > MAX_FRAGMENT:
                tail = self.pending[MAX_FRAGMENT:]
                self.pending = self.pending[:MAX_FRAGMENT]
                self.emit(True)
                self.pending = tail


def mirror(fd, output, stream, log, keeper, finished):
    lines = Lines(log, stream)
    decoder = codecs.getincrementaldecoder('utf-8')(errors='replace')
    with os.fdopen(fd, 'rb', buffering=0) as source, ExitStack() as slave:
        if keeper >= 0:
            slave.callback(os.close, keeper)
        watch = [fd, finished] if keeper >= 0 else [fd]
        while True:
            ready, _, _ = select.select(watch, [], [], 1 if lines.pending else None)
            if fd not in ready:
                if finished in ready:
                    # macOS discards unread PTY bytes at last slave close. Release our
                    # extra slave only after the parent has stopped and the master is drained.
                    slave.close()
                    watch = [fd]
                elif lines.pending:
                    lines.emit(True)
                continue
            try:
                chunk = source.read(16384)
            except OSError as exc:
                if exc.errno == errno.EIO and keeper >= 0:
                    break
                raise
            if not chunk:
                break
            if output is not None:
                remaining = memoryview(chunk)
                try:
                    while remaining:
                        remaining = remaining[os.write(output, remaining):]
                except OSError:
                    output = None
            lines.feed(decoder.decode(chunk))
        lines.feed(decoder.decode(b'', final=True))
        if lines.pending:
            lines.emit(False)


def collect(directory, public_data, stdout, stderr, out_slave, err_slave, finished):
    log = TerminalLog(directory, public_data)
    with log, os.fdopen(finished, 'rb'):
        threads = [Thread(target=mirror, args=(fd, output, stream, log, keeper, finished))
                   for fd, output, stream, keeper in ((stdout, 1, 'stdout', out_slave),
                                                       (stderr, 2, 'stderr', err_slave))]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()


def mirror_channel(fd):
    if not os.isatty(fd):
        return os.pipe()
    # Preserve isatty() for libraries that only emit progress on an interactive terminal.
    master, slave = os.openpty()
    try:
        tty.setraw(slave)
        termios.tcsetwinsize(slave, termios.tcgetwinsize(fd))
    except BaseException:
        os.close(master)
        os.close(slave)
        raise
    return master, slave


@contextmanager
def capture_terminal(directory, public_data):
    # The collector lives outside the model/server process and drains its pipes even on a native abort.
    with ExitStack() as pipes, ExitStack() as lifetime:
        reads, writes = [], []
        for output in (sys.stdout, sys.stderr):
            output.flush()
        for fd in (1, 2):
            read, write = mirror_channel(fd)
            reads.append(read)
            writes.append(write)
            pipes.callback(os.close, read)
            pipes.callback(os.close, write)
        finished, running = os.pipe()
        pipes.callback(os.close, finished)
        lifetime.callback(os.close, running)
        keepers = [fd if os.isatty(fd) else -1 for fd in writes]
        inherited = (*reads, *(fd for fd in keepers if fd >= 0), finished)
        root = str(Path(__file__).resolve().parents[1])
        env = os.environ.copy()
        env['PYTHONPATH'] = os.pathsep.join(filter(None, (root, env.get('PYTHONPATH'))))
        process = subprocess.Popen([sys.executable, '-P', '-m', __package__ + '.terminal_capture',
            str(Path(directory).absolute()), str(Path(public_data).absolute()),
            *map(str, (*reads, *keepers, finished))], stdin=subprocess.DEVNULL,
            env=env, pass_fds=inherited, start_new_session=True)
        try:
            with ExitStack() as redirect:
                for fd, write in zip((1, 2), writes):
                    original = os.dup(fd)
                    redirect.callback(os.close, original)
                    os.dup2(write, fd)
                    redirect.callback(os.dup2, original, fd)
                pipes.close()
                if 'PYTHONUNBUFFERED' not in os.environ:
                    os.environ['PYTHONUNBUFFERED'] = '1'
                    redirect.callback(os.environ.pop, 'PYTHONUNBUFFERED', None)
                try:
                    yield
                finally:
                    sys.stdout.flush()
                    sys.stderr.flush()
        finally:
            pipes.close()
            lifetime.close()
            try:
                process.wait(timeout=6)
            except subprocess.TimeoutExpired:
                # A surviving child can still own stdout/stderr. Let the collector drain it.
                pass


if __name__ == '__main__':
    collect(sys.argv[1], sys.argv[2], *map(int, sys.argv[3:]))
