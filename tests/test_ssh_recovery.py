"""Managed Remote terminal sessions, independent of the local SSH installation."""
import os
from dataclasses import replace
from unittest.mock import Mock

import pytest
from PyQt6.QtCore import Qt
from PyQt6.QtTest import QTest
from PyQt6.QtWidgets import QApplication, QMenu

import app_config
import ssh_recovery as sr
from ssh_session import HostConfig
from terminal_widget import TerminalWidget

os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')
_APP = None


class Backend:
    is_running = False

    def start(self, args, *_):
        self.args = args
        self.inputs = []
        self.is_running = True
        return True

    def write(self, data):
        self.inputs.append(data)
        return True

    def resize(self, *_):
        pass

    def stop(self):
        self.is_running = False

    def end(self, text=b'Connection to studio closed by remote host.\r\n', status=255):
        if text:
            self.on_output(text)
        self.is_running = False
        self.on_exit(status)


@pytest.fixture
def host(tmp_path, monkeypatch):
    global _APP
    _APP = QApplication.instance() or QApplication([])
    monkeypatch.setattr(app_config, 'get_config_path', lambda: tmp_path / 'settings.json')
    monkeypatch.setattr('terminal_widget.create_backend', Backend)
    monkeypatch.setattr('ssh_control.master_socket_exists', lambda h: False)
    return HostConfig('studio', 'studio.example.invalid', user='artist')


@pytest.fixture
def pane(host):
    term = TerminalWidget()
    term.resize(480, 260)
    term.show()
    sr.SSHRecovery(term, host, '/sample library', True, True).launch()
    try:
        yield term
    finally:
        term.cleanup()
        term.deleteLater()
        _APP.processEvents()


def test_host_options_and_rename(host, monkeypatch):
    from remote_explorer_widget import RemoteExplorerPanel
    panel = RemoteExplorerPanel(theme={})
    try:
        menu = QMenu(panel)
        panel._add_recovery_menu(menu, host)
        auto, tmux = menu.actions()[0].menu().actions()
        assert auto.isChecked() and not tmux.isChecked()
        tmux.trigger()
        auto.trigger()
        assert sr.preferences(host) == (False, True)
        assert sr.preferences(replace(host, port=2222)) == (True, False)
        renamed = replace(host, alias='project')
        assert sr.move_preferences(host, renamed)
        assert sr.preferences(renamed) == (False, True)
        assert sr.preferences(host) == (True, False)
        assert sr.move_preferences(renamed)
        assert sr.preferences(renamed) == (True, False)
        monkeypatch.setattr(panel, '_is_mfa_host', lambda alias: True)
        panel._add_recovery_menu(menu, host)
        assert not menu.actions()[-1].menu().actions()[0].isEnabled()
    finally:
        panel.close()
        panel.deleteLater()


def test_reconnect_uses_same_tmux_and_never_queues_input(pane):
    recovery = pane._ssh_recovery
    old = pane._backend
    assert 'new-session' in old.args[-1] and recovery.session in old.args[-1]
    old.on_output(b'earlier work\r\n' + sr._READY[:4])
    old.on_output(sr._READY[4:])
    assert recovery.attach
    old.end()
    assert recovery.timer.isActive() and recovery.retry.isVisible()
    pane.send_text('ignored\r')
    pane._start_and_execute(['ignored'])
    assert pane._backend is old and not old.inputs
    recovery.deadline = 0
    recovery._tick()
    new = pane._backend
    assert new is not old and 'BatchMode=yes' in new.args
    assert 'attach-session' in new.args[-1] and recovery.session in new.args[-1]
    assert '/sample library' not in new.args[-1]
    assert not pane._accepts_process_input()
    pane.send_text('ignored\r')
    QTest.keyClick(pane, Qt.Key.Key_Return)
    new.on_output(sr._READY)
    assert pane._accepts_process_input() and not new.inputs and recovery.isHidden()
    assert 'earlier work' in '\n'.join(pane.screen.display)
    pane.send_text('pwd\r')
    assert new.inputs == [b'pwd\r']
    new.end(b'', 0)
    assert pane._ssh_recovery is None


