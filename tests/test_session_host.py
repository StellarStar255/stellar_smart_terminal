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


def test_visible_window_survives_caller_collection(home):
    import gc
    import weakref
    from PyQt6 import sip
    from PyQt6.QtCore import QEvent
    from PyQt6.QtTest import QTest
    from main_window import MainWindow

    app = application()
    window = MainWindow()
    window.show()
    app.processEvents()
    key = id(window)
    ref = weakref.ref(window)
    assert MainWindow._visible_windows.get(key) is window
    del window
    # Let the delayed setup callbacks release their own references first.
    QTest.qWait(1600)
    gc.collect()
    window = ref()
    assert window is not None and window.isVisible()
    window.hide()
    assert key not in MainWindow._visible_windows
    window.show()
    assert MainWindow._visible_windows.get(key) is window
    window._force_closing = True
    assert window.close()
    app.sendPostedEvents(None, QEvent.Type.DeferredDelete)
    assert sip.isdeleted(window)
    assert key not in MainWindow._visible_windows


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
        item, = describe(plan, True, True)
        assert item.action == 'reconnect' and 'Orchard' in item.title
        assert item.detail == '#' + b.sid[:6]
        background, = describe(plan, True, False)
        assert background.action == 'background'
        assert background.detail.startswith(item.detail + ' · ')
        assert describe(plan, True, True, quit_all=True)[0].action == 'stop'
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
    info['tabs'][1]['name'] = 'Old title'
    lease = h.request(ids[1], 'status')['lease']
    h.request(ids[1], 'rename', lease=lease, name='New title')
    dst = MainWindow()
    dst.show()
    dst._restore_tabs_from_snapshot(info['tabs'], 1)
    restored = list(pane_layout.workspace_panes(dst.tab_widget.widget(0))) + [dst.terminal]
    assert len(restored) == 3 and not restored[1].has_started()
    wait(lambda: all(t.is_running() and not t.is_starting() for t in restored[::2]), app)
    assert [t._backend.sid for t in restored[::2]] == ids
    assert dst.tab_widget.widget(1)._custom_tab_name == 'New title'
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
    monkeypatch.setattr(update, 'confirm_update', lambda *a: False)
    assert not update.preflight(None, True, True)
    assert not warnings
    assert not update.preflight(None, False, True)
    assert len(warnings) == 1
    def change(*args):
        h.request(b.sid, 'renew', ttl=1800)
        return True
    monkeypatch.setattr(update, 'confirm_update', change)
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


def test_close_policy_allows_upgrade_and_verified_shutdown(home):
    from types import SimpleNamespace
    from session_update import describe, tracked_processes, wait_for_shutdown
    application()
    b = launch(home)
    try:
        assert b.transmit(b'C')
        b.keep = False
        plan = [(SimpleNamespace(_backend=b), b, 'Orchard')], list(h.sessions())
        for quit_all in (False, True):
            assert len(describe(plan, True, True, quit_all=quit_all)) == 1
        tracked = tracked_processes(plan)
        b.stop(detach=True)
        assert wait_for_shutdown(None, tracked, plan[1])
        assert not tracked
        assert list(h.recent_exits())[0]['outcome'] == 'ended'
    finally:
        b.stop()


def test_slow_reader_coalesces_without_losing_lease(monkeypatch):
    from terminal_sequences import TerminalSequenceBuffer
    import queue
    import codecs
    host = h.Host('a' * 32)
    host.decoder = codecs.getincrementaldecoder('utf-8')('replace')
    host.framer = TerminalSequenceBuffer()
    host.screen, host.stream = new_screen(80, 24)
    host.owner = queue.SimpleQueue()
    host.can_sync = host.end_on_loss = True
    monkeypatch.setattr(h, 'LIMIT', 12)
    host.output(b'first')
    host.output(b' second third')
    host.output(b' fourth')
    assert host.resync and host.owner and not host.ending
    packets = []

    class Receiver:
        def send_bytes(self, packet):
            packets.append(packet)
            if len(packets) == 1:
                host.output(b' next')
                host.owner.put(None)

    host.pump(Receiver(), host.owner)
    assert [p[:1] for p in packets] == [b'S', b'O', b'X']
    screen, _ = restore(json.loads(packets[0][9:]), 80, 24)
    assert screen.display[0].startswith('first second third fourth')
    assert int.from_bytes(packets[1][1:9], 'big') == 4
    assert not host.resync and host.pending == 0


def test_resource_reminders_are_sustained_and_reset():
    from session_ui import ResourceAlerts
    alarms = ResourceAlerts()
    row = dict(id='pear', rss=2 * 1024**3, cpu_time=0)
    for t in range(0, 60, 5):
        assert not alarms.check([row], t)
    assert alarms.check([row], 60) == {'pear'}
    assert not alarms.check([row], 65)
    assert not alarms.check([], 70)
    assert alarms.check([dict(id=str(i)) for i in range(8)], 75) == {'count'}
    for t in range(80, 145, 5):
        assert not alarms.check([dict(row, rss=0, cpu_time=t)], t)
    assert alarms.check([dict(row, rss=0, cpu_time=145)], 145) == {'pear'}


def test_project_default_and_history_expiry(home, monkeypatch):
    import app_config
    import session_ui
    config = {}
    monkeypatch.setattr(app_config, 'read_config', lambda: config)
    monkeypatch.setattr(app_config, 'update_config_with', lambda fn: (fn(config), True)[1])
    monkeypatch.setattr(session_ui, 'choose', lambda p, t: 1800)
    session_ui.set_project(None, home, True)
    assert session_ui.project_options(home)['ttl'] == 1800
    assert session_ui.project_options(os.path.join(home, 'other')) is None
    session_ui.set_project(None, home, False)
    assert session_ui.project_options(home) is None
    file = h.credential('b' * 32)
    h.record_exit(file, 'lost')
    assert list(h.recent_exits())[0]['outcome'] == 'lost'
    os.utime(file.with_suffix('.exit'), (1, 1))
    assert not list(h.recent_exits())


def test_codex_exact_id_does_not_replay_or_interpolate(home, monkeypatch):
    from unittest.mock import Mock
    import session_ui
    application()
    win = Mock()
    win.terminal.get_cwd.return_value = home
    sid = '11111111-1111-4111-8111-111111111111'
    with pytest.raises(ValueError):
        session_ui.resume_codex(win, sid + ' && echo bad')
    win._add_new_tab.assert_not_called()
    session_ui.resume_codex(win, sid)
    assert win.terminal.start_process.call_args.kwargs['preset_commands'] == ['codex resume ' + sid]


def test_gui_cell_replacement(home):
    import threading
    from main_window import MainWindow
    app = application()
    win = MainWindow()
    t = win.terminal
    t.start_process([sys.executable, '-c', 'print("green");input()'], cwd=home,
                    managed=dict(title='Leaf', tray=False))
    try:
        wait(lambda: t.is_running() and 'green' in str(t.screen.display), app)
        frame, stream = new_screen(t.term_cols, t.term_rows)
        stream.feed('orchard')
        worker = threading.Thread(target=t._backend.on_frame, args=(snapshot(frame),))
        worker.start()
        wait(lambda: not worker.is_alive(), app)
        assert 'orchard' in str(t.screen.display)
    finally:
        t.stop_process()


def test_one_shot_completion_and_prompt(home):
    import session_ui
    assert session_ui.job_args('plant "two words"') == ['plant', 'two words']
    b = h.ManagedBackend(title='Orchard', tray=False)
    try:
        assert b.start([sys.executable, '-u', '-c', 'print("Continue? [Y/n]");input()'], home, 80, 24)
        b.listen()
        wait(lambda: h.request(b.sid, 'metrics').get('waiting'))
        b.write(b'y\r')
        wait(lambda: list(h.recent_exits()))
        assert list(h.recent_exits())[0]['outcome'] == 'completed'
        assert not list(h.sessions())
    finally:
        b.stop()


@pytest.mark.skipif(os.name == 'nt', reason='bash updater')
def test_launch_failure_rolls_back_isolated_bundle(tmp_path):
    import app_updater
    bundle, new = tmp_path / 'Old.app', tmp_path / 'Next.app'
    bundle.mkdir()
    new.mkdir()
    (bundle / 'original').touch()
    script = app_updater.build_updater_script(99999999, str(bundle), str(new), workdir='')
    # Substitute verification and launch only within this disposable script.
    script = script.replace('/usr/bin/codesign', 'fake_sign')
    setup = ('fake_sign() { echo TeamIdentifier=' + app_updater.MAC_TEAM_ID + '; }\n'
             'xattr() { true; }\nopen() { test -e "$1/original" && touch "$1/reopened"; }\n')
    path = tmp_path / 'run.sh'
    path.write_text(setup + script)
    result = subprocess.run(['bash', str(path)], timeout=8)
    assert result.returncode == 1
    assert (bundle / 'reopened').is_file() and (bundle / 'original').exists()
    assert new.is_dir()


def test_runtime_prune_is_conservative(home):
    root = h.private_dir()
    current, old, unrelated = [root / ('runtime-' + name) for name in ('current', 'old', 'unrelated')]
    for folder in current, old, unrelated:
        folder.mkdir()
        if folder != unrelated:
            marker = folder / '.stellar-runtime'
            marker.touch()
            os.utime(marker, (1, 1))
    key = h.credential('a' * 32)
    key.touch()
    h.prune_runtimes(current)
    assert old.exists()
    key.unlink()
    h.prune_runtimes(current)
    assert not old.exists() and current.exists() and unrelated.exists()


def test_project_menu_tracks_active_tab(home, monkeypatch):
    import session_ui
    from main_window import MainWindow
    from PyQt6.QtWidgets import QMenu
    from pathlib import Path
    application()
    win = MainWindow()
    menu = QMenu(win)
    session_ui.populate(menu, win)
    project = next(action.menu() for action in menu.actions() if action.menu())
    second = Path(home) / 'Garden'
    second.mkdir()
    try:
        for folder in [home, str(second)]:
            monkeypatch.setattr(win.terminal, 'get_cwd', lambda: folder)
            project.aboutToShow.emit()
            assert project.actions()[0].text() == folder
    finally:
        win._force_closing = True
        win.close()
        win.deleteLater()


def test_quit_all_checks_detached_and_attached(home, monkeypatch):
    import session_update as update
    from main_window import MainWindow
    app = application()
    detached = launch(home)
    detached.stop(detach=True)
    wait(lambda: not h.request(detached.sid, 'status')['attached'])
    # Finish the window's initial layout before starting the attached PTY.
    # No Qt events are pumped during the synchronous detached launch above.
    win = MainWindow()
    win.show()
    app.processEvents()
    term = win.terminal
    closed = []
    warnings = []
    monkeypatch.setattr(update, 'windows', lambda _: [win])
    monkeypatch.setattr(update, 'confirm', lambda *a: True)
    monkeypatch.setattr(update.QMessageBox, 'warning', lambda *a: warnings.append(a))
    monkeypatch.setattr(MainWindow, '_write_workspace_snapshot', staticmethod(lambda: None))
    monkeypatch.setattr(win, '_close_all_windows_as_batch', lambda: closed.append(list(h.sessions())))
    try:
        term.start_process([sys.executable, '-c', 'input()'], cwd=home,
                           managed=dict(title='Leaf', tray=False))
        wait(lambda: not term.is_starting(), app)
        assert term.is_running(), getattr(term._backend, 'start_error', 'Backend removed')
        assert h.request(term._backend.sid, 'status')['attached']
        assert not h.request(detached.sid, 'status')['attached']
        update.quit_everything(win)
        assert not warnings
        assert closed == [[]]
        assert not term.is_running()
    finally:
        term.stop_process()
        win._force_closing = True
        win.close()
        win.deleteLater()


@pytest.mark.skipif(os.name == 'nt', reason='bash updater')
@pytest.mark.parametrize('changed', [True, False])
def test_cancelled_linux_update_only_reopens_intact_app(tmp_path, changed):
    import app_updater
    exe = tmp_path / 'app'
    exe.write_text('#!/bin/bash\ntouch "$0.reopened"\n')
    exe.chmod(0o700)
    script = app_updater.build_updater_sh_linux(99999999, str(tmp_path / 'pkg.deb'), str(exe))
    # Stand in for GNU stat and the package manager on every Unix test host.
    setup = ('stat() { cat "$EXE"; }\npkexec() { '
             + ('echo changed >> "$EXE"; ' if changed else '') + 'return 1; }\n')
    path = tmp_path / 'run.sh'
    path.write_text(setup + script)
    result = subprocess.run(['bash', str(path)], timeout=8)
    assert result.returncode == 1
    if changed:
        assert not (tmp_path / 'app.reopened').exists()
    else:
        wait(lambda: (tmp_path / 'app.reopened').exists())


def test_output_burst_real_ipc_resumes_deltas(home, monkeypatch):
    from pathlib import Path
    launcher = Path(home) / 'tiny_queue.py'
    launcher.write_text('import sys\nsys.path.insert(0, ' + repr(str(Path(h.__file__).parent)) +
                        ')\nimport session_host as host\nhost.LIMIT = 128\nhost.run_host(sys.argv[-1])\n')
    monkeypatch.setattr(h, 'runtime', lambda: [sys.executable, str(launcher)])
    b = h.ManagedBackend(title='Orchard', tray=False)
    frames, output = [], []
    # A PTY may split the burst into several recovery frames. Only send
    # the next input after the final row has reached the client.
    def recovered(frame):
        output.clear()
        frames.append(''.join(restore(frame, 80, 24)[0].display).rstrip().encode())

    b.on_frame = recovered
    b.on_output = output.append
    command = [sys.executable, '-u', '-c', 'input();print("g"*2048+"-done");input();print("mint");input()']
    try:
        assert b.start(command, home, 80, 24)
        b.listen()
        assert b.write(b'run\r')
        wait(lambda: frames and b'-done' in frames[-1] + b''.join(output))
        assert b.write(b'next\r')
        wait(lambda: b'mint' in b''.join(output))
        assert h.request(b.sid, 'status')['attached']
    finally:
        b.stop()


def test_duplicate_extension_and_same_policy(home):
    b = launch(home, 28800)
    b.stop(detach=True)
    wait(lambda: not h.request(b.sid, 'status')['attached'])
    info = h.request(b.sid, 'metrics')
    assert info['program'] and info['detached_at']
    start = info['deadline']
    def extend(ts):
        return h.request(b.sid, 'renew', ttl=7200, expected=ts, extend=True, lease=info['lease'])['deadline']
    assert extend(start) == extend(start) == start + 7200
    assert h.request(b.sid, 'renew', ttl=28800)['deadline'] == start + 7200
    assert extend(start + 7200) == start + 14400
    with pytest.raises(OSError):
        extend(start)


def test_session_cap_keeps_existing_attachable(home, monkeypatch):
    import app_config
    monkeypatch.setattr(app_config, 'read_config', lambda: {'session_limit': 1})
    b = launch(home)
    try:
        extra = h.ManagedBackend(tray=False)
        assert not extra.start([], home, 80, 24)
        assert 'limit' in extra.start_error
        b.stop(detach=True)
        wait(lambda: not h.request(b.sid, 'status')['attached'])
        b = h.ManagedBackend(sid=b.sid)
        assert b.start([], home, 80, 24)
    finally:
        b.stop()


