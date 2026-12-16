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
        def wait_for_state(busy, *, child_name=None):
            for _ in range(100):
                # A newly forked job can still have the shell's name until exec.
                if task_guard.at_risk(term, None) == busy and (
                    child_name is None or child_name in {
                        name for _, name in task_guard.child_processes(backend._child_pid, None)
                    }
                ):
                    return
                time.sleep(.02)
            raise AssertionError(f'task state never matched {busy=}, {child_name=}')
        wait_for_state(False)
        backend.write(b'sleep 1\r')
        wait_for_state(True)
        wait_for_state(False)
        backend.write(b'sleep 1 &\r')
        wait_for_state(True, child_name='sleep')
        assert not task_guard.at_risk(term, None, background=False)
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
    win = Mock(THEMES={'night': {}}, current_theme='night')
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


def test_confirmation_names_task_and_pane_without_arguments(monkeypatch):
    term = SimpleNamespace(is_starting=lambda: False, is_running=lambda: True,
                           _process_start_token=(['/tools/grow', 'private-arg'], '.', ()),
                           _backend=None, get_split_label=lambda: 'Seedlings')
    term._owner_window = SimpleNamespace(_custom_window_title='Garden', _find_tab_of_terminal=lambda _: 0,
                                         tab_terminals={0: [term, object()]},
                                         tab_widget=SimpleNamespace(tabText=lambda _: 'Orchard'))
    monkeypatch.setattr(task_guard, 'windows_parents', lambda: {})
    lines = task_guard.task_lines([term])
    assert len(lines) == 1
    assert all(part in ' '.join(lines[0]) for part in ('Garden', 'Orchard', 'Seedlings', 'grow'))
    assert 'private-arg' not in ' '.join(lines[0])


def test_windows_child_detail_and_opt_out(monkeypatch):
    monkeypatch.setattr(task_guard.sys, 'platform', 'win32')
    term = SimpleNamespace(is_starting=lambda: False, is_running=lambda: True,
                           _process_start_token=(['pwsh.exe'], '.', ()),
                           _backend=SimpleNamespace(_child_pid=77))
    children = {77: [(88, 'orchard.exe')]}
    assert task_guard.task_info(term, children, True) == ('orchard.exe', 'tasks.child')
    assert task_guard.task_info(term, children, False) is None


def test_startup_helper_excludes_neither_jobs_nor_later_children(monkeypatch):
    import time
    term = SimpleNamespace(is_starting=lambda: False, is_running=lambda: True,
                           _process_start_token=(['bash'], '.', ()),
                           _shell_initializing_until=time.monotonic() + 2,
                           _backend=SimpleNamespace(_child_pid=71, _master_fd=8))
    monkeypatch.setattr(task_guard.sys, 'platform', 'linux')
    monkeypatch.setattr(task_guard, 'process_image', lambda pid: '/bin/bash')
    monkeypatch.setattr(task_guard.os, 'tcgetpgrp', lambda fd: 71, raising=False)
    monkeypatch.setattr(task_guard.os, 'getpgid', lambda pid: 71 if pid == 72 else pid, raising=False)
    children = [(72, 'orchard')]
    monkeypatch.setattr(task_guard, 'child_processes', lambda *args: list(children))
    assert not task_guard.at_risk(term, None)
    children.append((73, 'garden'))
    assert task_guard.at_risk(term, None)
    children.pop()
    term._shell_initializing_until = 0
    assert task_guard.at_risk(term, None)


def test_native_powershell_idle_background_and_exit(tmp_path):
    import shutil
    import sys
    import time
    import pytest
    from terminal_backend import create_backend

    if sys.platform != 'win32':
        pytest.skip('Requires Windows ConPTY')
    shell = shutil.which('pwsh.exe') or shutil.which('powershell.exe')
    assert shell
    command = [shell, '-NoLogo', '-NoProfile']
    backend = create_backend()
    term = SimpleNamespace(_backend=backend, is_running=lambda: backend.is_running,
                           is_starting=lambda: False, screen=None,
                           _process_start_token=(command, str(tmp_path), ()))

    def wait_for_child(expected):
        for _ in range(150):
            parents = task_guard.windows_parents()
            if parents and task_guard.at_risk(term, parents) == expected:
                return parents
            time.sleep(.05)
        raise AssertionError(f'PowerShell child status never became {expected}')

    try:
        assert backend.start(command, cwd=str(tmp_path))
        wait_for_child(False)
        assert backend.write(b"Start-Process (Get-Process -Id $PID).Path -NoNewWindow "
                             b"-ArgumentList '-NoProfile -Command Start-Sleep 2'\r")
        parents = wait_for_child(True)
        from pathlib import Path
        names, status = task_guard.task_info(term, parents, True)
        assert Path(shell).name.lower() in names.lower()
        assert status == 'tasks.child'
        assert not task_guard.at_risk(term, parents, background=False)
        wait_for_child(False)
        assert backend.is_running
    finally:
        backend.stop()
