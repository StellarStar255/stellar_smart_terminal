from types import SimpleNamespace

import task_guard


def test_foreground_job(monkeypatch):
    term = SimpleNamespace(is_starting=lambda: False, is_running=lambda: True,
                           _process_start_token=(['bash'], '.', ()), screen=None,
                           _backend=SimpleNamespace(_child_pid=101, _master_fd=8))
    monkeypatch.setattr(task_guard, 'process_image', lambda pid: '/bin/bash')
    monkeypatch.setattr(task_guard.sys, 'platform', 'linux')
    monkeypatch.setattr(task_guard.os, 'tcgetpgrp', lambda fd: 101, raising=False)
    assert not task_guard.at_risk(term, None)
    term._preset_pending = True
    assert task_guard.at_risk(term, None)
    term._preset_pending = False
    monkeypatch.setattr(task_guard.os, 'tcgetpgrp', lambda fd: 102)
    assert task_guard.at_risk(term, None)
    monkeypatch.setattr(task_guard.sys, 'platform', 'win32')
    assert not task_guard.at_risk(term, {102})
    assert task_guard.at_risk(term, {101})
    term._process_start_token = (['ssh'], '.', ())
    assert task_guard.at_risk(term, set())
    term.is_running = lambda: False
    assert not task_guard.at_risk(term, None)


def test_real_shell_and_foreground_task(tmp_path):
    import time
    import sys
    import pytest
    from terminal_backend import create_backend

    if sys.platform == 'win32':
        pytest.skip('POSIX foreground process group')
    backend = create_backend()
    term = SimpleNamespace(_backend=backend, is_running=lambda: backend.is_running,
                           is_starting=lambda: False, screen=None,
                           _process_start_token=(['/bin/sh'], str(tmp_path), ()))
    try:
        assert backend.start(['/bin/sh'], cwd=str(tmp_path))
        def wait_for_state(busy):
            for _ in range(100):
                if task_guard.at_risk(term, None) == busy:
                    return
                time.sleep(.02)
            raise AssertionError(f'foreground status never became {busy}')
        wait_for_state(False)
        backend.write(b'sleep 1\r')
        wait_for_state(True)
        wait_for_state(False)
        backend.write(b'exec sleep 2\r')
        wait_for_state(True)
        assert task_guard.os.tcgetpgrp(backend._master_fd) == backend._child_pid
    finally:
        backend.stop()


def test_guard_opt_out_and_split_cancel(monkeypatch):
    from unittest.mock import Mock
    from PyQt6.QtWidgets import QMessageBox

    term = SimpleNamespace(is_starting=lambda: True)
    box = Mock()
    box.exec.return_value = QMessageBox.StandardButton.Cancel
    win = Mock()
    win._make_styled_message_box.return_value = box
    monkeypatch.setattr(task_guard.app_config, 'read_config', lambda: {'task_close_guard': False})
    assert task_guard.confirm_close(win, [term])
    box.exec.assert_not_called()
    monkeypatch.setattr(task_guard.app_config, 'read_config', lambda: {})
    assert not task_guard.confirm_close(win, [term])
    box.setDefaultButton.assert_called_once_with(QMessageBox.StandardButton.Cancel)


def test_windows_process_snapshot():
    import os
    import sys
    import pytest
    if sys.platform != 'win32':
        pytest.skip('Windows process snapshot')
    assert os.getppid() in task_guard.windows_parents()


def test_starting_empty_shell_vs_pending_work():
    term = SimpleNamespace(is_starting=lambda: True, _startup_input=[],
                           _process_start_token=(['bash'], '.', ()))
    assert not task_guard.at_risk(term, None)
    term._startup_input.append(lambda: None)
    assert task_guard.at_risk(term, None)
    term._startup_input.clear()
    term._process_start_token = (['bash'], '.', ('echo plum',))
    assert task_guard.at_risk(term, None)