def test_reminder_once_per_detached_day():
    from session_ui import ResourceAlerts
    alerts = ResourceAlerts()
    item = dict(lease='fruit', detached_at=10)
    assert not alerts.forgotten([item], 86409)
    assert alerts.forgotten([item], 86410) == [item]
    assert not alerts.forgotten([item], 86411)
    assert alerts.forgotten([item], 172810) == [item]
    assert not alerts.forgotten([], 172811)


def test_manager_filters_batch_and_numeric_sort(home, monkeypatch):
    from PyQt6.QtWidgets import QTreeWidget, QLineEdit, QPushButton, QCheckBox
    from PyQt6.QtCore import QTimer, Qt
    import session_ui as ui
    app = application()
    calls = []
    seen = []
    rows = [dict(id=str(i), lease=str(i), attached=False, title=title, cwd='/garden',
                 deadline=time.time()+1800, started=time.time(), cpu_time=0, rss=rss*1048576)
            for i, (title, rss) in enumerate([('Apple', 12), ('Apricot', 9), ('Pear', 20)])]
    rows.append(dict(id='old', error='ended', outcome='ended', stamp=time.time()))
    monkeypatch.setattr(ui, 'poll', lambda dialog, op, callback, *a, **kw: callback(rows))
    monkeypatch.setattr(ui, 'run_requests', lambda parent, jobs, **kwargs: calls.append(jobs))

    def inspect():
        dialog = app.activeModalWidget()
        tree = dialog.findChild(QTreeWidget)
        tree.sortItems(4, Qt.SortOrder.AscendingOrder)
        seen.append(tree.topLevelItem(1).text(0))
        seen.append(tree.topLevelItem(0).isHidden())
        dialog.findChild(QCheckBox).click()
        seen.append(tree.topLevelItem(0).isHidden())
        tree.selectAll()
        dialog.findChild(QLineEdit).setText('ap')
        for button in dialog.findChildren(QPushButton):
            if button.menu():
                button.menu().aboutToShow.emit()
                for action in button.menu().actions():
                    if '+2 h' in action.text():
                        action.trigger()
        dialog.reject()
    QTimer.singleShot(100, inspect)
    ui.manager(None)
    assert 'Apricot' in seen[0] and seen[1:] == [True, False]
    assert len(calls) == 2
    assert all({sid for sid, _, _ in jobs} == {'0', '1'} for jobs in calls)


def test_recovery_requires_live_local_attach():
    from session_update import recovery_issues
    expected = {'a': True, 'b': False}
    rows = [dict(id='a', attached=True), dict(id='b', attached=False)]
    assert not recovery_issues(expected, rows, {'a'})
    assert len(recovery_issues(expected, rows, set())) == 1
    assert len(recovery_issues(expected, [dict(id='a', error='gone')], {'a'})) == 2


@pytest.mark.skipif(sys.platform != 'darwin', reason='macOS app bundle')
@pytest.mark.parametrize('signal', ['crash', 'ready', 'incomplete'])
def test_startup_handshake_rollback(tmp_path, signal):
    import app_updater
    bundle, new = tmp_path / 'Prior.app', tmp_path / 'Candidate.app'
    bundle.mkdir()
    (bundle / 'original').touch()
    exe = new / 'Contents/MacOS/StellarSmartTerminal'
    exe.parent.mkdir(parents=True)
    exe.write_text('#!/bin/bash\n' + ('exit 2\n' if signal == 'crash' else
                   f'touch "$STELLAR_UPDATE_CHECK/{signal}"\nsleep 2\n'))
    exe.chmod(0o700)
    script = app_updater.build_updater_script(99999999, str(bundle), str(new), workdir='', health=True)
    setup = ('fake_sign() { echo TeamIdentifier=' + app_updater.MAC_TEAM_ID + '; }\n'
             'xattr() { true; }\nopen() { test -e "$1/original" && touch "$1/reopened"; }\n')
    path = tmp_path / 'run.sh'
    path.write_text(setup + script.replace('/usr/bin/codesign', 'fake_sign'))
    result = subprocess.run(['bash', str(path)], timeout=8)
    assert result.returncode == (0 if signal == 'ready' else 1)
    assert (bundle / 'reopened').exists() == (signal == 'crash')
    assert bool(list(tmp_path.glob('Prior.app.updating.*'))) == (signal == 'incomplete')


def test_confirmed_end_rejects_later_renewal(home):
    b = launch(home)
    b.stop(detach=True)
    wait(lambda: not h.request(b.sid, 'status')['attached'])
    before = h.request(b.sid, 'metrics')
    after = h.request(b.sid, 'renew', extend=True, ttl=7200, expected=before['deadline'])
    with pytest.raises(OSError, match='changed'):
        h.request(b.sid, 'end', expected=before['deadline'], lease=before['lease'])
    assert not h.request(b.sid, 'status')['ending']
    assert h.request(b.sid, 'end', expected=after['deadline'], lease=before['lease'])['ending']


def test_guard_rejects_changed_process_tree_and_policy(home):
    b = launch(home, 0)
    b.stop(detach=True)
    wait(lambda: not h.request(b.sid, 'status')['attached'])
    original = h.end_args(h.request(b.sid, 'metrics'))
    with pytest.raises(OSError, match='changed'):
        h.request(b.sid, 'end', **dict(original, jobs=[]))
    h.request(b.sid, 'renew', ttl=1800)
    h.request(b.sid, 'renew', ttl=0)
    with pytest.raises(OSError, match='changed'):
        h.request(b.sid, 'end', **original)
    assert not h.request(b.sid, 'status')['ending']


def test_bulk_protection(home):
    import session_ui as ui
    from PyQt6.QtWidgets import QListWidget
    from PyQt6.QtCore import QTimer
    app = application()
    rows = [dict(id=str(n), title='Rain', deadline=None, **flags) for n, flags in enumerate(
            [{'shell_only': True, 'last_output': 1}, {'shell_only': True, 'prompt': True, 'last_output': 1},
             {'shell_only': True, 'prompt': True, 'last_output': 1, 'waiting': True}, {'program': 'ssh'}])]
    observed = []

    def check():
        box = app.activeModalWidget()
        view = box.findChild(QListWidget)
        observed.extend(view.item(i).checkState().value for i in range(view.count()))
        box.findChild(ui.QPushButton).click()
        box.accept()
    QTimer.singleShot(50, check)
    assert ui.choose_end_targets(None, rows, 'Orchard') == [rows[1]]
    assert observed == [0, 0, 0, 0]


def test_threshold_and_input_reminders():
    from session_ui import memory_limit, ResourceAlerts
    alerts = ResourceAlerts()
    assert memory_limit({'session_memory_mib': True}) == memory_limit({}) == 0
    rows = [dict(id=sid, rss=512 * 1048576, waiting=True) for sid in ('lime', 'apple')]
    assert not alerts.memory_crossed(rows, 0)
    assert alerts.memory_crossed(rows, 1024)
    assert not alerts.memory_crossed(rows, 1024)
    assert not alerts.memory_crossed(rows[:1], 1024)
    assert alerts.memory_crossed(rows, 1024)
    for now in range(0, 900, 10):
        assert not alerts.waiting_too_long(rows, now)
    assert alerts.waiting_too_long(rows, 900) == rows
    assert not alerts.waiting_too_long(rows, 910)
    assert not alerts.waiting_too_long([], 920)
    assert not alerts.waiting_too_long(rows, 2000)


def test_disconnected_job_exits_without_waiting_for_expiry(home):
    b = h.ManagedBackend(title='Harvest', ttl=0, tray=False)
    assert b.start([sys.executable, '-c', 'import time;time.sleep(.7)'], home, 80, 24)
    b.listen()
    b.stop(detach=True)
    wait(lambda: not h.request(b.sid, 'status')['attached'])
    wait(lambda: any(r['id'] == b.sid and r['outcome'] == 'completed' for r in h.recent_exits()))
    # run_host writes the exit record before unlinking both session files.
    key = h.credential(b.sid)
    wait(lambda: not key.exists() and not key.with_suffix('.owner').exists())


@pytest.mark.skipif(sys.platform != 'darwin', reason='macOS bundles')
def test_backup_candidates_ignore_unrelated_links_and_active_updater(tmp_path):
    import plistlib
    import session_update
    bundle = tmp_path / 'Example.app'
    def create(path, identity='example.orchard'):
        info = path / 'Contents/Info.plist'
        info.parent.mkdir(parents=True)
        info.write_bytes(plistlib.dumps(dict(CFBundleIdentifier=identity, CFBundleExecutable='StellarSmartTerminal')))
        return path
    create(bundle)
    keep = create(tmp_path / 'Example.app.updating.99999999')
    create(tmp_path / 'Example.app.updating.99999998', 'example.other')
    create(tmp_path / f'Example.app.updating.{os.getpid()}')
    (tmp_path / 'Example.app.updating.99999997').symlink_to(keep)
    assert session_update.backup_candidates(bundle) == [(keep, '?')]


def test_retry_targets_only_failed_session(home, monkeypatch):
    import session_ui as ui
    from PyQt6.QtWidgets import QWidget
    app = application()
    win = QWidget()
    calls = []
    monkeypatch.setattr(ui, 'attach_group', lambda w, rows, skipped: calls.append(([i['id'] for i in rows], skipped)))
    b = launch(home)
    b.stop(detach=True)
    wait(lambda: not h.request(b.sid, 'status')['attached'])
    ui.retry_attach(win, [b.sid, 'f' * 32])
    wait(lambda: calls, app)
    assert calls == [([b.sid], 1)]


def test_manager_quick_filters_and_saved_view(home, monkeypatch):
    import app_config
    import session_ui as ui
    from PyQt6.QtWidgets import QTreeWidget, QComboBox
    from PyQt6.QtCore import QTimer, Qt
    app = application()
    config = {}
    monkeypatch.setattr(app_config, 'read_config', lambda: config)
    monkeypatch.setattr(app_config, 'update_config', lambda patch: config.update(patch) or True)
    checks = []
    now = time.time()

    def populate(dialog, op, callback, *args, **kwargs):
        callback([dict(id=str(n), lease=str(n), attached=False, title=name, cwd='/fruit',
                       deadline=now + (60 if n == 0 else 7200), started=now, waiting=n == 1,
                       rss=3 * 1024 ** 3 if n == 2 else 1024)
                  for n, name in enumerate(['Orange', 'Pear', 'Grape'])])

    def inspect():
        dialog = app.activeModalWidget()
        tree = dialog.findChild(QTreeWidget)
        combo = dialog.findChild(QComboBox)
        if not checks:
            for mode in (1, 2, 3):
                combo.setCurrentIndex(mode)
                checks.append([tree.topLevelItem(i).text(0).split()[0] for i in range(3)
                               if not tree.topLevelItem(i).isHidden()])
            tree.setColumnWidth(0, 213)
            tree.sortItems(4, Qt.SortOrder.DescendingOrder)
        else:
            checks.append((tree.columnWidth(0), tree.sortColumn(), tree.header().sortIndicatorOrder()))
        dialog.reject()
    monkeypatch.setattr(ui, 'poll', populate)
    for _ in range(2):
        QTimer.singleShot(60, inspect)
        ui.manager(None)
    assert checks == [['Orange'], ['Pear'], ['Grape'], (213, 4, Qt.SortOrder.DescendingOrder)]


def test_retry_skips_successful_extensions(home, monkeypatch):
    import session_ui as ui
    app = application()
    counts = []
    attempts = []
    def request(sid, op, **args):
        attempts.append(sid)
        if sid == 'pear' and attempts.count(sid) == 1:
            raise OSError('Offline')
        return {}
    def result(parent, count, errors, skipped, retry):
        counts.append((count, len(errors), skipped))
        if errors:
            retry()
    monkeypatch.setattr(ui, 'batch_result', result)
    monkeypatch.setattr(h, 'request', request)
    ui.extend_many(None, [dict(id='apple', deadline=1), dict(id='pear', deadline=2), dict(id='lime', deadline=None)])
    wait(lambda: len(counts) == 2, app)
    assert counts == [(1, 1, 1), (1, 0, 0)]
    assert attempts == ['apple', 'pear', 'pear']


def test_recovery_distinguishes_exit_from_host_loss():
    from session_ui import state
    from session_update import recovery_issues
    exit_row = dict(id='lemon', error='completed', outcome='completed')
    issues = recovery_issues({'lemon': True, 'pear': True}, [exit_row], set())
    assert issues[0] == '#lemon ' + state(exit_row)
    assert state(exit_row) not in issues[1]


@pytest.mark.skipif(os.name == 'nt', reason='bash builtin')
@pytest.mark.parametrize('suffix', [':', '>', '$'])
def test_quiet_shell_read_is_not_prompt(home, suffix):
    b = h.ManagedBackend(title='Garden', tray=False)
    try:
        assert b.start(['/bin/bash', '--noprofile', '--norc', '-c',
                        f'printf "Enter batch name{suffix} "; read name'], home, 80, 24)
        b.listen()
        wait(lambda: 'batch' in str(h.request(b.sid, 'preview')))
        b.stop(detach=True)
        wait(lambda: not h.request(b.sid, 'status')['attached'])
        row = h.request(b.sid, 'metrics')
        assert row['shell_only'] and not row['prompt']
        args = h.end_args(row)
        with pytest.raises(OSError, match='changed'):
            h.request(b.sid, 'end', **dict(args, shell_output=0))
    finally:
        b.stop()


def test_task_events_and_exit_once(home):
    from session_ui import TaskAlerts
    h.private_dir()
    alerts = TaskAlerts()
    sid = 'a' * 32

    def events(**kw):
        return list(alerts.events([dict(id=sid, lease='orchard', notifications=True, **kw)]))

    assert not events(working=True)
    assert events(worked=True)[0][0] == sid
    assert not events(worked=True)
    assert events(waiting=True)
    assert not events(waiting=True)
    assert not events(jobs=[10, 11])
    assert events(prompt=True, shell_only=True)
    assert not events(prompt=True, shell_only=True)
    h.record_exit(h.credential(sid), 'failed', notify=True)
    assert list(alerts.events(h.recent_exits()))[0][0] == sid
    assert not list(alerts.events(h.recent_exits()))


def test_task_mute_requires_current_lease(home):
    b = launch(home)
    b.stop(detach=True)
    wait(lambda: not h.request(b.sid, 'status')['attached'])
    row = h.request(b.sid, 'metrics')
    assert row['notifications']
    with pytest.raises(OSError):
        h.request(b.sid, 'notifications', lease='stale', enabled=False)
    h.request(b.sid, 'notifications', lease=row['lease'], enabled=False)
    assert not h.request(b.sid, 'metrics')['notifications']


def test_recovery_report_omits_titles_and_paths(tmp_path, monkeypatch):
    home = str(tmp_path)
    import app_config
    import session_update as update
    from PyQt6.QtWidgets import QWidget
    from unittest.mock import Mock
    app = application()
    win = QWidget()
    win.statusbar = Mock()
    sid = 'beeabc' + 'd' * 26
    win._update_recovery = {'recovery': {sid: False}}
    monkeypatch.setattr(update, 'windows', lambda _: [])
    monkeypatch.setattr(h, 'sessions', lambda: [dict(id=sid, attached=False, title='Orchard', cwd=home)])
    cfg = {}
    monkeypatch.setattr(app_config, 'update_config', lambda patch: cfg.update(patch) or True)
    update.check_recovery(win, '', False)
    wait(lambda: 'last_update_report' in cfg, app)
    text = cfg['last_update_report']
    assert '1/1' in text and '#beeabc' in text
    assert 'Orchard' not in text and home not in text and sid not in text
    win.deleteLater()


