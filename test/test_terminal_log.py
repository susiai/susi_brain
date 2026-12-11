"""Exercise real inherited file descriptors and read-only operator history without a TCP listener."""

import json
import os
from pathlib import Path
import subprocess
import sys
import time
from datetime import datetime

import pytest
from fastapi.testclient import TestClient

from src.config import ComputeSettings
from src.main import create_compute_app
from src.terminal_capture import Lines
from src.terminal_log import TerminalLog

ROOT = Path(__file__).resolve().parents[1]
ROUTE = '/api/v1/compute/monitoring/terminal'


@pytest.mark.parametrize('abrupt', [False, True])
def test_command_keeps_console_and_archives_child_native_and_python_output(tmp_path, abrupt):
    script = r'''
import logging, os, subprocess, sys
from src.cli import main
import uvicorn
def simulate_server(app, **kwargs):
    print("Hello from Brain", flush=True)
    logging.warning("ordinary warning")
    os.write(2, b"INFO:     connection open\n")
    subprocess.run([sys.executable, "-c", "import os; os.write(2, b'ERROR:worker:failed\\n')"], check=True)
    os.write(1, b'progress\rnext\r\n')
    os.write(1, b'x' * 20000 + b'\n')
    os.write(2, 'Traceback (most recent call last):\n  File "worker.py", line 7\nValueError: Grüße\n'.encode())
    os.write(1, b'last fragment')
    if sys.argv[1] == "True":
        os._exit(73)
uvicorn.run = simulate_server
sys.exit(main(["compute"]))
'''
    result = subprocess.run([sys.executable, '-c', script, str(abrupt)], cwd=tmp_path,
        env={**os.environ, 'PYTHONPATH': str(ROOT)}, capture_output=True, timeout=15)
    assert result.returncode == (73 if abrupt else 0), result.stderr
    assert result.stdout == b'Hello from Brain\nprogress\rnext\r\n' + b'x' * 20000 + b'\nlast fragment'
    assert b'ERROR:worker:failed' in result.stderr and b'ordinary warning' in result.stderr
    path, = (tmp_path / 'logs/compute/terminal').glob('terminal-*.jsonl')
    rows = [json.loads(line)['data'] for line in path.read_text().splitlines()]
    assert [r['message'] for r in rows if r['level'] == 'ERROR'] == [
        'ERROR:worker:failed', 'Traceback (most recent call last):', '  File "worker.py", line 7', 'ValueError: Grüße']
    output = [r for r in rows if r['stream'] == 'stdout']
    assert [r['message'] for r in output[:3]] == ['Hello from Brain', 'progress', 'next']
    assert ''.join(r['message'] for r in output[3:-1]) == 'x' * 20000
    assert output[-2]['continuation'] and output[-1]['message'] == 'last fragment'
    assert [(r['level'], r['stream']) for r in rows if 'connection open' in r['message']] == [('INFO', 'stderr')]
    assert path.stat().st_mode & 0o077 == 0


def test_read_only_dashboard_filters_by_level_and_timezone_across_daily_files(tmp_path):
    logs = tmp_path / 'logs'
    app = create_compute_app(ComputeSettings(susi_api_key='operator', request_log_directory=logs))
    directory = logs / 'terminal'
    headers = {'Authorization': 'Bearer operator'}
    with TestClient(app) as client:
        assert client.get(ROUTE).status_code == 401
        assert client.get(ROUTE, headers={**headers, 'Origin': 'http://other.example'}).status_code == 403
        assert client.get(ROUTE, headers=headers).json() == {'entries': [], 'next_before': None}
        assert not directory.exists()
        def add(log, timestamp, level, text):
            log.log(dict(message=text, stream='stderr', level=level, continuation=False),
                    at=datetime.fromisoformat(timestamp).timestamp())
        with TerminalLog(directory, tmp_path / 'data') as log:
            add(log, '2026-01-01T23:59:58Z', 'ERROR', 'first')
            add(log, '2026-01-02T00:00:00Z', 'WARNING', 'warning')
            add(log, '2026-01-02T00:00:01Z', 'CRITICAL', 'second')
            log.flush()
            assert sorted(p.name for p in directory.glob('*.jsonl')) == ['terminal-2026-01-01.jsonl','terminal-2026-01-02.jsonl']
            params = {'severity': 'errors', 'limit': 1, 'since': '2026-01-02T00:59:58+01:00',
                      'until': '2026-01-02T00:00:02Z'}
            page = client.get(ROUTE, headers=headers, params=params)
            assert page.headers['cache-control'] == 'no-store'
            assert [r['message'] for r in page.json()['entries']] == ['second']
            params['before'] = page.json()['next_before']
            add(log, '2026-01-02T00:00:01Z', 'ERROR', 'new arrival')
            log.flush()
            previous = client.get(ROUTE, headers=headers, params=params).json()
            assert [r['message'] for r in previous['entries']] == ['first'] and not previous['next_before']
        page = client.get(ROUTE, headers=headers, params={'until':'2026-01-02T00:00:01Z','severity':'warnings'})
        assert [r['message'] for r in page.json()['entries']] == ['warning']
        for params in ({'since':'2026-01-02'}, {'since':'2026-02-01T00:00Z', 'until':'2026-01-01T00:00Z'},
                       {'before':'../data'}, {'limit':201}):
            assert client.get(ROUTE, headers=headers, params=params).status_code == 422


