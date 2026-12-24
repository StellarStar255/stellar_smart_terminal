"""Unix PTY startup across the fresh-interpreter boundary."""
import os
import select
import sys
import threading
from unittest.mock import patch

import pytest

from terminal_backend import create_backend

pytestmark = pytest.mark.skipif(os.name != 'posix', reason='Unix controlling terminal')


def test_launch_from_thread_preserves_controlling_terminal(tmp_path, monkeypatch):
    backend = create_backend()
    data, status = [], []
    finished = threading.Event()
    backend.on_output = data.append

    def exited(code):
        status.append(code)
        finished.set()

    backend.on_exit = exited
    folder = tmp_path / '青梨 orchard'
    folder.mkdir()
    monkeypatch.setenv('ORCHARD_NAME', '黄梨')
    script = """
import os, sys
assert all(os.isatty(fd) for fd in (0, 1, 2))
assert os.getpid() == os.getsid(0) == os.getpgrp() == os.tcgetpgrp(0)
assert os.get_terminal_size(0) == (93, 31)
assert os.path.samefile('.', sys.argv[1])
assert sys.argv[2:] == ['a b', '', '梨', '$HOME']
assert os.environ['ORCHARD_NAME'] == '黄梨'
assert os.isatty(os.open('/dev/tty', os.O_RDWR))
print('ready', os.getpid(), flush=True)
input()
raise SystemExit(7)
"""
    command = [sys.executable, '-I', '-S', '-c', script, str(folder), 'a b', '', '梨', '$HOME']
    result = []
    worker = threading.Thread(target=lambda: result.append(backend.start(command, str(folder), 93, 31)))
    try:
        with patch.object(os, 'fork', side_effect=AssertionError('unsafe fork')):
            worker.start()
            worker.join(5)
        assert result == [True], backend.start_error
        pid = backend._child_pid
        assert backend.write(b'go\r')
        assert finished.wait(5)
        assert status == [7], data
        assert f'ready {pid}'.encode() in b''.join(data)
    finally:
        backend.stop()


def test_helper_failure_is_not_reported_as_a_shell(tmp_path):
    backend = create_backend()
    try:
        with patch.object(backend, '_launcher_command', return_value=[sys.executable, '-I', '-S', '-c', 'pass']):
            assert not backend.start(['/bin/sh'])
        assert backend.start_error
        assert not backend.start(['/bin/sh'], str(tmp_path / 'missing'))
        assert 'missing' in backend.start_error
        assert not backend.start(['missing-orchard-command'])
        assert 'missing-orchard-command' in backend.start_error
        assert backend._master_fd is None and backend._exec_status_fd is None
    finally:
        backend.stop()


def test_ready_marker_is_not_exec_success():
    backend = create_backend()
    held = "import os,signal; os.write(3,b'\\0'); signal.pause()"
    try:
        with patch.object(backend, '_launcher_command', return_value=[sys.executable, '-I', '-S', '-c', held]):
            fd = backend.begin_start(['/bin/sh'], None, 80, 24)
        assert select.select([fd], [], [], 5)[0]
        assert backend.finish_start(blocking=False) is None
        assert not backend.is_running
    finally:
        backend.stop()