@pytest.mark.parametrize('change', [dict(notifications=False), dict(lease='new', waiting=False), dict(waiting=False)])
def test_tray_notifications_route_and_mute(home, monkeypatch, change):
    from unittest.mock import Mock
    import session_ui as ui
    application()
    app = Mock()
    app.activeModalWidget.return_value = None
    tray = Mock()
    spawn = Mock()
    poll = Mock()
    monkeypatch.setattr(ui, 'QApplication', lambda _: app)
    monkeypatch.setattr(ui, 'poll', poll)
    monkeypatch.setattr('PyQt6.QtWidgets.QSystemTrayIcon', tray)
    monkeypatch.setattr('i18n.set_language', lambda _: None)
    monkeypatch.setattr(h, 'spawn', spawn)
    ui.tray()
    update = poll.call_args.args[2]
    icon = tray.return_value
    clicked = icon.messageClicked.connect.call_args.args[0]
    first = dict(id='a' * 32, lease='a', detached_at=time.time(), deadline=None, ttl=0, notifications=True, waiting=True)
    second = dict(first, id='b' * 32, lease='b')
    update([first, second])
    icon.showMessage.assert_called_once()
    clicked()
    assert spawn.call_args.args[0][-2:] == ['--sessions-open', first['id'] + '@' + str(first['detached_at'])]
    clock = time.monotonic()
    monkeypatch.setattr(ui, 'time', Mock(time=time.time, monotonic=lambda: clock + 15))
    update([dict(first, lease='replaced', waiting=False), dict(second, **change)])
    icon.showMessage.assert_called_once()
    clicked()
    assert spawn.call_args.args[0][-2:] == ['--sessions-open', '']
    update([])
    app.quit.assert_called_once()


@pytest.mark.parametrize('shell, flags, script', [
    ('bash', ['-il'], ['-lc', 'read batch']),
    ('zsh', ['-l'], ['orchard.sh']),
    ('fish', ['--interactive'], ['-c', 'read batch']),
    ('cmd.exe', ['/D'], ['/K', 'orchard.cmd']),
    ('pwsh.exe', ['-NoLogo'], ['-Command', 'Read-Host']),
    ('powershell.exe', ['-NoProfile'], ['-File', 'orchard.ps1']),
])
def test_shell_idle_command_scope(shell, flags, script):
    assert h.interactive_shell_args([shell, *flags])
    assert not h.interactive_shell_args([shell, *script])


@pytest.mark.skipif(os.name == 'nt', reason='bash prompt')
def test_interactive_shell_prompt_still_recognized(home, monkeypatch):
    monkeypatch.setenv('PS1', 'Garden$ ')
    b = h.ManagedBackend(title='Garden', tray=False)
    try:
        assert b.start(['/bin/bash', '--noprofile', '--norc', '-i'], home, 80, 24)
        b.listen()
        wait(lambda: 'Garden$' in str(h.request(b.sid, 'preview')))
        b.stop(detach=True)
        wait(lambda: not h.request(b.sid, 'status')['attached'])
        assert h.request(b.sid, 'metrics')['prompt']
    finally:
        b.stop()


def test_notification_delivery_rechecks_detachment(home, monkeypatch):
    import session_ui as ui
    sid = 'c' * 32
    live = dict(id=sid, lease='new', detached_at=120.5)
    attached, reviewed = [], []
    monkeypatch.setattr(h, 'request', lambda key, op: live if key == sid else None)
    monkeypatch.setattr(ui, 'locate', lambda _, row: attached.append(row))
    monkeypatch.setattr(ui, 'manager', lambda _, key: reviewed.append(key))
    ui.open_requested(None, sid + '@119.0')
    assert not attached and reviewed == [sid]
    ui.open_requested(None, sid + '@120.5')
    assert attached == [live]