def test_retry_budget_and_cancellation(pane, monkeypatch):
    # Subtracting fractional monotonic timestamps can round above the
    # exact delay. Check each scheduled deadline against a fixed clock.
    clock = Mock()
    clock.monotonic.return_value = 123.343
    monkeypatch.setattr(sr, 'time', clock)
    recovery = pane._ssh_recovery
    for delay in (2, 5, 10, 20, 30):
        pane._backend.end(b'ssh: connect to host studio port 22: Connection refused')
        assert recovery.timer.isActive()
        assert recovery.deadline == clock.monotonic() + delay
        recovery.deadline = 0
        recovery._tick()
    pane._backend.end()
    assert not recovery.timer.isActive() and recovery.message == 'offline'
    recovery.retry.click()
    assert 'BatchMode=yes' not in pane._backend.args
    pane._backend.end()
    assert recovery.timer.isActive()
    recovery.cancel.click()
    assert pane._ssh_recovery is None and not recovery.timer.isActive()
    recovery._tick()
    assert not pane.is_running()


@pytest.mark.parametrize('message', [
    b'Permission denied (publickey).', b'Host key verification failed.\nConnection reset',
    b'Bad configuration option', b'unknown failure'])
def test_no_automatic_login_on_auth_or_unknown_errors(pane, message):
    recovery = pane._ssh_recovery
    pane._backend.end(message)
    assert recovery.message == 'review' and not recovery.timer.isActive()
    assert not pane.is_running()


def test_missing_tmux_requires_explicit_fallback(pane):
    recovery = pane._ssh_recovery
    pane._backend.end(sr._MISSING, 127)
    assert recovery.message == 'missing' and not recovery.timer.isActive()
    recovery.retry.click()
    assert 'tmux' not in pane._backend.args[-1]
    assert 'cd ' in pane._backend.args[-1]


def test_manual_only_and_close_during_retry(pane):
    recovery = pane._ssh_recovery
    recovery.auto = False
    pane._backend.end()
    assert not recovery.timer.isActive()
    recovery.retry.click()
    recovery.auto = True
    pane._backend.end(b'client_loop: send disconnect: Broken pipe')
    assert recovery.timer.isActive()
    pane.cleanup()
    assert not recovery.timer.isActive() and pane._ssh_recovery is None


def test_new_remote_tab_and_both_splits_own_distinct_sessions(host, monkeypatch):
    from main_window import MainWindow
    window = MainWindow()
    panel = Mock()
    panel._is_mfa_host.return_value = False
    panel.get_cached_password.return_value = None
    monkeypatch.setattr(window, '_ensure_remote_panel', lambda: panel)
    assert sr.save_preferences(host, True, True)
    try:
        window.show()
        window._open_ssh_terminal_tab(host, '/garden')
        index = window.tab_widget.currentIndex()
        first = window.terminal
        assert first._ssh_recovery is not None
        window._split_current_tab()
        window._split_vertical_current_terminal()
        terminals = window.tab_terminals[index]
        assert len(terminals) == 3
        assert len({term._ssh_recovery.session for term in terminals}) == 3
        assert all('studio' in term._backend.args for term in terminals)
        first._backend.end()
        assert all(term.is_running() for term in terminals if term is not first)
        first._ssh_recovery.retry.click()
        assert window.tab_widget.currentIndex() == index and first.is_running()
    finally:
        window._force_closing = True
        window.close()
        window.deleteLater()


def test_inflight_cancel_and_stale_login_marker(pane):
    recovery = pane._ssh_recovery
    token = pane._process_start_token
    pane._backend.end()
    recovery.deadline = 0
    recovery._tick()
    assert recovery.watchdog.isActive()
    recovery._connected(token)
    assert recovery.block_input and recovery.isVisible()
    recovery.cancel.click()
    assert not pane.is_running() and not recovery.watchdog.isActive()
    assert pane._ssh_recovery is None