def test_terminal_archive_rejects_link_to_public_tree(tmp_path):
    public = tmp_path / 'public'
    public.mkdir()
    link = tmp_path / 'terminal'
    link.symlink_to(public)
    archive = TerminalLog(link, public)
    with pytest.raises(OSError):
        archive.page(None, None, 'all', None, 100)
    assert not list(public.iterdir())


def test_error_levels_are_determined_from_output_not_stream(tmp_path):
    archive = TerminalLog(tmp_path / 'terminal', tmp_path / 'data')
    with archive:
        lines = Lines(archive, 'stdout')
        lines.feed('\x1b[31mERROR\x1b[0m: oops\n{"event":"failure","level":"CRITICAL"}\n')
        lines.feed('W1211 09:20:12.487000 normal warning\nprogress\r')
        lines.feed('\nscript.py:14: UserWarning: one warning\n')
    rows, _ = archive.page(None, None, 'all', None, 20)
    assert [row['level'] for row in reversed(rows)] == ['ERROR','CRITICAL','WARNING','OUTPUT','WARNING']


@pytest.mark.parametrize('abrupt', [False, True])
def test_interactive_worker_still_sees_a_terminal(tmp_path, abrupt):
    import select
    import tty
    master, slave = os.openpty()
    try:
        tty.setraw(slave)
        script = """
import os, sys
from src.terminal_capture import capture_terminal
with capture_terminal('logs', 'data'):
    if os.isatty(1):
        os.write(1, b'healthy terminal\\n')
    if sys.argv[1] == 'True':
        os._exit(73)
"""
        result = subprocess.run([sys.executable, '-c', script, str(abrupt)], cwd=tmp_path, stdout=slave,
                                stderr=subprocess.PIPE, env={**os.environ, 'PYTHONPATH': str(ROOT)}, timeout=10)
        assert result.returncode == (73 if abrupt else 0), result.stderr
        assert select.select([master], [], [], 1)[0]
        assert os.read(master, 2048) == b'healthy terminal\n'
        file, = (tmp_path / 'logs').glob('*.jsonl')
        assert json.loads(file.read_text())['data']['message'] == 'healthy terminal'
    finally:
        os.close(master)
        os.close(slave)


def test_dashboard_reads_flushed_fragment_while_writer_is_running(tmp_path):
    from src.terminal_capture import capture_terminal
    settings = ComputeSettings(request_log_directory=tmp_path / 'logs', susi_api_key='operator')
    directory = settings.request_log_directory / 'terminal'
    with capture_terminal(directory, settings.data_path), TestClient(create_compute_app(settings)) as client:
        os.write(2, b'ERROR: native message without newline')
        deadline = time.monotonic() + 6
        while time.monotonic() < deadline:
            response = client.get(ROUTE, params={'severity': 'errors'}, headers={'Authorization': 'Bearer operator'})
            assert response.status_code == 200
            if any(row['message'] == 'ERROR: native message without newline' for row in response.json()['entries']):
                break
            time.sleep(.05)
        else:
            pytest.fail('A flushed fragment did not reach the live dashboard.')
        os.write(2, b' (continued)\n')
    rows, _ = TerminalLog(directory, settings.data_path).page(None, None, 'errors', None, 100)
    assert rows[0]['message'] == ' (continued)' and rows[0]['continuation']
