import json
import os
import subprocess
import sys
import time

import pytest
import psutil

import session_host as h
from session_screen import new_screen, restore, snapshot

os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')


def application():
    # QApplication must outlive every window, deferred delete and native popup.
    from PyQt6.QtWidgets import QApplication
    application.instance = QApplication.instance() or QApplication([])
    return application.instance


def wait(check, app=None, timeout=6):
    until = time.monotonic() + timeout
    while time.monotonic() < until:
        if app:
            app.processEvents()
        if check():
            return
        time.sleep(.02)
    assert check()


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setenv('STELLAR_SESSION_HOME', str(tmp_path / 'hosts'))
    yield str(tmp_path)
    for info in h.sessions():
        if not info.get('error') and not info['attached'] and not info['ending']:
            h.request(info['id'], 'end')


def launch(home, ttl=7200):
    b = h.ManagedBackend(title='Orchard', ttl=ttl, tray=False)
    cmd = [sys.executable, '-u', '-c', 'import time;print("ready");input();time.sleep(.4);print("harvest");input()']
    assert b.start(cmd, home, 80, 24), b.start_error
    b.listen()
    return b


def test_live_reattach(home):
    b = launch(home)
    pid = b._child_pid
    sid = b.sid
    try:
        other = h.ManagedBackend(sid=sid)
        assert not other.start([], home, 80, 24)
        with pytest.raises(OSError):
            h.request(sid, 'end')
        assert b.write(b'go\r')
        b.stop(detach=True)
        wait(lambda: 'harvest' in str(h.request(sid, 'preview')))
        old = h.request(sid, 'metrics')
        assert old['rss'] > 0 and not old['attached']
        new = h.request(sid, 'renew', ttl=7200, extend=True)
        assert new['deadline'] == old['deadline'] + 7200
        b = h.ManagedBackend(sid=sid)
        assert b.start([], home, 90, 24)
        assert b._child_pid == pid
        assert h.request(sid, 'status')['deadline'] is None
        assert 'harvest' in str(restore(b.initial, 90, 24)[0].display)
        b.listen()
        assert b.write(b'end\r')
        wait(lambda: not b.is_running)
        wait(lambda: not h.credential(sid).exists())
    finally:
        b.stop()


def test_expiry_only_when_detached(home):
    b = launch(home, ttl=1)
    pid = b._child_pid
    time.sleep(1.2)
    assert b.is_running
    b.stop(detach=True)
    wait(lambda: not h.credential(b.sid).exists())
    assert not psutil.pid_exists(pid)


def test_host_survives_client_crash(home):
    script = """
import os, sys, session_host as h
b = h.ManagedBackend(title='Harvest', tray=False)
assert b.start([sys.executable, '-c', 'input()'], os.getcwd(), 80, 24)
print(b.sid, b._child_pid, flush=True)
os._exit(0)
"""
    sid, pid = subprocess.check_output([sys.executable, '-c', script], text=True).split()
    wait(lambda: not h.request(sid, 'status')['attached'])
    assert h.request(sid, 'status')['pid'] == int(pid)
    h.request(sid, 'end')
    wait(lambda: not h.credential(sid).exists())


def test_two_identical_sessions(home):
    a, b = launch(home), launch(home)
    try:
        assert a.sid != b.sid
        a.stop(detach=True)
        wait(lambda: not h.request(a.sid, 'status')['attached'])
        h.request(a.sid, 'end')
        wait(lambda: not h.credential(a.sid).exists())
        assert b.is_running and b.write(b'still here\r')
    finally:
        b.stop()


@pytest.mark.parametrize('cols', [40, 80, 132])
def test_cell_snapshot(cols):
    s, stream = new_screen(cols, 10)
    stream.feed('orchard\r\n' * 17 + '苹果 🍎\x1b[?1049h\x1b[31mHarvest\x1b[?2004h')
    data = json.loads(json.dumps(snapshot(s)))
    copy, stream = restore(data, cols, 10)
    assert copy.display == s.display and copy._bracketed_paste
    assert copy.buffer[0][0].fg == 'red'
    stream.feed('\x1b[?1049l')
    assert '苹果' in str(copy.display)
    assert len(copy.history.top) == len(s.history.top)


def test_bad_key(home):
    with pytest.raises(ValueError):
        h.request('../no', 'status')


def test_real_window_reconnect(home):
    from main_window import MainWindow
    app = application()
    w = MainWindow()
    w.show()
    app.processEvents()
    command = [sys.executable, '-u', '-c', "print('orchard');input()"]
    t = w.terminal
    t.start_process(command, cwd=home, managed=dict(title='Fruit', tray=False))
    wait(lambda: t.is_running() and 'orchard' in str(t.screen.display), app)
    info = next(item for item in w._collect_windows_snapshot() if item['window_id'] == w._workspace_id)
    sid = t._backend.sid
    assert info['tabs'][0]['live_sessions'] == [sid]
    t.cleanup()
    wait(lambda: not h.request(sid, 'status')['attached'], app)
    dst = MainWindow()
    dst.show()
    dst._restore_tabs_from_snapshot(info['tabs'], 0)
    wait(lambda: dst.terminal.is_running() and 'orchard' in str(dst.terminal.screen.display), app)
    assert dst.terminal._backend.sid == sid
    dst.terminal.stop_process()
    wait(lambda: not h.credential(sid).exists(), app)