def test_unconfirmed_login_times_out_and_allows_manual_login(pane):
    recovery = pane._ssh_recovery
    pane._backend.end()
    recovery.deadline = 0
    recovery._tick()
    recovery.watchdog.stop()
    recovery._timed_out()
    assert recovery.message == 'review' and not pane.is_running()
    assert not pane._accepts_process_input()
    recovery.retry.click()
    assert pane.is_running() and pane._accepts_process_input()
    assert 'BatchMode=yes' not in pane._backend.args


def test_lost_tmux_session_does_not_silently_start_new_shell(pane):
    recovery = pane._ssh_recovery
    pane._backend.on_output(sr._READY)
    pane._backend.end()
    recovery.retry.click()
    pane._backend.on_output(sr._READY)
    pane._backend.end(b'no sessions', 1)
    assert recovery.message == 'review' and not recovery.timer.isActive()
    recovery.retry.click()
    assert 'attach-session' in pane._backend.args[-1]
    assert 'new-session' not in pane._backend.args[-1]


def test_previous_diagnostic_does_not_trigger_reconnect_on_remote_exit_255(pane):
    recovery = pane._ssh_recovery
    pane._backend.on_output(sr._READY + b'\r\nprevious job: broken pipe\r\n')
    pane._backend.end(b'$ exit 255\r\nConnection to studio closed.\r\n')
    assert not recovery.timer.isActive()


def test_unrelated_remote_output_cannot_mark_tmux_as_missing(pane):
    recovery = pane._ssh_recovery
    pane._backend.on_output(sr._READY + sr._MISSING + b'\r\n')
    pane._backend.end(b'Connection to studio closed.\r\n', 127)
    assert recovery.message != 'missing'


def test_failed_first_launch_keeps_retry_pane_reserved_and_clears_autofill(host, monkeypatch):
    term = TerminalWidget()
    term.arm_password_autofill('example-only')
    recovery = sr.SSHRecovery(term, host, None, True, False)
    monkeypatch.setattr('terminal_widget.create_backend', Mock(side_effect=OSError('no PTY available')))
    try:
        recovery.launch()
        assert recovery.message == 'review' and not recovery.timer.isActive()
        assert term.has_started()  # Another Remote action must not reuse this pane.
        assert term._pending_ssh_password is None
        monkeypatch.setattr('terminal_widget.create_backend', Backend)
        recovery.retry.click()
        assert term.is_running()
        term._backend.on_output(b'Password:')
        assert not term._backend.inputs
    finally:
        term.cleanup()
        term.deleteLater()


@pytest.mark.parametrize("entry", ["menu", "button", "shortcut"])
def test_new_terminal_from_remote_keeps_project_commands(host, tmp_path, monkeypatch, entry):
    import json
    from main_window import MainWindow
    from recent_commands import remember_local_command
    from terminal_mouse import _FrequentCommandMenu

    project = tmp_path / 'library'
    project.mkdir()
    window = MainWindow()
    panel = Mock()
    panel._is_mfa_host.return_value = False
    panel.get_cached_password.return_value = None
    monkeypatch.setattr(window, '_ensure_remote_panel', lambda: panel)
    try:
        window.show()
        window.working_dir_combo.setCurrentText(str(project))
        window._apply_working_dir()
        config = window._get_local_commands_path()
        config.parent.mkdir(exist_ok=True)
        preset = {'name': 'Catalog', 'commands': ['echo books']}
        config.write_text(json.dumps({'presets': [preset]}))
        window._load_local_commands()
        remember_local_command(str(project), preset['name'], preset['commands'])
        window._open_ssh_terminal_tab(host, '/remote')
        remote = window.terminal
        remote._backend._child_pid = 123
        monkeypatch.setattr('terminal_widget._cwd_via_native', lambda pid: str(tmp_path))
        if entry == 'menu':
            remote.new_terminal_requested.emit()
        elif entry == 'button':
            window.new_tab_btn.click()
        else:
            window.shortcut_actions['new_terminal'].trigger()
        local = window.terminal
        assert local is not remote and local._ssh_recovery is None
        assert window._window_cwd == str(project)
        assert local._working_dir == str(project)
        assert local.local_quick_commands_provider() == [preset]
        quick = QMenu(local)
        local._populate_local_commands_menu(quick)
        assert any('Catalog' in a.text() for a in quick.actions())
        menu = _FrequentCommandMenu(local)
        local._populate_recent_commands(menu)
        assert any('Catalog' in a.text() for a in menu.actions())
        assert remote.is_running()
        # A genuine local shell that changed directory still takes precedence.
        monkeypatch.setattr(local, 'get_cwd', lambda: str(tmp_path))
        window._new_terminal()
        assert window._window_cwd == str(tmp_path)
        assert not window.terminal.local_quick_commands_provider()
        window.tab_widget.setCurrentWidget(local.parentWidget())
        assert window._window_cwd == str(project)
    finally:
        window._force_closing = True
        window.close()
        window.deleteLater()