def _start_chevron_visible(arrow):
    # Ignore changes to the hover and pressed backgrounds.
    image = arrow.grab().toImage()
    x, y = image.width() // 2, image.height() // 2
    return any(image.pixel(i, y) != image.pixel(2, y) for i in range(x // 2, x + x // 2))


@pytest.fixture
def move_pointer():
    from PyQt6.QtGui import QCursor
    from PyQt6.QtTest import QTest

    app = application()
    native = app.platformName() != 'offscreen'
    original = QCursor.pos()

    def move(widget, point):
        # Keep the native pointer and Qt's synthetic mouse events in sync.
        if native:
            QCursor.setPos(widget.mapToGlobal(point))
            QTest.qWait(30)
        window = widget.window()
        QTest.mouseMove(window.windowHandle(), widget.mapTo(window, point), 1)
        app.processEvents()

    try:
        yield move
    finally:
        if native:
            QCursor.setPos(original)


def test_start_dropdown_and_manager_entries(home, monkeypatch, move_pointer):
    from PyQt6.QtWidgets import QStyle, QStyleOptionButton
    from PyQt6.QtTest import QTest
    from PyQt6.QtCore import Qt, QTimer
    from main_window import MainWindow
    import main_window
    import session_ui as ui
    app = application()
    win = MainWindow()
    win.resize(1250, 730)
    win.show()
    win.raise_()
    win.activateWindow()
    QTest.qWait(120)
    calls = []
    opened = []
    monkeypatch.setattr(ui, 'manager', lambda w: opened.append(w))
    monkeypatch.setattr(main_window, 'confirm_preset_run', lambda *_: True)
    monkeypatch.setattr(win.terminal, 'start_process', lambda *a, **kw: calls.append(kw))
    monkeypatch.setattr(ui, 'choose', lambda *_: 7200)
    win.presets = [dict(name='Garden', commands=['sh'], background_seconds=1800)]
    win.preset_combo.setCurrentIndex(0)
    try:
        for pinned in (True, False, True):
            win.pin_row2_checkbox.setChecked(pinned)
            QTest.qWait(60)
            assert win.start_options.isVisible()
            assert win.start_btn.height() == win.start_options.height()
            assert win.start_btn.geometry().right() + 1 == win.start_options.geometry().left()
            assert win.start_options.width() == 16
            opt = QStyleOptionButton()
            win.start_btn.initStyleOption(opt)
            contents = win.start_btn.style().subElementRect(
                QStyle.SubElement.SE_PushButtonContents, opt, win.start_btn)
            assert abs(contents.center().x() - win.start_group.rect().center().x()) <= 1
        # Earlier window tests share QApplication. Target this window directly
        # and let the shared sampler finish switching to the empty test home.
        wait(lambda: not app._session_usage.rows, app, timeout=8)

        def hover(button):
            move_pointer(button, button.rect().center())
            QTest.qWait(50)

        def seam_colors():
            image = win.start_group.grab().toImage()
            scale = image.devicePixelRatio()
            return tuple(image.pixel(round((win.start_options.x() + dx) * scale),
                                     image.height() // 2) for dx in (-2, 2))

        geometry = win.start_group.geometry()
        hover(win.manage_preset_btn)
        idle = win.start_options.grab().toImage()
        assert not _start_chevron_visible(win.start_options)
        hover(win.start_btn)
        assert not _start_chevron_visible(win.start_options)
        assert win.start_options.grab().toImage() != idle
        left, right = seam_colors()
        assert left == right
        hover(win.start_options)
        assert win.start_group.underMouse()
        assert _start_chevron_visible(win.start_options)
        left, right = seam_colors()
        assert left != right
        hover(win.start_btn)
        assert not _start_chevron_visible(win.start_options)
        hover(win.manage_preset_btn)
        assert win.start_options.grab().toImage() == idle
        assert win.start_group.geometry() == geometry
        assert not win.background_btn.isVisible()
        QTest.mouseClick(win.session_status, Qt.MouseButton.LeftButton)
        assert opened == [win]
        QTest.mouseClick(win.start_btn, Qt.MouseButton.LeftButton)
        assert calls[-1]['managed']['ttl'] == 1800
        menu = win.start_options.menu()
        for action in (win.ordinary_action, win.persistent_action):
            assert menu.actionGeometry(action).height() >= menu.fontMetrics().height() + 10
        seen = []

        def pick():
            pos = menu.actionGeometry(win.ordinary_action).center()
            move_pointer(menu, pos)
            QTest.qWait(50)
            seen.append(menu.isVisible() and _start_chevron_visible(win.start_options))
            QTest.mouseClick(menu, Qt.MouseButton.LeftButton, pos=pos)
            menu.close()

        QTimer.singleShot(100, pick)
        QTest.mouseClick(win.start_options, Qt.MouseButton.LeftButton)
        # A busy event loop can return from qWait before dispatching pick.
        wait(lambda: bool(seen), app, timeout=3)
        assert seen == [True] and len(calls) == 2 and 'managed' not in calls[-1]
        hover(win.manage_preset_btn)
        assert win.start_options.grab().toImage() == idle
        win.persistent_action.trigger()
        assert calls[-1]['managed']['ttl'] == 7200
        monkeypatch.setattr(ui, 'choose', lambda *_: None)
        win.persistent_action.trigger()
        assert len(calls) == 3 and win.presets[0]['background_seconds'] == 1800
    finally:
        win.hide()
        win.deleteLater()
        app.processEvents()


def test_shared_background_indicator_and_attach(home):
    from main_window import MainWindow
    import session_ui as ui
    app = application()
    first, second = MainWindow(), MainWindow()
    first.show()
    second.show()
    b = launch(home)
    try:
        b.stop(detach=True)
        wait(lambda: first._session_summary[0] == second._session_summary[0] == 1, app, timeout=9)
        assert 'MiB' in first.session_status.text()
        assert first.background_btn.isVisible() and second.background_btn.isVisible()
        assert first.background_btn.text() == second.background_btn.text()
        wait(lambda: '%' in second.session_status.text(), app, timeout=8)
        from PyQt6.QtTest import QTest
        from PyQt6.QtCore import Qt
        first.raise_()
        first.activateWindow()
        QTest.mouseClick(first.background_btn, Qt.MouseButton.LeftButton)
        menu = app.activePopupWidget()
        assert menu and len(menu.actions()) == 3
        action = menu.actions()[0]
        assert home in action.toolTip() and '%' in action.toolTip()
        QTest.mouseClick(menu, Qt.MouseButton.LeftButton, pos=menu.actionGeometry(action).center())
        wait(lambda: getattr(first.terminal._backend, 'sid', None) == b.sid, app)
        idx = first.tab_widget.currentIndex()
        wait(lambda: not first.tab_widget.tabIcon(idx).isNull(), app)
        assert first.tab_widget.tabToolTip(idx)
        wait(lambda: first._session_summary[0] == second._session_summary[0] == 0, app, timeout=8)
        assert not first.background_btn.isVisible() and not second.background_btn.isVisible()
        assert 'MiB' not in second.session_status.text()
        term = first.terminal
        first._add_new_tab(tab_name='Garden')
        moved = second._adopt_tab_from(first, idx)
        assert moved >= 0 and term in second.tab_terminals[moved]
        assert not second.tab_widget.tabIcon(moved).isNull()
        assert ui.tab_hint([term]) in second.tab_widget.tabToolTip(moved)
        ui.end_on_close(second, term, term._backend)
        assert second.tab_widget.tabIcon(moved).isNull()
    finally:
        first.terminal.stop_process()
        second.terminal.stop_process()
        for win in (first, second):
            win.hide()
            win.deleteLater()
        app.processEvents()


def test_background_usage_excludes_attached_and_expired(monkeypatch):
    import session_ui as ui
    sample = ui.SessionUsage().sample
    clock = iter([2, 4, 5, 7, 8, 9])
    monkeypatch.setattr(ui, 'time', type('Clock', (), {'monotonic': lambda: next(clock), 'time': lambda: 100}))
    task = dict(id='garden', lease='first', cpu_time=2, rss=5 * 1048576)
    others = [dict(task, attached=True), dict(task, ending=True)]
    assert sample([task, *others]) == (1, '   CPU — · 5 MiB', False, False)
    assert sample([dict(task, cpu_time=3), *others]) == (1, '   CPU 50% · 5 MiB', False, False)
    assert sample([dict(task, lease='second'), dict(error='offline')]) == (1, '   CPU — · 5 MiB', True, False)
    assert sample(others) == (0, '', False, False)
    assert sample([dict(task, deadline=400)])[-1]
    assert not sample([dict(task, deadline=401), dict(task, attached=True, deadline=110)])[-1]


def test_quick_background_snapshot_and_stale_targets(home, monkeypatch):
    import session_ui as ui
    from main_window import MainWindow
    app = application()
    win = MainWindow()
    now = time.time()
    rows = [dict(id=f'{i:06d}', title='Atlas', program='Survey & Map', cwd=home,
                 detached_at=now-i, started=now-4200, deadline=now+120 if not i else None,
                 lease='original', rss=1048576, cpu_time=0) for i in range(10)]
    usage = ui.SessionUsage()
    usage.sample(rows[::-1])
    menu = ui.background_menu(win, usage.rows)
    calls = []
    monkeypatch.setattr(ui, 'read_sessions', lambda parent, ids, callback: callback(
        [row for row in rows if row['id'] in ids]))
    monkeypatch.setattr(ui, 'attach_group', lambda parent, targets, skipped: calls.append((targets, skipped)))
    monkeypatch.setattr(ui, 'manager', lambda parent: calls.append(parent))
    try:
        actions = menu.actions()
        assert len(actions) == 11 and actions[8].isSeparator()
        assert '#000000' in actions[0].text() and '&&' in actions[0].text()
        assert '1h 10m' in actions[1].text()
        assert '1 MiB' in actions[1].toolTip()
        assert actions[0].icon().cacheKey() != actions[1].icon().cacheKey()
        assert '(10)' in actions[-1].text()
        rows[0]['lease'] = 'replacement'
        rows[1]['attached'] = True
        rows[2]['ending'] = True
        rows.pop(3)
        rows.append(dict(rows[-1], id='extra'))
        usage.sample(rows)
        assert menu.actions() == actions
        for action in actions[:4]:
            action.trigger()
        assert not calls and win.statusbar.currentMessage()
        actions[4].trigger()
        assert calls.pop() == ([rows[3]], 0)
        actions[-2].trigger()
        assert calls.pop() == (rows[3:-1], 4)
        actions[-1].trigger()
        assert calls == [win]
    finally:
        win.deleteLater()
        app.processEvents()


def test_quick_background_cancel_and_attach_all(home):
    from PyQt6.QtTest import QTest
    from PyQt6.QtCore import Qt
    from main_window import MainWindow
    app = application()
    win = MainWindow()
    win.show()
    win.raise_()
    win.activateWindow()
    ids = set()
    try:
        for _ in range(2):
            backend = launch(home)
            ids.add(backend.sid)
            backend.stop(detach=True)
        wait(lambda: {r['id'] for r in app._session_usage.rows} == ids, app, timeout=10)
        count = win.tab_widget.count()
        QTest.mouseClick(win.background_btn, Qt.MouseButton.LeftButton)
        menu = app.activePopupWidget()
        QTest.keyClick(menu, Qt.Key.Key_Escape)
        QTest.qWait(100)
        assert app.activePopupWidget() is None and win.tab_widget.count() == count
        QTest.mouseClick(win.background_btn, Qt.MouseButton.LeftButton)
        menu = app.activePopupWidget()
        pos = menu.actionGeometry(menu.actions()[-2]).center()
        QTest.mouseClick(menu, Qt.MouseButton.LeftButton, pos=pos)
        wait(lambda: all(h.request(sid, 'status')['attached'] for sid in ids), app, timeout=10)
        assert win.tab_widget.count() == count + 2
        wait(lambda: win._session_summary[0] == 0, app, timeout=8)
    finally:
        for panes in win.tab_terminals.values():
            for term in panes:
                term.stop_process()
        win.hide()
        win.deleteLater()
        app.processEvents()


def test_start_chevron_boundary_and_menu_cancel(home, move_pointer):
    from PyQt6.QtCore import QPoint, Qt, QTimer
    from PyQt6.QtTest import QTest
    from main_window import MainWindow
    from themes import THEMES

    app = application()
    win = MainWindow()
    win.resize(1250, 730)
    win.show()
    win.raise_()
    win.activateWindow()
    arrow = win.start_options
    menu = arrow.menu()
    triggered = []
    menu.triggered.connect(triggered.append)
    opened = []

    def cancel():
        opened.append(menu.isVisible())
        QTest.keyClick(menu, Qt.Key.Key_Escape)

    def move(x):
        move_pointer(arrow, QPoint(x, arrow.height() // 2))

    try:
        QTest.qWait(100)
        # Keep the target on the virtual screen even at high device pixel ratios.
        if app.platformName() == "offscreen":
            win.move(100 - arrow.mapTo(win, QPoint()).x(), 10)
            app.processEvents()
        for theme in THEMES:
            win._apply_theme(theme)
            QTest.qWait(40)
            geometry = win.start_group.geometry()
            for x in (-1, 0, 15, 16, 15, 0, -1):
                move(x)
                assert _start_chevron_visible(arrow) == (0 <= x < 16), (theme, x)
                assert win.start_group.geometry() == geometry
            move(8)
            QTimer.singleShot(50, cancel)
            QTest.mouseClick(arrow, Qt.MouseButton.LeftButton)
            wait(lambda: opened and not menu.isVisible(), app, timeout=2)
            assert opened.pop()
            move(-1)
            assert not _start_chevron_visible(arrow)
            # A dismissed popup can leave the old hover flag on the arrow
            # even though the main button received the pointer.
            arrow.setAttribute(Qt.WidgetAttribute.WA_UnderMouse, True)
            try:
                assert not _start_chevron_visible(arrow)
            finally:
                arrow.setAttribute(Qt.WidgetAttribute.WA_UnderMouse, False)
            move(0)
            assert _start_chevron_visible(arrow)
            move(-1)
            assert not _start_chevron_visible(arrow)
            assert not triggered
    finally:
        win.hide()
        win.deleteLater()
        app.processEvents()


def test_background_toolbar_visibility_and_layout(home):
    from PyQt6.QtTest import QTest
    from main_window import MainWindow
    import session_ui as ui
    app = application()
    win = MainWindow()
    win.resize(1500, 790)
    win.show()
    button = win.background_btn
    search = win.command_palette

    def update(count, expiring=False, unknown=False):
        ui.show_session_summary(win, count, '', unknown, expiring)
        QTest.qWait(100)
        assert win._background_action.isVisible() == bool(count or unknown)
        assert bool(button.property('expiring')) == expiring

    try:
        QTest.qWait(220)
        wait(lambda: not app._session_usage.rows, app, timeout=8)
        win.pin_row2_checkbox.setChecked(True)
        update(0)
        assert button.isHidden()
        start = win.start_group.geometry()
        before = search.geometry()
        update(1)
        assert button.isVisible() and not button.visibleRegion().isEmpty()
        assert start == win.start_group.geometry()
        assert not button.geometry().intersects(search.geometry())
        if before.width() >= search.minimumSizeHint().width() + button.width() + 5:
            assert before.right() == search.geometry().right()
            assert before.y() == search.y()
        regular = button.grab().toImage()
        update(1, expiring=True)
        assert button.grab().toImage() != regular
        update(1)
        assert button.grab().toImage() == regular
        update(0)
        assert button.isHidden() and search.geometry() == before
        win.resize(900, 720)
        for pinned in (False, True, False, True):
            win.pin_row2_checkbox.setChecked(pinned)
            QTest.qWait(140)
            assert button.isHidden()
            if not pinned:
                win.main_toolbar._expand()
            update(0, unknown=True)
            assert '?' in button.text() and button.isVisible()
            update(2)
            assert button.isVisible()
            assert not button.geometry().intersects(win.start_group.geometry())
            update(0)
            assert button.isHidden()
            win.main_toolbar.collapse()
    finally:
        win.hide()
        win.deleteLater()
        app.processEvents()


@pytest.mark.skipif(os.name == 'nt', reason='POSIX interactive shells')
@pytest.mark.parametrize('shell,flags', [('/bin/bash', ['--noprofile', '--norc', '-i']),
                                         ('/bin/zsh', ['-fi'])])
def test_manager_stops_interactive_shell_promptly(home, monkeypatch, shell, flags):
    from PyQt6.QtCore import QTimer, Qt
    from PyQt6.QtTest import QTest
    from PyQt6.QtWidgets import QPushButton, QTreeWidget
    import session_ui as ui
    if not os.path.isfile(shell):
        pytest.skip('Shell unavailable')
    app = application()
    monkeypatch.setenv('HOME', home)
    monkeypatch.setenv('ZDOTDIR', home)
    monkeypatch.setattr(ui, 'confirm', lambda *_: True)
    b = h.ManagedBackend(title='Orchard', ttl=7200, tray=False)
    assert b.start([shell, *flags], home, 80, 24)
    b.listen()
    wait(lambda: h.request(b.sid, 'metrics').get('last_output'))
    b.stop(detach=True)
    wait(lambda: not h.request(b.sid, 'status')['attached'])
    process = psutil.Process(h.request(b.sid, 'status')['pid'])
    elapsed = []
    started = None
    timer = QTimer()
    timeout = time.monotonic() + 5

    def inspect():
        nonlocal started
        dialog = app.activeModalWidget()
        if not dialog:
            return
        if time.monotonic() >= timeout:
            dialog.reject()
            return
        tree = dialog.findChild(QTreeWidget)
        if not tree:
            return
        if started is None and tree.topLevelItemCount():
            tree.setCurrentItem(tree.topLevelItem(0))
            end = next(btn for btn in dialog.findChildren(QPushButton)
                       if btn.text() == ui.tr('结束', 'End', 'Arrêter'))
            started = time.monotonic()
            QTest.mouseClick(end, Qt.MouseButton.LeftButton)
        elif started and not any(not tree.topLevelItem(i).isHidden() for i in range(tree.topLevelItemCount())):
            elapsed.append(time.monotonic() - started)
            dialog.reject()

    timer.timeout.connect(inspect)
    timer.start(20)
    try:
        ui.manager(None)
    finally:
        timer.stop()
    assert elapsed and elapsed[0] < 1.9
    wait(lambda: not process.is_running() and not h.credential(b.sid).exists())
    assert h.credential(b.sid).with_suffix('.exit').read_text() == 'ended'


@pytest.mark.skipif(os.name == 'nt', reason='POSIX TERM handler')
def test_background_stop_allows_child_cleanup(home):
    from pathlib import Path
    script = """import signal, time
from pathlib import Path
def save(*args):
    time.sleep(.6)
    Path('saved').touch()
    raise SystemExit()
signal.signal(signal.SIGTERM, save)
Path('ready').touch()
time.sleep(30)
"""
    b = h.ManagedBackend(title='Garden', ttl=7200, tray=False)
    assert b.start(['/bin/bash', '--norc', '-i'], home, 80, 24)
    b.listen()
    import shlex
    b.write((shlex.join([sys.executable, '-c', script]) + '\n').encode())
    wait(lambda: (Path(home) / 'ready').exists())
    b.stop(detach=True)
    wait(lambda: not h.request(b.sid, 'status')['attached'])
    h.request(b.sid, 'end', **h.end_args(h.request(b.sid, 'metrics')))
    wait(lambda: not h.credential(b.sid).exists())
    assert (Path(home) / 'saved').exists()


@pytest.mark.skipif(os.name == 'nt', reason='POSIX signal handling')
def test_force_requires_delay_and_matching_lease(home):
    b = h.ManagedBackend(title='Garden', tray=False)
    script = 'import time,signal;signal.signal(signal.SIGTERM,signal.SIG_IGN);print("ready");time.sleep(30)'
    assert b.start([sys.executable, '-u', '-c', script], home, 80, 24)
    b.listen()
    wait(lambda: 'ready' in str(h.request(b.sid, 'preview')))
    b.stop(detach=True)
    wait(lambda: not h.request(b.sid, 'status')['attached'])
    info = h.request(b.sid, 'metrics')
    with pytest.raises(OSError):
        h.request(b.sid, 'end', idle_only=True, **h.end_args(info))
    h.request(b.sid, 'end', **h.end_args(info))
    with pytest.raises(OSError):
        h.request(b.sid, 'force', lease=info['lease'])
    wait(lambda: h.request(b.sid, 'metrics')['can_force'])
    with pytest.raises(OSError):
        h.request(b.sid, 'force', lease='old')
    h.request(b.sid, 'force', lease=info['lease'])
    wait(lambda: not h.credential(b.sid).exists(), timeout=2)


@pytest.mark.skipif(os.name == 'nt', reason='bash prompt')
def test_verified_idle_and_custom_tab_restore(home, monkeypatch):
    from pathlib import Path
    import session_ui as ui
    monkeypatch.setenv('PS1', 'Garden$ ')
    b = h.ManagedBackend(title='Garden', tray=False)
    assert b.start(['/bin/bash', '--noprofile', '--norc', '-i'], home, 80, 24)
    b.listen()
    wait(lambda: 'Garden$' in str(h.request(b.sid, 'preview')))
    b.set_tab_name('Harvest')
    b.stop(detach=True)
    wait(lambda: not h.request(b.sid, 'status')['attached'])
    wait(lambda: h.request(b.sid, 'metrics')['idle_verified'], timeout=8)
    row = h.request(b.sid, 'metrics')
    assert row['tab_name'] == 'Harvest'
    jobs = []
    monkeypatch.setattr(ui, 'confirm', lambda *_: pytest.fail('unexpected confirmation'))
    monkeypatch.setattr(ui, 'run_requests', lambda _, batch, **kw: jobs.extend(batch))
    ui.end_sessions(None, [row])
    assert jobs[0][2]['idle_only']
    (Path(home) / 'fruit').mkdir()
    resumed = h.ManagedBackend(sid=b.sid, lease=row['lease'], tray=False)
    assert resumed.start([], home, 80, 24)
    resumed.listen()
    resumed.write(b'cd fruit\n')
    wait(lambda: 'cd fruit' in str(h.request(b.sid, 'preview')))
    resumed.stop(detach=True)
    wait(lambda: not h.request(b.sid, 'status')['attached'])
    wait(lambda: Path(h.request(b.sid, 'status')['current_cwd']).name == 'fruit')
    with pytest.raises(OSError):
        h.request(b.sid, 'end', **jobs[0][2])
    newer = h.request(b.sid, 'metrics')
    assert not newer['idle_verified'] and newer['tab_name'] == 'Harvest'


def test_quick_background_right_click_never_attaches(home, monkeypatch):
    from PyQt6.QtCore import Qt
    from PyQt6.QtTest import QTest
    from PyQt6.QtWidgets import QPushButton
    import session_ui as ui
    app = application()
    button = QPushButton()
    row = dict(id='orchard', title='Garden', lease='lease', deadline=None, idle_verified=True)
    calls = []
    monkeypatch.setattr(ui, 'end_sessions', lambda _, targets, **kw: calls.append((targets, kw)))
    monkeypatch.setattr(ui, 'quick_attach', lambda *_: calls.append('attach'))
    win = type('Window', (), {'background_btn': button})()
    menu = ui.background_menu(win, [row])
    menu.popup(button.mapToGlobal(button.rect().center()))
    app.processEvents()
    QTest.mouseClick(menu, Qt.MouseButton.RightButton, pos=menu.actionGeometry(menu.actions()[0]).center())
    assert calls == [([row], dict(review=True))]
    button.deleteLater()


def test_idle_reminder_muted_and_reset():
    from session_ui import ResourceAlerts
    alerts = ResourceAlerts()
    row = dict(id='garden', lease='one', idle_verified=True, detached_at=100, last_output=200)
    assert not alerts.idle_shells([row], 3799)
    assert not alerts.idle_shells([dict(row, notifications=False)], 3800)
    assert alerts.idle_shells([row], 3801) == [row]
    assert not alerts.idle_shells([row], 8000)
    assert not alerts.idle_shells([dict(row, lease='two', idle_verified=False)], 8001)
    assert alerts.idle_shells([dict(row, lease='two')], 8002)


def test_background_manager_shortcut(home, monkeypatch):
    from PyQt6.QtCore import Qt
    from PyQt6.QtTest import QTest
    from main_window import MainWindow
    import session_ui as ui
    app = application()
    calls = []
    monkeypatch.setattr(ui, 'manager', lambda win: calls.append(win))
    win = MainWindow()
    try:
        win.show()
        win.activateWindow()
        win.terminal.setFocus()
        QTest.qWait(150)
        QTest.keyClick(win.terminal, Qt.Key.Key_B, Qt.KeyboardModifier.ControlModifier | Qt.KeyboardModifier.AltModifier)
        app.processEvents()
        assert calls == [win]
        win._custom_shortcuts = {'new_window': 'Ctrl+Alt+B'}
        assert not win._effective_shortcut('background_sessions', 'Ctrl+Alt+B')
    finally:
        win.hide()
        win.deleteLater()
        app.processEvents()


def test_batch_stop_bounded_and_failure_count(home, monkeypatch):
    import threading
    import session_ui as ui
    from PyQt6.QtWidgets import QDialog
    app = application()
    parent = QDialog()
    events = []
    parent.mark_stopping = lambda jobs, flag: events.append(flag)
    monkeypatch.setattr(ui, 'batch_result', lambda _, count, errors, skipped, retry, **kw:
                        events.append((count, errors, skipped)))
    lock = threading.Lock()
    active = maximum = 0

    def request(sid, op, **args):
        nonlocal active, maximum
        with lock:
            active += 1
            maximum = max(maximum, active)
        time.sleep(.05)
        with lock:
            active -= 1
        if sid == 'fruit2':
            raise OSError('changed')
        return dict(ending=True)

    monkeypatch.setattr(h, 'request', request)
    ui.run_requests(parent, [(f'fruit{i}', 'end', dict(revision=1)) for i in range(9)], skipped=2)
    assert events == [True]
    wait(lambda: len(events) == 3, app)
    assert 1 < maximum <= 4
    assert events == [True, False, (8, ['#fruit2 · changed'], 2)]
    parent.deleteLater()


def test_preflight_failure_identifies_session_without_command():
    from session_update import describe
    messages = set()
    for issue in (dict(ending=True), dict(protocol=-1), dict(error='private details')):
        row = dict(id='garden123', title='private title', **issue)
        with pytest.raises(ValueError) as exc:
            describe(([], [row]), True, True)
        assert '#garden' in str(exc.value) and 'private' not in str(exc.value)
        messages.add(str(exc.value))
    assert len(messages) == 3


def test_manager_freezes_idle_targets_and_confirms_force(home, monkeypatch):
    from PyQt6.QtCore import QTimer
    from PyQt6.QtWidgets import QPushButton, QTreeWidget
    import session_ui as ui
    app = application()
    now = time.time()
    idle = dict(id='apple', title='Garden', lease='first', deadline=None, started=now, idle_verified=True)
    slow = dict(id='pear', title='Fruit', lease='second', deadline=None, started=now, ending=True, can_force=True)
    calls = []
    prompts = []
    summaries = []
    refresh = []
    monkeypatch.setattr(ui, 'poll', lambda parent, op, cb, *a, **kw: refresh.append(cb))
    monkeypatch.setattr(ui, 'run_requests', lambda parent, jobs, **kw: calls.append(jobs))
    monkeypatch.setattr(ui, 'confirm', lambda parent, text: prompts.append(text) or len(prompts) == 2)

    def inspect():
        dialog = app.activeModalWidget()
        tree = dialog.findChild(QTreeWidget)
        refresh[0]([idle, slow])
        summaries.extend(label.text() for label in dialog.findChildren(ui.QLabel))
        buttons = dialog.findChildren(QPushButton)
        menu = next(b.menu() for b in buttons if b.text() == '⚙')
        menu.aboutToShow.emit()
        refresh[0]([idle, slow, dict(idle, id='orange')])
        menu.actions()[-1].trigger()
        tree.setCurrentItem(slow['node'])
        force = next(b for b in buttons if b.text() == ui.tr('强制结束…', 'Force stop…', 'Forcer l’arrêt…'))
        force.click()
        force.click()
        dialog.reject()

    QTimer.singleShot(100, inspect)
    ui.manager(None)
    assert any(ui.state(slow) + ' 1' in text for text in summaries)
    assert len(prompts) == 2
    assert len(calls) == 2 and len(calls[0]) == 1
    assert calls[0][0][0] == 'apple' and calls[0][0][2]['idle_only']
    assert calls[1] == [('pear', 'force', {'lease': 'second'})]


def test_poll_retries_without_publishing_empty_state(monkeypatch):
    from PyQt6.QtCore import QObject
    import session_ui as ui
    app = application()
    parent = QObject()
    calls, results = [], []

    def scan(op):
        calls.append(op)
        if len(calls) == 1:
            raise OSError('temporary failure')
        return [dict(id='leaf')]

    monkeypatch.setattr(h, 'sessions', scan)
    ui.poll(parent, 'metrics', results.append, 3000)
    wait(lambda: results, app, timeout=3)
    assert results == [[dict(id='leaf')]]
    parent.deleteLater()


def test_parallel_scans_isolate_timeouts(tmp_path, monkeypatch):
    monkeypatch.setenv('STELLAR_SESSION_HOME', str(tmp_path / 'hosts'))
    import threading
    gate = threading.Barrier(3, timeout=3)
    for key in 'abc':
        h.credential(key * 32).touch()

    def query(sid, op):
        gate.wait()
        if sid.startswith('a'):
            raise TimeoutError()
        return dict(id=sid)

    monkeypatch.setattr(h, 'request', query)
    rows = sorted(h.sessions('metrics'), key=lambda row: row['id'])
    assert len(rows) == 3 and rows[0]['unresponsive']
    assert all('error' not in row for row in rows[1:])


def test_incomplete_stop_is_visible(home):
    from unittest.mock import Mock
    host = h.Host('d' * 32)
    process = host.process = Mock()
    process.children.return_value = []
    process.kill.side_effect = psutil.AccessDenied()
    host.force_stop.set()
    assert not host.terminate()
    h.record_exit(h.credential(host.sid), 'unverified', notify=True)
    assert next(h.recent_exits())['outcome'] == 'unverified'


def test_background_settings_follow_session_and_reject_old_lease(home):
    b = launch(home)
    b.stop(detach=True)
    wait(lambda: not h.request(b.sid, 'status')['attached'])
    lease = h.request(b.sid, 'status')['lease']
    with pytest.raises(OSError):
        h.request(b.sid, 'auto_idle', lease=lease, enabled=True)
    with pytest.raises(OSError):
        h.request(b.sid, 'rename', lease='old', name='Other')
    h.request(b.sid, 'rename', lease=lease, name='Fruit')
    h.request(b.sid, 'favorite', lease=lease, enabled=True)
    row = h.request(b.sid, 'metrics')
    assert row['favorite'] and row['tab_name'] == 'Fruit' and not row['auto_idle']


def test_idle_policy_requires_continuous_idle(monkeypatch):
    # Subtracting this start from its exact deadline rounds below one hour.
    monkeypatch.setattr(time, 'monotonic', lambda: 500.07)
    item = h.Host('a' * 32)
    info = dict(idle_verified=True, cpu_time=1, last_output=time.time()-4000)
    monkeypatch.setattr(item, 'info', lambda metrics=False: info)
    item.lease = 'fruit'
    assert not item.idle_due(9999)
    item.action(dict(op='auto_idle', lease='fruit', enabled=True))
    start = item.idle_since
    assert not item.idle_due(start+3589)
    assert item.idle_due(start+3600)
    info['cpu_time'] = 2
    assert not item.idle_due(start+3610) and item.idle_since is None


def test_expiry_click_confirms_original_deadline(home, monkeypatch):
    from unittest.mock import Mock
    import session_ui as ui
    application()
    app, tray, poll = Mock(), Mock(), Mock()
    app.activeModalWidget.return_value = None
    monkeypatch.setattr(ui, 'QApplication', lambda _: app)
    monkeypatch.setattr(ui, 'poll', poll)
    monkeypatch.setattr('PyQt6.QtWidgets.QSystemTrayIcon', tray)
    monkeypatch.setattr('i18n.set_language', lambda _: None)
    monkeypatch.setattr(h, 'spawn', Mock())
    extend = Mock()
    monkeypatch.setattr(ui, 'extend_session', extend)
    monkeypatch.setattr(ui, 'confirm', lambda *_: True)
    ui.tray()
    update = poll.call_args.args[2]
    clicked = tray.return_value.messageClicked.connect.call_args.args[0]
    row = dict(id='b'*32, lease='original', title='Harvest', deadline=time.time()+100, ttl=7200)
    update([row])
    clicked()
    extend.assert_called_once_with(None, dict(id=row['id'], lease='original', deadline=row['deadline']))
    clicked()
    assert extend.call_count == 1


def test_group_shortcuts_and_filtered_batch(home, monkeypatch):
    import session_ui as ui
    from PyQt6.QtWidgets import QPushButton, QTreeWidget, QCheckBox
    from PyQt6.QtTest import QTest
    from PyQt6.QtCore import Qt, QTimer
    app = application()
    calls, checks = [], []
    rows = [dict(id=name, title=name, cwd='/garden/'+name, lease=name, favorite=False, started=time.time(),
                 deadline=time.time()+300, jobs=[1, 2, 3]) for name in ('pear', 'apple')]
    monkeypatch.setattr(ui, 'poll', lambda p, op, cb, *a, **kw: cb(rows))
    monkeypatch.setattr(ui, 'run_requests', lambda p, jobs, **kw: calls.append(jobs))
    monkeypatch.setattr(ui, 'end_sessions', lambda p, chosen: checks.append(chosen[0]['id']))
    monkeypatch.setattr(ui, 'attach_group', lambda p, chosen: checks.append(chosen[0]['id']))

    def inspect():
        dialog = app.activeModalWidget()
        groups = dialog.findChildren(QCheckBox)[1]
        groups.setChecked(True)
        tree = dialog.findChild(QTreeWidget)
        node = rows[0]['node']
        checks.append(node.text(9))
        tree.setCurrentItem(node)
        QTest.keyClick(tree, Qt.Key.Key_Delete)
        node.parent().setExpanded(False)
        menu = next(b.menu() for b in dialog.findChildren(QPushButton)
                    if b.text() == ui.tr('更多', 'More', 'Plus'))
        menu.aboutToShow.emit()
        next(a for a in menu.actions() if '+2 h' in a.text()).trigger()
        groups.setChecked(False)
        tree.setCurrentItem(rows[1]['node'])
        QTest.keyClick(tree, Qt.Key.Key_Return)
        dialog.reject()
    QTimer.singleShot(100, inspect)
    ui.manager(None)
    assert checks == ['2', 'pear', 'apple']
    assert len(calls) == 1 and [j[0] for j in calls[0]] == ['apple']


def test_hover_preview_checks_current_row(home, monkeypatch):
    from PyQt6.QtCore import QEvent, QTimer
    from PyQt6.QtGui import QCursor, QHelpEvent
    from PyQt6.QtWidgets import QTreeWidget, QToolTip
    import session_ui as ui
    app = application()
    previews = []
    rows = [dict(id=name, title=name, cwd='/garden', lease=name, started=time.time(), deadline=None)
            for name in ('pear', 'apple')]
    monkeypatch.setattr(ui, 'poll', lambda p, op, cb, *a, **kw: cb(rows))
    monkeypatch.setattr(h, 'request', lambda *args, **kwargs: dict(lines=['old', '2', '3', '4', '5', '<fruit>']))
    monkeypatch.setattr(QToolTip, 'showText', lambda pos, text, *a: previews.append(text))
    cursor = []
    monkeypatch.setattr(QCursor, 'pos', lambda: cursor[0])

    def inspect():
        dialog = app.activeModalWidget()
        tree = dialog.findChild(QTreeWidget)
        v = tree.viewport()
        pts = [tree.visualItemRect(r['node']).center() for r in rows]
        cursor.append(v.mapToGlobal(pts[0]))
        app.sendEvent(v, QHelpEvent(QEvent.Type.ToolTip, pts[0], cursor[0]))
        cursor[0] = v.mapToGlobal(pts[1])
        QTimer.singleShot(160, lambda: app.sendEvent(v, QHelpEvent(QEvent.Type.ToolTip, pts[1], cursor[0])))
        QTimer.singleShot(380, dialog.reject)
    QTimer.singleShot(150, inspect)
    ui.manager(None)
    assert len(previews) == 1 and 'apple' in previews[0]
    assert 'old' not in previews[0] and '&lt;fruit&gt;' in previews[0]


@pytest.mark.parametrize('args', [dict(ttl=7200, extend=True), dict(ttl=7200), dict(ttl=0)])
def test_explicit_renew_cancels_idle_reclaim(monkeypatch, args):
    item = h.Host('c'*32)
    item.lease = 'initial'
    item.ttl = 7200
    item.deadline = time.time()+7200
    monkeypatch.setattr(item, 'info', lambda metrics=False: dict(idle_verified=True, cpu_time=1))
    item.action(dict(op='auto_idle', lease=item.lease, enabled=True))
    start = item.idle_since
    before = item.policy_revision
    item.action(dict(op='renew', expected=item.deadline, **args))
    assert item.policy_revision > before and item.idle_since is None
    assert not item.idle_due(start+3601)


def test_progress_before_slow_host(tmp_path, monkeypatch):
    import threading
    import session_ui as ui
    from PyQt6.QtWidgets import QDialog
    monkeypatch.setenv('STELLAR_SESSION_HOME', str(tmp_path / 'hosts'))
    for key in 'ab':
        h.credential(key*32).touch()
    gate = threading.Event()
    def query(sid, op):
        if sid.startswith('b'):
            gate.wait(timeout=3)
        return dict(id=sid)
    app = application()
    dialog = QDialog()
    dialog.show()
    chunks, complete = [], []
    dialog._partial_sessions = chunks.append
    monkeypatch.setattr(h, 'request', query)
    ui.poll(dialog, 'metrics', complete.append, 2000)
    try:
        wait(lambda: chunks, app, timeout=1.5)
        assert chunks == [[{'id': 'a'*32}]] and not complete
        gate.set()
        wait(lambda: complete, app)
        assert len(complete[0]) == 2
    finally:
        gate.set()
        dialog.close()
        dialog.deleteLater()


def test_private_opt_in_screen_survives_host_loss(home):
    backend = launch(home)
    backend.stop(detach=True)
    sid = backend.sid
    wait(lambda: not h.request(sid, 'status')['attached'])
    row = h.request(sid, 'status')
    screen = h.credential(sid).with_suffix('.screen')
    assert not row['capture'] and not screen.exists()
    wait(lambda: 'ready' in str(h.request(sid, 'preview')))
    h.request(sid, 'capture', lease=row['lease'], enabled=True)
    assert 'ready' in str(h.read_local(sid, '.screen'))
    if os.name != 'nt':
        assert not screen.stat().st_mode & 0o077
    h.request(sid, 'capture', lease=row['lease'], enabled=False)
    assert not screen.exists()
    h.request(sid, 'capture', lease=row['lease'], enabled=True)
    resumed = h.ManagedBackend(sid=sid, lease=row['lease'], tray=False)
    assert resumed.start([], home, 80, 24)
    assert not screen.exists()
    resumed.stop(detach=True)
    wait(lambda: not h.request(sid, 'status')['attached'])
    row = h.request(sid, 'status')
    h.request(sid, 'capture', lease=row['lease'], enabled=True)
    psutil.Process(row['host']).kill()
    wait(lambda: not list(h.sessions()))
    assert next(h.recent_exits())['saved_screen']
    assert 'ready' in str(h.read_local(sid, '.screen'))
    old = time.time()-90000
    os.utime(screen.with_suffix('.exit'), (old, old))
    assert not list(h.recent_exits()) and not screen.exists()


def test_residual_recheck_ignores_reused_pid(home):
    sid = 'd'*32
    p = psutil.Process()
    h.save_local(sid, '.check', dict(complete=True, tasks=[[p.pid, p.create_time()-1]]))
    assert h.check_remaining(sid) == ([], False)
    h.save_local(sid, '.check', dict(complete=False, tasks=[[p.pid, p.create_time()]]))
    assert h.check_remaining(sid) == ([(p.pid, p.name())], True)


def test_attach_result_parent_deleted_during_retry_dialog():
    from PyQt6.QtCore import QTimer
    from PyQt6.QtWidgets import QWidget
    from PyQt6 import sip
    import session_ui as ui
    app = application()
    parent = QWidget()
    retries = []
    QTimer.singleShot(50, parent.deleteLater)
    ui.batch_result(parent, 0, ['Unavailable'], 0, lambda: retries.append(True))
    app.processEvents()
    assert sip.isdeleted(parent)
    assert not retries


@pytest.mark.parametrize("retry", [True, False])
def test_attach_result_retry_dialog_buttons(retry):
    from PyQt6.QtCore import QTimer
    from PyQt6.QtWidgets import QMessageBox, QWidget
    import session_ui as ui
    app = application()
    parent = QWidget()
    requests = []
    options = []

    def choose():
        box = parent.findChild(QMessageBox)
        if hasattr(box, "testOption"):
            options.append(box.testOption(QMessageBox.Option.DontUseNativeDialog))
        role = QMessageBox.ButtonRole.ActionRole if retry else QMessageBox.ButtonRole.RejectRole
        next(button for button in box.buttons() if box.buttonRole(button) == role).click()

    QTimer.singleShot(50, choose)
    ui.batch_result(parent, 0, ["Unavailable"], 0, lambda: requests.append(True))
    app.processEvents()
    assert all(options)
    assert requests == ([True] if retry else [])
    parent.deleteLater()


def test_attach_result_skips_closing_window(monkeypatch):
    from PyQt6.QtTest import QTest
    from PyQt6.QtWidgets import QWidget
    import session_ui as ui
    app = application()
    parent = QWidget()
    results = []
    monkeypatch.setattr(ui, 'locate', lambda *_: None)
    monkeypatch.setattr(ui, 'batch_result', lambda *args: results.append(args))
    ui.attach_group(parent, [dict(id='garden')])
    parent._closing_in_progress = True
    QTest.qWait(300)
    parent.deleteLater()
    app.processEvents()
    assert not results


def test_manager_attach_in_new_window(home, monkeypatch):
    from main_window import MainWindow
    from PyQt6.QtCore import QTimer
    from PyQt6.QtWidgets import QTreeWidget, QPushButton
    import session_ui as ui
    app = application()
    original = MainWindow()
    original.show()
    created = []
    new = original._open_new_window

    def create(**kw):
        created.append(new(**kw))
        return created[-1]

    monkeypatch.setattr(original, '_open_new_window', create)
    backend = launch(home)
    backend.stop(detach=True)
    wait(lambda: not h.request(backend.sid, 'status')['attached'])
    timer = QTimer()
    def inspect():
        dialog = app.activeModalWidget()
        if not dialog:
            return
        tree = dialog.findChild(QTreeWidget)
        if not tree or not tree.topLevelItemCount():
            return
        timer.stop()
        node = tree.topLevelItem(0)
        tree.setCurrentItem(node.child(0) if node.childCount() else node)
        more = next(b.menu() for b in dialog.findChildren(QPushButton) if b.text() == ui.tr('更多', 'More', 'Plus'))
        more.aboutToShow.emit()
        next(a for a in more.actions() if a.text() == ui.tr('在新窗口接管', 'Attach in new window',
                                                              'Reprendre dans une nouvelle fenêtre')).trigger()
        dialog.reject()

    timer.timeout.connect(inspect)
    timer.start(50)
    try:
        ui.manager(original)
        win = created[0]
        wait(lambda: win.terminal and win.terminal.is_running(), app)
        assert win.terminal._backend.sid == backend.sid
        assert win.terminal._backend._child_pid == backend._child_pid
        assert not original.terminal.has_started()
    finally:
        timer.stop()
        for w in [original, *created]:
            if w and w.terminal:
                w.terminal.stop_process()
            if w:
                w.hide()
                w.deleteLater()
        app.processEvents()


def test_manager_favorite_sort_and_resource_color(home, monkeypatch):
    import session_ui as ui
    from PyQt6.QtCore import Qt, QTimer
    from PyQt6.QtWidgets import QTreeWidget
    import app_config
    app = application()
    monkeypatch.setattr(app_config, 'read_config', lambda: {})
    now = time.time()
    rows = [dict(id=str(n), title='Orchard', cwd=home, deadline=now+100*n, started=now,
                 rss=n*1024**3, favorite=n == 2, cpu_time=0) for n in (1, 2)]
    monkeypatch.setattr(ui, 'poll', lambda p, op, cb, *a, **kw: cb(rows))
    checks = []

    def inspect():
        dialog = app.activeModalWidget()
        tree = dialog.findChild(QTreeWidget)
        for direction in (Qt.SortOrder.AscendingOrder, Qt.SortOrder.DescendingOrder):
            tree.sortItems(4, direction)
            checks.append(tree.topLevelItem(0) is rows[1]['node'])
        checks.append(rows[0]['node'].foreground(4) != rows[1]['node'].foreground(4))
        dialog.reject()

    QTimer.singleShot(100, inspect)
    ui.manager(None)
    assert checks == [True, True, True]


def test_resume_refreshes_before_empty_backoff(monkeypatch):
    import session_ui as ui
    from PyQt6.QtCore import QObject
    app = application()
    parent = QObject()
    clock = [100.]
    monkeypatch.setattr(h, 'sessions', lambda _: [])
    rows = []
    ui.poll(parent, 'metrics', rows.append, 10000, wall_clock=lambda: clock[0])
    wait(lambda: rows, app)
    clock[0] += 5
    wait(lambda: len(rows) == 2, app, timeout=2.5)
    parent.deleteLater()


def test_idle_expiry_notice_cancels_only_matching_policy(home, monkeypatch):
    from unittest.mock import Mock
    import session_ui as ui
    application()
    app, tray, poll = Mock(), Mock(), Mock()
    app.activeModalWidget.return_value = None
    monkeypatch.setattr(ui, 'QApplication', lambda _: app)
    monkeypatch.setattr(ui, 'poll', poll)
    monkeypatch.setattr('PyQt6.QtWidgets.QSystemTrayIcon', tray)
    monkeypatch.setattr('i18n.set_language', lambda _: None)
    monkeypatch.setattr(h, 'spawn', Mock())
    send = Mock()
    monkeypatch.setattr(ui, 'run_requests', send)
    monkeypatch.setattr(ui, 'confirm', lambda *_: True)
    ui.tray()
    update = poll.call_args.args[2]
    row = dict(id='c'*32, lease='original', title='Harvest', deadline=None, ttl=0,
               auto_idle=True, idle_deadline=time.time()+200, revision=7)
    assert ui.effective_deadline(row) == row['idle_deadline']
    update([row])
    with monkeypatch.context() as patch:
        later = time.monotonic() + 15
        patch.setattr(time, 'monotonic', lambda: later)
        update([dict(row, idle_deadline=time.time() + 185)])
    assert tray.return_value.showMessage.call_count == 1
    tray.return_value.messageClicked.connect.call_args.args[0]()
    send.assert_called_once_with(None, [(row['id'], 'auto_idle', dict(lease='original', enabled=False, revision=7))])


def test_legacy_renew_warns_about_idle_policy(monkeypatch):
    import session_ui as ui
    from unittest.mock import Mock
    app = application()
    warning = Mock()
    monkeypatch.setattr(ui.QMessageBox, 'warning', warning)
    monkeypatch.setattr(h, 'request', lambda *a, **kw: dict(id='garden', auto_idle=True))
    ui.run_requests(None, [('garden', 'renew', dict(ttl=7200))])
    wait(lambda: warning.called, app)
    assert '#garden' in warning.call_args.args[2]


def test_hover_privacy_prevents_preview_requests(home, monkeypatch):
    from PyQt6.QtCore import QEvent, QTimer
    from PyQt6.QtGui import QHelpEvent
    from PyQt6.QtWidgets import QTreeWidget
    from unittest.mock import Mock
    import app_config
    import session_ui as ui
    app = application()
    monkeypatch.setattr(app_config, 'read_config', lambda: {'session_hover_preview': False})
    row = dict(id='tree', title='Market', cwd=home, lease='fruit', started=time.time(), deadline=None)
    monkeypatch.setattr(ui, 'poll', lambda p, op, cb, *a, **kw: cb([row]))
    request = Mock(return_value=dict(lines=['Fruit']))
    monkeypatch.setattr(h, 'request', request)

    def inspect():
        dialog = app.activeModalWidget()
        tree = dialog.findChild(QTreeWidget)
        pos = tree.visualItemRect(row['node']).center()
        viewport = tree.viewport()
        app.sendEvent(viewport, QHelpEvent(QEvent.Type.ToolTip, pos, viewport.mapToGlobal(pos)))
        QTimer.singleShot(100, dialog.reject)
    QTimer.singleShot(100, inspect)
    ui.manager(None)
    request.assert_not_called()


def test_old_screen_not_revived_by_late_crash_discovery(home):
    sid = 'e' * 32
    key = h.credential(sid)
    key.touch()
    h.save_local(sid, '.screen', ['orchard'])
    screen = key.with_suffix('.screen')
    old = time.time() - 2 * 86400
    for path in (key, screen):
        os.utime(path, (old, old))
    assert not list(h.recent_exits()) and screen.exists()
    assert h.retire_dead_host(key)
    assert not next(h.recent_exits()).get('saved_screen')
    assert not screen.exists()


@pytest.mark.parametrize('suffix', ['.screen', '.exit'])
def test_screen_read_checks_age_before_next_scan(home, suffix):
    sid = 'a' * 32
    key = h.credential(sid)
    h.save_local(sid, '.screen', ['orchard'])
    h.record_exit(key, 'lost')
    old = time.time() - 90000
    os.utime(key.with_suffix(suffix), (old, old))
    with pytest.raises(ValueError):
        h.read_local(sid, '.screen')
    assert not key.with_suffix('.screen').exists()


def test_orphan_checkpoint_cleanup(home):
    sid = 'b' * 32
    h.save_local(sid, '.screen', ['orchard'])
    path = h.credential(sid).with_suffix('.screen')
    old = time.time() - 90000
    os.utime(path, (old, old))
    assert not list(h.recent_exits()) and not path.exists()


@pytest.mark.parametrize('crashed', [False, True])
def test_capture_disable_retries_failed_delete(home, monkeypatch, crashed):
    from pathlib import Path
    server = h.Host('c' * 32)
    server.lease = 'plum'
    server.capture = True
    h.save_local(server.sid, '.screen', ['orchard'])
    with monkeypatch.context() as patch:
        def denied(*args, **kwargs):
            raise PermissionError()
        patch.setattr(Path, 'unlink', denied)
        with pytest.raises(PermissionError):
            server.action(dict(op='capture', enabled=False, lease=server.lease))
        assert server.cleanup_pending and not server.capture
        if crashed:
            h.record_exit(h.credential(server.sid), 'lost')
            assert not next(h.recent_exits()).get('saved_screen')
            with pytest.raises(ValueError):
                h.read_local(server.sid, '.screen')
    if crashed:
        list(h.recent_exits())
    else:
        server.discard_screen()
        assert not server.cleanup_pending
    for suffix in ('.discard', '.screen'):
        assert not h.credential(server.sid).with_suffix(suffix).exists()


@pytest.mark.parametrize('shift', [-7200, 7200])
def test_idle_deadline_follows_elapsed_time(home, monkeypatch, shift):
    server = h.Host('f' * 32)
    server.process = psutil.Process()
    server.title = server.cwd = home
    server.ttl = 7200
    server.started = server.last_output = time.time()
    server.idle_since = time.monotonic()
    wall = time.time() + shift
    monkeypatch.setattr(time, 'time', lambda: wall)
    monkeypatch.setattr(time, 'monotonic', lambda: server.idle_since + 600)
    assert server.info()['idle_deadline'] == pytest.approx(wall + 3000, abs=.01)
    monkeypatch.setattr(server, 'info', lambda metrics: dict(idle_verified=True, cpu_time=1))
    server.idle_cpu, server.idle_seq = 1, server.seq
    assert not server.idle_due(server.idle_since + 3599)
    assert server.idle_due(server.idle_since + 3600)


def test_manager_partial_scan_guards_batch_actions(home, monkeypatch):
    import session_ui as ui
    from PyQt6.QtCore import QTimer
    from PyQt6.QtWidgets import QTreeWidget, QPushButton
    app = application()
    callbacks, checks = [], []
    monkeypatch.setattr(ui, 'poll', lambda parent, op, cb, *a, **kw: callbacks.append(cb))
    rows = [dict(id=name, title=name, lease=name, started=time.time(), idle_verified=True,
                 deadline=time.time()+600) for name in ('fig', 'lime')]

    def inspect():
        dialog = app.activeModalWidget()
        try:
            tree = dialog.findChild(QTreeWidget)
            callbacks[0](rows)
            buttons = dialog.findChildren(QPushButton)
            more = next(b.menu() for b in buttons if b.text() == ui.tr('更多', 'More', 'Plus'))
            settings = next(b.menu() for b in buttons if b.text() == '⚙')
            end = next(b for b in buttons if b.property('role') == 'end')

            def batch():
                more.aboutToShow.emit()
                settings.aboutToShow.emit()
                return [a.isEnabled() for a in more.actions()[-3:] + settings.actions()[-1:]]

            checks.append(batch())
            tree.setCurrentItem(rows[1]['node'])
            dialog._partial_sessions([dict(rows[0])])
            checks.append(batch())
            checks.append(end.isEnabled())
            tree.setCurrentItem(rows[0]['node'])
            checks.append(end.isEnabled())
            rows[1]['node'].setSelected(True)
            checks.append(end.isEnabled())
            checks.append(any(ui.tr('正在刷新，已返回 {} 项…', 'Refreshing, {} received…',
                                    'Actualisation, {} reçus…').format(1) == label.text()
                              for label in dialog.findChildren(ui.QLabel)))
            dialog._incomplete_sessions(failed=True)
            checks.append(batch())
            callbacks[0](rows)
            checks.append(batch())
        finally:
            dialog.reject()

    QTimer.singleShot(80, inspect)
    ui.manager(None)
    assert checks == [[True]*4, [False]*4, False, True, False, True, [False]*4, [True]*4]


def test_interrupted_screen_write_is_collected(home):
    sid = 'a' * 32
    key = h.credential(sid)
    key.touch()
    code = """
import os, session_host as h
def interrupt(*args):
    os._exit(23)
os.replace = interrupt
h.save_local('a' * 32, '.screen', ['Orchard menu'])
"""
    result = subprocess.run([sys.executable, '-c', code], cwd=os.path.dirname(h.__file__), timeout=10)
    assert result.returncode == 23
    pending, = h.directory().glob('.pending-*')
    assert 'Orchard menu' in pending.read_text()
    list(h.recent_exits())
    assert pending.exists()
    key.unlink()
    h.record_exit(key, 'lost')
    assert not list(h.recent_exits())[0].get('saved_screen')
    assert not pending.exists()


def test_idle_probe_uses_elapsed_time_since_output(home, monkeypatch):
    from unittest.mock import Mock
    from terminal_sequences import TerminalSequenceBuffer
    import codecs
    server = h.Host('d' * 32)
    server.cwd = home
    server.title, server.ttl = 'Orchard', 1800
    server.screen, server.stream = new_screen(80, 24)
    server.decoder = codecs.getincrementaldecoder('utf-8')('replace')
    server.framer = TerminalSequenceBuffer()
    server.process = Mock(pid=42)
    server.process.children.return_value = []
    server.process.name.return_value = 'bash'
    server.process.cmdline.return_value = ['bash', '-i']
    server.process.cpu_times.return_value = (0, 0)
    server.process.memory_info.return_value = Mock(rss=100)
    server.process.cwd.return_value = home
    wall = time.time()
    tick = time.monotonic()
    server.output(b'Garden$ ')
    server.detach()
    monkeypatch.setattr(time, 'time', lambda: wall + 3600)
    assert not server.info(True)['idle_verified']
    monkeypatch.setattr(time, 'monotonic', lambda: tick + 7)
    import session_ui as ui
    alerts = ui.ResourceAlerts()
    assert not alerts.idle_shells([server.info(True)], wall + 7200)
    monkeypatch.setattr(time, 'time', lambda: wall - 3600)
    assert server.info(True)['idle_verified']
    monkeypatch.setattr(time, 'monotonic', lambda: tick + 3601)
    row = server.info(True)
    assert alerts.idle_shells([row], wall - 3600) == [row]
    assert not alerts.idle_shells([row], wall + 7200)


def test_legacy_pending_expiry_is_scoped(home):
    root = h.private_dir()
    fresh = root / '.pending-abcd1234'
    old = root / '.pending-a123_xyz'
    unrelated = root / '.pending-user-notes'
    stamp = time.time() - 90000
    for path in (fresh, old, unrelated):
        path.touch()
        if path != fresh:
            os.utime(path, (stamp, stamp))
    assert not list(h.recent_exits())
    assert fresh.exists() and unrelated.exists() and not old.exists()


def test_manager_delete_locked_screen_hides_preview(home, monkeypatch):
    import session_ui as ui
    from pathlib import Path
    from PyQt6.QtCore import QTimer
    from PyQt6.QtWidgets import QTreeWidget, QPushButton, QCheckBox
    app = application()
    sid = 'f' * 32
    h.save_local(sid, '.screen', ['Orchard'])
    key = h.credential(sid)
    screen = key.with_suffix('.screen')
    h.record_exit(key, 'failed')
    calls = []
    def poll(parent, op, callback, *a, **kw):
        def refresh():
            rows = list(h.recent_exits())
            calls.append(bool(rows[0].get('saved_screen')))
            callback(rows)
        refresh()
        return refresh
    monkeypatch.setattr(ui, 'poll', poll)
    monkeypatch.setattr(ui.QMessageBox, 'warning', lambda *a: None)
    unlink = Path.unlink
    def locked(path, **kw):
        if path == screen:
            raise PermissionError('busy')
        return unlink(path, **kw)
    def inspect():
        dialog = app.activeModalWidget()
        try:
            dialog.findChildren(QCheckBox)[0].setChecked(True)
            tree = dialog.findChild(QTreeWidget)
            tree.setCurrentItem(tree.topLevelItem(0))
            menu = next(b.menu() for b in dialog.findChildren(QPushButton)
                        if b.text() == ui.tr('更多', 'More', 'Plus'))
            menu.aboutToShow.emit()
            with monkeypatch.context() as patch:
                patch.setattr(Path, 'unlink', locked)
                next(a for a in menu.actions() if a.text() == ui.tr(
                    '删除保存的画面', 'Delete saved screen', 'Supprimer la capture')).trigger()
        finally:
            dialog.reject()
    QTimer.singleShot(80, inspect)
    ui.manager(None)
    assert calls == [True, False]
    assert not list(h.recent_exits())[0].get('saved_screen')
    assert not screen.exists()


def test_closed_manager_discards_late_scan_and_refresh(home, monkeypatch):
    import threading
    import session_ui as ui
    from PyQt6.QtTest import QTest
    from PyQt6.QtWidgets import QDialog
    from PyQt6.QtCore import QTimer
    app = application()
    started, release = threading.Event(), threading.Event()
    results = []

    def blocked(op='status'):
        if op == 'status':
            return []
        started.set()
        release.wait(timeout=3)
        return [dict(id='pear')]

    monkeypatch.setattr(h, 'sessions', blocked)
    dialog = QDialog()
    dialog.show()
    refresh = ui.poll(dialog, 'metrics', results.append, 2000)
    try:
        wait(started.is_set, app)
        dialog.reject()
        release.set()
        refresh()
        QTest.qWait(300)
        assert not results
        assert not any(timer.isActive() for timer in dialog.findChildren(QTimer))
    finally:
        release.set()
        dialog.deleteLater()


def test_start_controls_share_height_with_unequal_size_hints():
    from types import SimpleNamespace
    from PyQt6.QtWidgets import QPushButton
    import session_ui as ui

    app = application()
    win = SimpleNamespace(start_btn=QPushButton('Start'))
    ui.setup_session_controls(win)
    try:
        win.start_group.show()
        for primary, arrow in [(8, 2), (2, 8)]:
            win.start_btn.setStyleSheet(f'padding: {primary}px')
            win.start_options.setStyleSheet(f'padding: {arrow}px')
            win.start_group.adjustSize()
            app.processEvents()
            assert win.start_btn.height() == win.start_options.height()
            assert win.start_btn.y() == win.start_options.y()
            assert win.start_options.width() == 16
    finally:
        win.start_group.close()
        win.start_group.deleteLater()
        win.background_btn.deleteLater()


@pytest.mark.parametrize('status', [0, 7])
def test_managed_process_drains_final_output_and_exit_status(home, status):
    from terminal_backend import create_backend
    backend = create_backend(managed=True)
    output, exits = [], []
    backend.on_output = output.append
    backend.on_exit = exits.append
    script = f'print("Orchard ready", flush=True);raise SystemExit({status})'
    try:
        assert backend.start([sys.executable, '-u', '-c', script], home, 80, 24)
        wait(lambda: exits)
        assert exits == [status]
        assert b'Orchard ready' in b''.join(output)
    finally:
        backend.stop()


def test_late_refresh_after_poll_owner_destroyed():
    from PyQt6 import sip
    from PyQt6.QtCore import QObject
    from PyQt6.QtTest import QTest
    import session_ui as ui
    application()
    owner = QObject()
    calls = []
    # Other windows can poll metrics on the same QApplication. Observe only
    # this timer's scan gate and result callback.
    def active():
        calls.append('scan')
        return True

    refresh = ui.poll(owner, 'metrics', calls.append, 1000, active=active)
    sip.delete(owner)
    refresh()
    QTest.qWait(100)
    assert calls == []


@pytest.mark.parametrize('rollback', [False, True])
@pytest.mark.parametrize('prehosted', [False, True])
def test_switch_running_terminal(home, monkeypatch, rollback, prehosted):
    from main_window import MainWindow
    from PyQt6.QtWidgets import QMenu
    import session_ui as ui
    app = application()
    win = MainWindow()
    win.show()
    term = win.terminal
    errors = []
    monkeypatch.setattr(ui.QMessageBox, 'warning', lambda *args: errors.append(args[-1]))
    monkeypatch.setattr(ui, 'choose', lambda *args: 1800)
    original = h.ManagedBackend.__init__

    def init(self, **kwargs):
        original(self, **dict(kwargs, tray=False))
    monkeypatch.setattr(h.ManagedBackend, '__init__', init)

    def click():
        menu = QMenu(win)
        ui.populate(menu, win, term=term)
        menu.actions()[0].trigger()
        wait(lambda: not getattr(term, '_switching_host', False), app)

    def displayed(word):
        return word in ''.join(term.screen.display)

    try:
        term.start_process([sys.executable, '-u', '-c',
                            'print("orchard"); a=input(); print("fruit-"+a); input(); print("ripe"); input()'],
                           cwd=home, managed=dict(ordinary=True) if prehosted else None)
        wait(lambda: term.is_running() and not term.is_starting() and displayed("orchard"), app)
        old = term._backend
        pid = old._child_pid
        assert not list(h.sessions())
        with monkeypatch.context() as patch:
            patch.setattr(ui, 'choose', lambda *args: None)
            click()
            assert term._backend is old and not ui.managed_backend(term)
        if rollback:
            with monkeypatch.context() as patch:
                if isinstance(old, h.ManagedBackend):
                    patch.setattr(h, 'reserve_session', lambda *a, **kw: (_ for _ in ()).throw(OSError('busy')))
                else:
                    patch.setattr(h.ManagedBackend, 'transmit', lambda *args: False)
                click()
            assert errors and term._backend is old and old.is_running
            assert old.write(b'pear\r')
            wait(lambda: displayed('fruit-pear'), app)
            return
        assert old.write(b'pe')
        click()
        assert not errors, errors
        backend = ui.managed_backend(term)
        assert backend and backend._child_pid == pid
        assert backend.write(b'ar\r')
        wait(lambda: displayed('fruit-pear'), app)
        for _ in range(4):
            click()
            assert not backend.keep and win.tab_widget.tabIcon(0).isNull()
            assert not list(h.sessions())
            click()
            assert backend.keep and not win.tab_widget.tabIcon(0).isNull()
        assert not errors, errors
        assert backend.write(b'go\r')
        wait(lambda: displayed('ripe'), app)
        term.cleanup()
        wait(lambda: not h.request(backend.sid, 'status')['attached'], app)
        win._add_new_tab(tab_cwd=home)
        term = win.terminal
        ui.attach(term, h.request(backend.sid, 'status'))
        wait(lambda: term.is_running() and not term.is_starting(), app)
        assert term._backend._child_pid == pid
        assert displayed('orchard') and displayed('fruit-pear') and displayed('ripe')
        click()
        term.cleanup()
        wait(lambda: not psutil.pid_exists(pid), app)
    finally:
        term.stop_process()
        win.hide()
        win.deleteLater()
        app.processEvents()


def test_promotion_survives_gui_exit(home):
    code = r'''
import os, sys, time
from PyQt6.QtWidgets import QApplication
from main_window import MainWindow
import session_ui as ui
import session_host as h

app = QApplication([])
win = MainWindow()
win.show()
term = win.terminal
ui.choose = lambda *args: 7200
ui.QMessageBox.warning = lambda *args: print(args[-1], flush=True)
init = h.ManagedBackend.__init__
def without_tray(self, **kw):
    init(self, **dict(kw, tray=False))
h.ManagedBackend.__init__ = without_tray
def wait(condition):
    until = time.monotonic() + 10
    while not condition():
        assert time.monotonic() < until
        app.processEvents()
        time.sleep(.01)
term.start_process([sys.executable, '-u', '-c',
                    'print("planted"); print("growing-"+input()); input()'], cwd=sys.argv[1])
wait(lambda: term.is_running() and not term.is_starting() and "planted" in ''.join(term.screen.display))
print("PID", term._backend._child_pid, flush=True)
ui.enable_persistence(win, term, term._backend)
wait(lambda: ui.managed_backend(term) is not None)
term.cleanup()
os._exit(0)
'''
    result = subprocess.run([sys.executable, '-c', code, home], cwd=os.path.dirname(h.__file__),
                            timeout=30, capture_output=True, text=True, check=True,
                            env=dict(os.environ, QT_QPA_PLATFORM='offscreen', STELLAR_DATA_DIR=home))
    pid = int(next(s for s in result.stdout.splitlines() if s.startswith('PID ')).split()[1])
    wait(lambda: any(not s.get('attached', True) for s in h.sessions()))
    info, = h.sessions()
    b = h.ManagedBackend(sid=info['id'])
    assert b.start([], home, 80, 24), b.start_error
    try:
        assert b._child_pid == pid
        assert 'planted' in ''.join(restore(b.initial, 80, 24)[0].display)
        output = bytearray()
        b.on_output = output.extend
        b.listen()
        assert b.write(b'oak\r')
        wait(lambda: b'growing-oak' in output)
    finally:
        b.stop()


@pytest.mark.skipif(os.name == 'nt', reason='Unix PTY byte handoff')
@pytest.mark.parametrize('parse_in_reader', [True, False])
def test_split_handoff_mid_sequence(home, monkeypatch, parse_in_reader):
    from main_window import MainWindow
    from terminal_widget import TerminalWidget
    from unittest.mock import patch
    import session_ui as ui
    import pane_layout
    app = application()
    monkeypatch.setattr(TerminalWidget, 'PARSE_ON_READER_THREAD', parse_in_reader)
    win = MainWindow()
    win.show()
    app.processEvents()
    with patch.object(win, '_start_split_process'):
        win._split_current_tab()
    other, term = pane_layout.workspace_panes(win.tab_widget.widget(0))
    errors = []
    monkeypatch.setattr(ui.QMessageBox, 'warning', lambda *args: errors.append(args[-1]))
    monkeypatch.setattr(ui, 'choose', lambda *args: 0)
    code = r'''
import os, tty
tty.setraw(0)
os.write(1, b"grove\x1b[?1049h\x1b[Hleaf\x1b[32m\xe6")
os.read(0, 1)
os.write(1, b"\xa0\x91\x1b[0m")
os.read(0, 1)
os.write(1, b"\x1b[?1049l")
'''
    try:
        other.start_process([sys.executable, '-c', 'input()'], cwd=home)
        term.start_process([sys.executable, '-u', '-c', code], cwd=home)
        wait(lambda: other.is_running() and 'leaf' in ''.join(term.screen.display), app)
        untouched = other._backend
        pid = term._backend._child_pid
        from PyQt6.QtWidgets import QMenu
        menu = QMenu(win)
        ui.populate(menu, win, term=other, panes=[other, term])
        actions = menu.actions()[0].menu().actions()
        assert len(actions) == 2
        actions[1].trigger()
        wait(lambda: not term._switching_host, app)
        assert not errors, errors
        assert term._backend._child_pid == pid and term._backend.ttl == 0
        assert other._backend is untouched and not ui.managed_backend(other)
        assert term._backend.write(b'x')
        wait(lambda: 'leaf树' in ''.join(term.screen.display), app)
        assert 'leaf树' in ''.join(h.request(term._backend.sid, 'preview')['lines'])
        sid = term._backend.sid
        assert term._backend.write(b'x')
        wait(lambda: not term.is_running() and 'grove' in ''.join(term.screen.display), app)
        wait(lambda: win.tab_widget.tabIcon(0).isNull(), app)
        wait(lambda: any(row['id'] == sid and row['outcome'] == 'completed'
                         for row in h.recent_exits()), app)
    finally:
        term.stop_process()
        other.stop_process()
        win.hide()
        win.deleteLater()
        app.processEvents()


def test_ordinary_owner_uses_capacity_only_while_persistent(home, monkeypatch):
    import app_config
    monkeypatch.setattr(app_config, 'read_config', lambda: {'session_limit': 1})
    other = launch(home)
    b = h.ManagedBackend(ordinary=True, tray=False)
    try:
        assert b.start([sys.executable, '-c', 'input()'], home, 80, 24)
        b.listen()
        pid = b._child_pid
        assert [row['id'] for row in h.sessions()] == [other.sid]
        with pytest.raises(OSError, match="limit"):
            b.set_persistence(0)
        assert b.is_running and not b.keep
        other.set_persistence(None)
        assert not list(h.sessions())
        b.set_persistence(7200)
        assert h.request(b.sid, 'status')['pid'] == pid
        b.stop(detach=True)
        wait(lambda: not h.request(b.sid, 'status')['attached'])
        assert h.request(b.sid, 'status')['ttl'] == 7200
    finally:
        b.stop()
        other.stop()


def test_legacy_host_never_receives_unknown_toggle(monkeypatch):
    b = h.ManagedBackend()
    monkeypatch.setattr(b, 'transmit', lambda packet: pytest.fail(repr(packet)))
    with pytest.raises(OSError):
        b.set_persistence(7200)


def test_background_tab_menu_switches_only_clicked_process(home, monkeypatch):
    from PyQt6.QtTest import QTest
    from PyQt6.QtCore import Qt, QTimer
    from PyQt6.QtWidgets import QDialog, QMenu
    from main_window import MainWindow
    import session_ui as ui
    app = application()
    win = MainWindow()
    win.show()
    first = win.terminal
    win._add_new_tab(tab_cwd=home)
    second = win.terminal
    errors = []
    monkeypatch.setattr(ui.QMessageBox, 'warning', lambda *args: errors.append(args[-1]))

    # Clicking the menu enters a nested event loop. Keep a separate timer
    # for the duration dialog so a slow popup cannot consume its only click.
    popup = QTimer(win)
    duration = QTimer(win)
    watchdog = QTimer(win)
    watchdog.setSingleShot(True)

    def click_top_action():
        menu = app.activePopupWidget()
        if not isinstance(menu, QMenu) or not menu.isVisible() or not menu.actions():
            return
        popup.stop()
        if keep:
            duration.start(30)
        QTest.mouseClick(menu, Qt.MouseButton.LeftButton,
                         pos=menu.actionGeometry(menu.actions()[0]).center())

    def confirm_duration():
        dialog = app.activeModalWidget()
        if (isinstance(dialog, QDialog) and dialog.parent() is win
                and dialog.windowTitle() == ui.heading() and dialog.isVisible()):
            duration.stop()
            dialog.accept()

    def timeout():
        errors.append("Timed out waiting for tab menu or persistence duration")
        for widget in (app.activeModalWidget(), app.activePopupWidget()):
            if widget is not None:
                widget.close()

    popup.timeout.connect(click_top_action)
    duration.timeout.connect(confirm_duration)
    watchdog.timeout.connect(timeout)

    try:
        for term in (first, second):
            term.start_process([sys.executable, '-c', 'input()'], cwd=home)
        wait(lambda: all(t.is_running() and not t.is_starting() for t in (first, second)), app)
        pid = first._backend._child_pid
        untouched = second._backend
        for keep in (True, False):
            bar = win.tab_widget.tabBar()
            watchdog.start(8000)
            popup.start(50)
            try:
                bar.customContextMenuRequested.emit(bar.tabRect(0).center())
            finally:
                for timer in (popup, duration, watchdog):
                    timer.stop()
            wait(lambda: not getattr(first, '_switching_host', False), app)
            assert not errors, errors
            assert bool(ui.managed_backend(first)) == keep
            assert win.tab_widget.currentIndex() == 1
            assert first._backend._child_pid == pid
            assert second._backend is untouched and not ui.managed_backend(second)
    finally:
        first.stop_process()
        second.stop_process()
        win.hide()
        win.deleteLater()
        app.processEvents()


@pytest.mark.skipif(os.name == 'nt', reason='Unix PTY handoff under continuous output')
def test_promotion_during_output_preserves_sequence(home, monkeypatch):
    import re
    from main_window import MainWindow
    import session_ui as ui
    app = application()
    win = MainWindow()
    win.show()
    term = win.terminal
    errors = []
    monkeypatch.setattr(ui.QMessageBox, 'warning', lambda *args: errors.append(args[-1]))
    monkeypatch.setattr(ui, 'choose', lambda *args: 1800)
    received = []
    term._api_output_enabled = True
    term.raw_output_received.connect(received.append)
    code = """
import time
start = time.monotonic()
for counter in range(500):
    print('oak-%03d.' % counter)
    # Pace against a clock so scheduler delays do not accumulate 500 times.
    delay = start + (counter + 1) * .002 - time.monotonic()
    if delay > 0:
        time.sleep(delay)
print('finished')
input()
"""
    try:
        term.start_process([sys.executable, '-u', '-c', code], cwd=home)
        wait(lambda: 'oak-010.' in ''.join(received), app)
        ui.enable_persistence(win, term, term._backend)
        wait(lambda: not term._switching_host, app)
        assert not errors, errors
        assert ui.managed_backend(term)
        wait(lambda: 'finished' in ''.join(received), app)
        assert list(map(int, re.findall(r'oak-(\d+)\.', ''.join(received)))) == list(range(500))
    finally:
        term.stop_process()
        win.hide()
        win.deleteLater()
        app.processEvents()


@pytest.mark.parametrize('legacy', [False, True])
def test_host_start_survives_early_background_refresh(home, monkeypatch, legacy):
    """A status refresh can win the first socket connection before the owner."""
    backend = h.ManagedBackend(title='Seasons', tray=False)
    spawn = h.spawn
    replies = []
    if legacy:
        # Previously running GUIs send the attach request directly.
        send = h.send
        def legacy_send(channel, payload):
            if payload.get('op') != 'launch':
                send(channel, payload)
        monkeypatch.setattr(h, 'send', legacy_send)

    def refresh_first(args):
        child = spawn(args)
        def refresh():
            try:
                replies.append(h.request(backend.sid, 'metrics'))
            except h.ERRORS:
                return child.poll() is not None
            return True
        wait(refresh)
        assert not list(h.sessions())
        return child

    monkeypatch.setattr(h, 'spawn', refresh_first)
    try:
        assert backend.start([sys.executable, '-c', 'input()'], home, 80, 24), backend.start_error
        backend.listen()
        assert replies and replies[0].get('starting')
        assert h.request(backend.sid, 'status')['pid'] == backend._child_pid
    finally:
        backend.stop()


@pytest.mark.skipif(os.name == 'nt', reason='Unix PTY transfer')
@pytest.mark.parametrize('phase', ['prepare', 'commit'])
def test_close_during_promotion_releases_host_and_leaves_replacement_alone(home, monkeypatch, phase):
    import threading
    from main_window import MainWindow
    import session_ui as ui

    app = application()
    win = MainWindow()
    win.show()
    term = win.terminal
    errors = []
    reached, proceed = threading.Event(), threading.Event()
    monkeypatch.setattr(ui.QMessageBox, 'warning', lambda *args: errors.append(args[-1]))
    monkeypatch.setattr(ui, 'choose', lambda *args: 1800)
    operation = 'prepare' if phase == 'prepare' else 'start'
    original = getattr(h.ManagedBackend, operation)

    def pause(backend, *args, **kw):
        result = original(backend, *args, **kw)
        reached.set()
        assert proceed.wait(10)
        return result

    monkeypatch.setattr(h.ManagedBackend, operation, pause)
    try:
        term.start_process([sys.executable, '-u', '-c', 'print("pear");input()'], cwd=home)
        wait(lambda: 'pear' in ''.join(term.screen.display), app)
        ui.enable_persistence(win, term, term._backend)
        wait(reached.is_set, app)
        term.stop_process()
        term.start_process([sys.executable, '-u', '-c', 'print("birch");print("leaf-"+input());input()'], cwd=home)
        replacement = term._backend
        proceed.set()
        wait(lambda: not term._switching_host and 'birch' in ''.join(term.screen.display), app)
        assert not errors, errors
        assert term._backend is replacement and replacement.write(b'42\r')
        wait(lambda: 'leaf-42' in ''.join(term.screen.display), app)
        wait(lambda: not list(h.directory().glob('*.key')), app, timeout=3)
    finally:
        proceed.set()
        term.stop_process()
        win.hide()
        win.deleteLater()
        app.processEvents()


@pytest.mark.skipif(os.name == 'nt', reason='Unix PTY handoff')
def test_promotion_follows_moved_pane_and_retries_after_lost_connection(home, monkeypatch):
    from main_window import MainWindow
    import session_ui as ui
    import threading
    app = application()
    first, second = MainWindow(), MainWindow()
    first.show()
    second.show()
    term = first.terminal
    errors = []
    monkeypatch.setattr(ui.QMessageBox, 'warning', lambda *args: errors.append(args[-1]))
    monkeypatch.setattr(ui, 'choose', lambda *args: 1800)
    launch = h.ManagedBackend.start
    reached, proceed = threading.Event(), threading.Event()

    def interrupted(self, *args, **kwargs):
        result = launch(self, *args, **kwargs)
        self.channel.close()
        return result

    def transferring(self, *args, **kwargs):
        result = launch(self, *args, **kwargs)
        reached.set()
        assert proceed.wait(10)
        return result

    try:
        term.start_process([sys.executable, '-u', '-c', 'print("sprout");print("branch-"+input());input()'],
                           cwd=home)
        wait(lambda: 'sprout' in ''.join(term.screen.display), app)
        old = term._backend
        pid = old._child_pid
        monkeypatch.setattr(h.ManagedBackend, 'start', interrupted)
        ui.enable_persistence(first, term, old)
        wait(lambda: not term._switching_host, app)
        assert errors and term._backend is old
        assert old.write(b'9\r')
        wait(lambda: 'branch-9' in ''.join(term.screen.display), app)
        errors.clear()
        first._add_new_tab(tab_name='Meadow')
        monkeypatch.setattr(h.ManagedBackend, 'start', transferring)
        ui.enable_persistence(first, term, old)
        wait(reached.is_set, app)
        moved = second._adopt_tab_from(first, first._find_tab_of_terminal(term))
        proceed.set()
        wait(lambda: not term._switching_host, app)
        assert not errors, errors
        assert ui.managed_backend(term)._child_pid == pid
        assert not second.tab_widget.tabIcon(moved).isNull()
        assert first.tab_widget.tabIcon(0).isNull()
        ui.end_on_close(second, term, term._backend)
        assert second.tab_widget.tabIcon(moved).isNull()
    finally:
        proceed.set()
        term.stop_process()
        for win in (first, second):
            win.hide()
            win.deleteLater()
        app.processEvents()


@pytest.mark.parametrize('reader_thread', [False, True])
def test_reattach_alerts_only_for_new_main_screen_output(home, monkeypatch, reader_thread):
    from main_window import MainWindow
    from terminal_widget import TerminalWidget
    from PyQt6.QtTest import QTest
    from utils import get_config_path

    monkeypatch.setenv('STELLAR_DATA_DIR', home)
    monkeypatch.setattr(MainWindow, 'CONFIG_FILE', get_config_path())
    monkeypatch.setattr(TerminalWidget, '_ALERT_COMPILED', [])
    app = application()
    win = MainWindow()
    win.show()
    app.processEvents()
    assert [p for p, _ in TerminalWidget._ALERT_COMPILED] == MainWindow.DEFAULT_ALERT_PATTERNS
    monkeypatch.setattr(TerminalWidget, 'PARSE_ON_READER_THREAD', reader_thread)
    monkeypatch.setattr('main_window.play_notify_sound', lambda *_: None)
    term = win.terminal
    hits = []
    term.alert_matched.connect(hits.append)
    win._add_new_tab(tab_name='Garden')
    backend = h.ManagedBackend(title='Plants', tray=False)
    program = r'''
import os, sys
if os.name == 'nt':
    # A Windows console program must opt into virtual terminal processing
    # before writing the alternate-screen controls.
    import ctypes, msvcrt
    from ctypes import wintypes
    kernel = ctypes.WinDLL('kernel32', use_last_error=True)
    sys.stdout = open('CONOUT$', 'w', buffering=1)
    handle = wintypes.HANDLE(msvcrt.get_osfhandle(sys.stdout.fileno()))
    mode = wintypes.DWORD()
    if not kernel.GetConsoleMode(handle, ctypes.byref(mode)):
        raise ctypes.WinError(ctypes.get_last_error())
    if not kernel.SetConsoleMode(handle, mode.value | 0x5):
        raise ctypes.WinError(ctypes.get_last_error())
print("ready")
input()
for _ in range(52):
    print("ok\r\n" * 99 + "ok")
print("FAILED archived")
input()
print("\x1b[?1049hFAILED preview")
input()
print("\x1b[?1049lFAILED_COUNT=0")
input()
sys.stdout.write("FAILED")
sys.stdout.flush()
input()
'''
    try:
        interpreter = sys._base_executable if os.name == 'nt' else sys.executable
        assert backend.start([interpreter, '-u', '-c', program], home, 80, 24)
        backend.listen()
        sid = backend.sid
        # Wait for the actual console to accept input before detaching it.
        wait(lambda: 'ready' in str(h.request(sid, 'preview')), app)
        assert backend.write(b'go\r')
        backend.stop(detach=True)
        wait(lambda: not h.request(sid, 'status')['attached'], app)
        try:
            wait(lambda: 'archived' in str(h.request(sid, 'preview')), app, timeout=15)
        except AssertionError:
            frame = h.request(sid, 'probe')['screen']
            pytest.fail(f"Missing archive marker after {len(frame['history'])} lines: "
                        f"{h.request(sid, 'preview')['lines'][-4:]}")
        term.start_process([], cwd=home, managed=dict(sid=sid))
        wait(lambda: term.is_running() and not term.is_starting(), app)
        assert term._get_history_count() >= 5000
        output = []
        term._api_output_enabled = True
        term.raw_output_received.connect(output.append)
        assert term._backend.write(b'next\r')
        wait(lambda: 'preview' in str(term.screen.display), app)
        assert term.screen._in_alt_screen
        print('Console entry', repr(output), hits)
        output.clear()
        assert term._backend.write(b'next\r')
        wait(lambda: 'FAILED_COUNT' in str(term.screen.display), app)
        QTest.qWait(180)
        print('Console return', repr(output), hits)
        assert not term.screen._in_alt_screen and not hits, output
        assert win._tab_badge_color(0) is None
        assert term._backend.write(b'next\r')
        wait(lambda: win._tab_badge_color(0) == '#ef4444', app)
        assert hits == [r'\bFAILED\b']
        assert win._nav_attention_terms[term] == 'alert'
        win.tab_widget.setCurrentIndex(0)
        win._acknowledge_view(term)
        assert term not in win._nav_attention_terms
        assert win._tab_badge_color(0) is None
    finally:
        term.stop_process()
        backend.stop()
        win._force_closing = True
        win.close()
        win.deleteLater()


@pytest.mark.parametrize('patterns, enabled', [([], True), (['sprout'], True), (['sprout'], False)])
def test_output_alert_upgrade_and_restart(home, monkeypatch, patterns, enabled):
    from main_window import MainWindow
    from terminal_widget import TerminalWidget
    from utils import get_config_path

    monkeypatch.setenv('STELLAR_DATA_DIR', home)
    path = get_config_path()
    monkeypatch.setattr(MainWindow, 'CONFIG_FILE', path)
    monkeypatch.setattr(TerminalWidget, '_ALERT_COMPILED', [])
    monkeypatch.setattr(TerminalWidget, 'ALERT_RULES_ENABLED', True)
    monkeypatch.setattr('main_window.play_notify_sound', lambda *_: None)
    path.write_text(json.dumps(dict(output_alert_patterns=patterns, output_alert_enabled=enabled)))
    app = application()
    for _ in range(2):
        TerminalWidget.set_output_alert_rules(['unused'], not enabled)
        win = MainWindow()
        try:
            term = win.terminal
            hits = []
            term.alert_matched.connect(hits.append)
            term._on_output(b'FAILED test\r\n')
            term._on_output(b'sprout\r\n')
            expected = patterns or MainWindow.DEFAULT_ALERT_PATTERNS
            assert [p for p, _ in TerminalWidget._ALERT_COMPILED] == expected
            assert hits == ((patterns or [r'\bFAILED\b']) if enabled else [])
            win._save_config()
            saved = json.loads(path.read_text(encoding='utf-8'))
            assert saved['output_alert_patterns'] == expected
            assert saved['output_alert_enabled'] is enabled
        finally:
            win._force_closing = True
            win.close()
            win.deleteLater()
            app.processEvents()


def test_restored_cells_share_glyphs_only_within_one_snapshot_style():
    def roundtrip(color):
        screen, stream = new_screen(24, 3)
        stream.feed((f"\x1b[{color}mAA林\x1b[0mA\r\n") * 9)
        data = json.loads(json.dumps(snapshot(screen)))
        restored, _ = restore(data, 24, 3)
        assert json.loads(json.dumps(snapshot(restored))) == data
        first, second = list(restored.history.top)[:2]
        assert first[0] is second[1]
        assert first[2] is second[2]
        assert first[4].fg == "default"
        return first[0].fg

    assert roundtrip(32) == "green"
    assert roundtrip(31) == "red"