def test_explicit_resume_never_uses_last():
    from session_ui import resume_codex
    from unittest.mock import Mock
    win = Mock()
    win.terminal.get_cwd.return_value = '/garden'
    resume_codex(win)
    assert win.terminal.start_process.call_args.kwargs['preset_commands'] == ['codex resume']


def test_upgrade_checks_identity_and_protocol(home):
    from session_update import describe, signature
    from types import SimpleNamespace
    b = launch(home)
    try:
        term = SimpleNamespace(_backend=b)
        plan = [(term, b, 'Apple')], list(h.sessions())
        with pytest.raises(ValueError):
            describe(plan, False, True)
        assert 'Orchard' in str(describe(plan, True, True))
        before = signature(plan)
        assert h.probe([b.sid]) == 0
        assert h.request(b.sid, 'status')['attached']
        plan[1][0]['pid'] += 1
        with pytest.raises(ValueError):
            describe(plan, True, True)
        plan[1][0]['protocol'] = 99
        assert signature(plan) != before
        with pytest.raises(ValueError):
            describe(plan, True, True)
    finally:
        b.stop()


def test_multitab_mixed_split_restore(home):
    from main_window import MainWindow
    from unittest.mock import patch
    import pane_layout
    app = application()
    w = MainWindow()
    w.show()
    app.processEvents()
    with patch.object(w, '_start_split_process'):
        w._split_current_tab()
    first, idle = list(pane_layout.workspace_panes(w.tab_widget.widget(0)))
    w._add_new_tab(tab_cwd=home)
    second = w.terminal
    for index, t in enumerate((first, second)):
        t.start_process([sys.executable, '-u', '-c', f'print("tree-{index}");input()'], cwd=home,
                        managed=dict(title='Orchard', tray=False))
    wait(lambda: all(t.is_running() and not t.is_starting() for t in (first, second)), app)
    ids = [first._backend.sid, second._backend.sid]
    info = next(item for item in w._collect_windows_snapshot() if item['window_id'] == w._workspace_id)
    assert info['tabs'][0]['live_sessions'] == [ids[0], None]
    first.cleanup()
    second.cleanup()
    wait(lambda: all(not h.request(sid, 'status')['attached'] for sid in ids), app)
    dst = MainWindow()
    dst.show()
    dst._restore_tabs_from_snapshot(info['tabs'], 1)
    restored = list(pane_layout.workspace_panes(dst.tab_widget.widget(0))) + [dst.terminal]
    assert len(restored) == 3 and not restored[1].has_started()
    wait(lambda: all(t.is_running() and not t.is_starting() for t in restored[::2]), app)
    assert [t._backend.sid for t in restored[::2]] == ids
    for t in restored[::2]:
        t.stop_process()
    wait(lambda: not list(h.sessions()), app)


def test_many_lines_alt_and_unicode(home):
    b = h.ManagedBackend(title='Pear', tray=False)
    code = """import time
input()
for i in range(11000): print('row',i)
print('梨'+chr(27)+'[?1049h'+'pear', flush=True)
input()
"""
    assert b.start([sys.executable, '-u', '-c', code], home, 80, 24)
    b.listen()
    b.write(b'go\r')
    b.stop(detach=True)
    wait(lambda: 'pear' in str(h.request(b.sid, 'preview')), timeout=12)
    a = h.ManagedBackend(sid=b.sid)
    try:
        assert a.start([], home, 80, 24), a.start_error
        screen, stream = restore(a.initial, 80, 24)
        assert screen._in_alt_screen and 'pear' in str(screen.display)
        assert len(screen.history.top) == 10000
        stream.feed('\x1b[?1049l')
        assert '10999' in str(screen.display)
    finally:
        a.stop()


def test_dormant_manager_does_not_create_host(home):
    from PyQt6.QtWidgets import QDialog, QMenu
    from PyQt6.QtCore import QTimer
    from main_window import MainWindow
    import session_ui
    app = application()
    w = MainWindow()
    menu = QMenu(w)
    session_ui.populate(menu, w)
    assert menu.actions()[0].text() == session_ui.create_text()
    def close():
        for widget in app.topLevelWidgets():
            if isinstance(widget, QDialog):
                widget.reject()
    QTimer.singleShot(350, close)
    session_ui.manager(w)
    assert not h.directory().exists()