@pytest.mark.parametrize('reset', [b'', b'\x1b[?25h\x1b[?9001l\x1b[?1004l'])
def test_crlf_transport_diagnostic_followed_by_close_notice(pane, reset):
    recovery = pane._ssh_recovery
    pane._backend.on_output(sr._READY)
    pane._backend.end(b'Connection to studio closed by remote host.\r\r\nConnection to studio closed.\r\r\n' + reset)
    assert recovery.timer.isActive()


@pytest.mark.parametrize('master_present,ready,auto,expected', [
    (True, True, True, 'review'),
    (False, False, True, 'review'),
    (False, True, False, 'offline'),
    (False, True, True, 'retry'),
])
def test_shared_close_requires_lost_master_after_login(
        pane, tmp_path, monkeypatch, master_present, ready, auto, expected):
    recovery = pane._ssh_recovery
    recovery.auto = auto
    path = tmp_path / 'control'
    path.touch()
    monkeypatch.setattr('ssh_control.is_supported', lambda: True)
    monkeypatch.setattr('ssh_control.master_socket_exists', lambda host: path.exists())
    monkeypatch.setattr('ssh_control.control_path_for', lambda host: str(path))
    pane._backend.end(b'unknown failure')
    recovery.retry.click()
    if ready:
        pane._backend.on_output(sr._READY)
    if not master_present:
        path.unlink()
    pane._backend.end(b'\r\n\x1b[0mstudio> Shared connection to studio closed.\r\r\n')
    assert recovery.message == expected
    assert recovery.timer.isActive() == (expected == 'retry')
    if expected == 'retry':
        recovery.retry.click()
        pane._backend.on_output(sr._READY)
        pane._backend.end(b'Shared connection to studio closed.\r\n')
        assert recovery.message == 'review'


def test_shared_exit_does_not_reuse_remote_output_as_diagnostic(pane, tmp_path):
    recovery = pane._ssh_recovery
    path = tmp_path / 'control'
    path.touch()
    from ssh_control import master_exit_marker
    recovery.control_path = str(path)
    recovery.master_exit = master_exit_marker(str(path))
    pane._backend.on_output(sr._READY + b'\r\nlast job: broken pipe\r\n')
    pane._backend.end(b'Shared connection to studio closed.\r\n')
    assert not recovery.timer.isActive()


def test_master_exit_marker_tracks_only_successful_shutdown(host, tmp_path, monkeypatch):
    import ssh_control
    ctl = str(tmp_path / 'control')
    monkeypatch.setattr(ssh_control, 'is_supported', lambda: True)
    monkeypatch.setattr(ssh_control, 'control_path_for', lambda host: ctl)
    marker = ssh_control.master_exit_marker(ctl)
    run = Mock(return_value=Mock(returncode=1))
    monkeypatch.setattr(ssh_control.subprocess, 'run', run)
    assert not ssh_control.master_exit(host)
    assert not marker.is_set()
    assert ssh_control.master_exit_marker(ctl) is marker
    run.return_value.returncode = 0
    assert ssh_control.master_exit(host)
    assert marker.is_set()
    assert not ssh_control.master_exit_marker(ctl).is_set()