def test_recover_after_killed_host(home):
    b = launch(home)
    info = h.request(b.sid, 'status')
    child = psutil.Process(info['pid'])
    try:
        psutil.Process(info['host']).kill()
        wait(lambda: not b.is_running)
        wait(lambda: not list(h.sessions()))
        assert not h.credential(b.sid).exists()
    finally:
        if child.is_running():
            try:
                child.terminate()
            except psutil.NoSuchProcess:
                pass


def test_manager_is_read_only_until_action(home):
    from PyQt6.QtWidgets import QDialog, QTreeWidget
    from PyQt6.QtCore import QTimer
    from main_window import MainWindow
    import session_ui
    app = application()
    win = MainWindow()
    b = launch(home)
    b.stop(detach=True)
    wait(lambda: not h.request(b.sid, 'status')['attached'])
    before = h.request(b.sid, 'status')['deadline']
    seen = []
    def inspect():
        for widget in app.topLevelWidgets():
            if isinstance(widget, QDialog):
                tree = widget.findChild(QTreeWidget)
                if tree and tree.topLevelItemCount():
                    seen.append(tree.topLevelItem(0).text(0))
                widget.reject()
    QTimer.singleShot(700, inspect)
    session_ui.manager(win)
    assert seen and 'Orchard' in seen[0]
    assert h.request(b.sid, 'status')['deadline'] == before


def test_preset_duration_is_manual_and_explicit():
    from session_ui import preset_options
    for bad in [None, False, '0', 999999, -1]:
        assert preset_options({'background_seconds': bad}, 'orchard') is None
    for ok in [0, 1800, 7200, 28800, 86400]:
        assert preset_options({'background_seconds': ok}, 'orchard')['ttl'] == ok


def test_interrupted_handshake_does_not_block_other_clients(home):
    b = launch(home)
    try:
        with h.Client(h.address(b.sid)) as incomplete:
            assert incomplete.poll(2)
            assert h.request(b.sid, 'status')['attached']
        assert h.request(b.sid, 'status')['attached']
        with pytest.raises(h.AuthenticationError):
            h.Client(h.address(b.sid), authkey=b'wrong')
        assert h.request(b.sid, 'status')['attached']
    finally:
        b.stop()


@pytest.mark.parametrize('decision', ['cancel', 'detach', 'end'])
def test_real_window_close_choices(home, decision):
    from main_window import MainWindow
    from PyQt6.QtCore import QTimer
    from PyQt6.QtWidgets import QMessageBox
    app = application()
    w = MainWindow()
    w.show()
    app.processEvents()
    term = w.terminal
    term.start_process([sys.executable, '-u', '-c', 'input()'], cwd=home,
                       managed=dict(title='Valley', tray=False))
    wait(lambda: term.is_running() and not term.is_starting(), app)
    sid = term._backend.sid

    def answer():
        box = app.activeModalWidget()
        if isinstance(box, QMessageBox):
            role = QMessageBox.ButtonRole
            wanted = {'cancel': role.RejectRole, 'detach': role.AcceptRole,
                      'end': role.DestructiveRole}[decision]
            for btn in box.buttons():
                if box.buttonRole(btn) == wanted:
                    btn.click()
                    return
            box.reject()
    QTimer.singleShot(30, answer)
    accepted = w.close()
    if decision == 'cancel':
        assert not accepted and h.request(sid, 'status')['attached']
        term.stop_process()
    elif decision == 'detach':
        assert accepted
        wait(lambda: not h.request(sid, 'status')['attached'], app)
        h.request(sid, 'end')
    else:
        assert accepted
    wait(lambda: not h.credential(sid).exists(), app)


def test_update_cancellation_and_recheck(home, monkeypatch):
    import session_update as update
    b = launch(home)
    b.stop(detach=True)
    wait(lambda: not h.request(b.sid, 'status')['attached'])
    monkeypatch.setattr(update, 'windows', lambda p: [])
    warnings = []
    monkeypatch.setattr(update.QMessageBox, 'warning', lambda *a: warnings.append(a))
    monkeypatch.setattr(update, 'confirm', lambda *a: False)
    assert not update.preflight(None, True, True)
    assert not warnings
    assert not update.preflight(None, False, True)
    assert len(warnings) == 1
    def change(*args):
        h.request(b.sid, 'renew', ttl=1800)
        return True
    monkeypatch.setattr(update, 'confirm', change)
    assert not update.preflight(None, True, True)
    assert len(warnings) == 2
    assert h.request(b.sid, 'status')['ttl'] == 1800


def test_repeated_immediate_reconnect(home):
    b = launch(home)
    sid, pid = b.sid, b._child_pid
    try:
        for _ in range(100):
            b.stop(detach=True)
            wait(lambda: not h.request(sid, 'status')['attached'])
            b = h.ManagedBackend(sid=sid)
            assert b.start([], home, 80, 24), b.start_error
            assert b._child_pid == pid
            b.listen()
    finally:
        b.stop()
