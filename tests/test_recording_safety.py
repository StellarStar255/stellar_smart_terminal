"""Live terminal echo, final save recovery and cross-window History deletion."""
import json
import os
import sys
from threading import Event
from unittest.mock import patch

import pytest

os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')
from PyQt6.QtCore import QEvent, Qt
from PyQt6.QtTest import QTest
from PyQt6.QtWidgets import QApplication, QFileDialog

from history_dialog import HistoryDialog
from i18n import t
from main_window import MainWindow
from message_box import MessageBox
from session_manager import SessionManager

B = MessageBox.StandardButton


@pytest.fixture(scope='module')
def app():
    return QApplication.instance() or QApplication([])


@pytest.fixture
def window(app, tmp_path):
    w = MainWindow()
    w.session_manager.sessions_dir = tmp_path
    w.show()
    app.processEvents()
    yield w
    w._force_closing = True
    w.close()
    w.deleteLater()
    app.sendPostedEvents(None, QEvent.Type.DeferredDelete)
    app.processEvents()


def wait_for(condition):
    for _ in range(250):
        QTest.qWait(20)
        if condition():
            return
    pytest.fail('condition did not become true')


def start(w):
    with patch.object(w.terminal, 'is_running', return_value=True):
        w._toggle_terminal_recording()
    return w.session_manager.current_session


@pytest.mark.skipif(os.name == 'nt', reason='POSIX canonical line editing')
def test_real_pty_hidden_input_and_start_boundary(window, tmp_path):
    term = window.terminal
    child = """import getpass
print('READY', flush=True)
first = input()
print('NEXT',flush=True)
second = input()
print('ACCEPTED', second, flush=True)
print('COUNT',len(getpass.getpass('HIDDEN: ')),flush=True)
input()
"""
    term.start_process([sys.executable, '-u', '-c', child], cwd=str(tmp_path))
    wait_for(lambda: 'READY' in term.get_content())
    QTest.keyClicks(term, 'orchard')
    wait_for(lambda: 'orchard' in term.get_content())
    window._toggle_terminal_recording()
    manager = window.session_manager
    sid = manager.current_session.session_id
    QTest.keyClicks(term, 'tree')
    wait_for(lambda: 'orchardtree' in term.get_content())
    QTest.keyClick(term, Qt.Key.Key_Return)
    wait_for(lambda: 'NEXT' in term.get_content())
    QTest.keyClicks(term, 'lemon')
    wait_for(lambda: 'lemon' in term.get_content())
    ctrl = Qt.KeyboardModifier.MetaModifier if sys.platform == 'darwin' else Qt.KeyboardModifier.ControlModifier
    QTest.keyClick(term, Qt.Key.Key_U, ctrl)
    QTest.keyClicks(term, 'plum')
    wait_for(lambda: 'plum' in term.get_content())
    QTest.keyClick(term, Qt.Key.Key_Return)
    wait_for(lambda: 'HIDDEN:' in term.get_content())
    term._paste_text_value('violet')
    QTest.keyClick(term, Qt.Key.Key_Return)
    wait_for(lambda: 'COUNT 6' in term.get_content())
    window._stop_terminal_recording()
    manager.flush()
    saved = manager.load_session(sid)
    assert [entry.content for entry in saved.entries if entry.type == 'input'] == ['tree', 'plum']
    raw = (tmp_path / (sid + '.json')).read_text()
    assert 'violet' not in raw and 'orchard' not in raw


@pytest.mark.parametrize('recovery', ['retry', 'copy', 'close'])
def test_failed_save_is_recoverable(window, tmp_path, recovery):
    manager = window.session_manager
    earlier = start(window)
    window.terminal.output_recorded.emit('earlier')
    window._stop_terminal_recording()
    manager.flush()
    window._check_record_saves()
    session = start(window)
    window.terminal.output_recorded.emit('latest')
    entered, release = Event(), Event()

    def fail(*_):
        entered.set()
        assert release.wait(5)
        raise OSError('simulated full disk')

    with patch.object(manager, '_write_session_data', fail):
        window._stop_terminal_recording()
        try:
            assert entered.wait(2)
            QTest.qWait(200)
            assert window.statusbar.currentMessage() == t('history.saving')
        finally:
            release.set()
        wait_for(lambda: not manager.final_saves)
    sid = session.session_id
    assert sid in window.statusbar.currentMessage()
    assert manager.load_session(sid) is None
    assert sid in manager.failed_recordings()
    if recovery == 'close':
        with patch.object(MessageBox, 'exec', return_value=B.Cancel):
            assert not window.close()
        assert sid in manager.failed_recordings()
        with patch.object(MessageBox, 'exec', return_value=B.Retry):
            assert window._finish_recording_saves(can_cancel=True)
        assert manager.load_session(sid).entries[0].content == 'latest'
        return
    dialog = HistoryDialog(manager, window)
    window._history_dialog = dialog
    dialog.recovery_started.connect(window._record_save_timer.start)
    dialog.show()
    try:
        wait_for(lambda: dialog.table.rowCount() == 1)
        assert dialog._row_session_id(0) == earlier.session_id
        assert dialog.recovery_row.isVisible()
        if recovery == 'retry':
            dialog.retry_btn.click()
        else:
            path = tmp_path / 'copies' / 'orchard.json'
            path.parent.mkdir()
            with patch.object(QFileDialog, 'getSaveFileName', return_value=(str(path), '')):
                dialog.save_copy_btn.click()
        wait_for(lambda: not manager.final_saves)
        assert not manager.failed_recordings() and not dialog.recovery_row.isVisible()
        if recovery == 'retry':
            assert manager.load_session(sid).entries[0].content == 'latest'
            assert window.statusbar.currentMessage() == t('history.recording_saved')
        else:
            assert json.loads(path.read_text())['entries'][0]['content'] == 'latest'
            assert str(path) in window.statusbar.currentMessage()
    finally:
        window._history_dialog = None
        dialog.close()


def test_active_delete_from_another_window_during_autosave(window, tmp_path):
    manager = window.session_manager
    session = start(window)
    sid = session.session_id
    window.terminal.output_recorded.emit('first')
    manager.auto_save()
    manager.flush()
    window._add_new_tab()
    other = SessionManager()
    other.sessions_dir = tmp_path
    dialog = HistoryDialog(other)
    dialog.show()
    entered, release = Event(), Event()
    original_dump = json.dump

    def hold(*args, **kwargs):
        original_dump(*args, **kwargs)
        entered.set()
        assert release.wait(5)

    try:
        wait_for(lambda: dialog.table.rowCount() == 1)
        dialog.table.selectRow(0)
        with patch.object(MessageBox, 'question', return_value=B.No) as ask:
            dialog._delete_session()
            assert ask.call_args.args[2] == t('history.stop_delete', id=sid)
        assert manager.current_session is session and manager.load_session(sid)
        assert not other.delete_session(sid)
        window._recording_terminal.output_recorded.emit('second')
        with patch('session_manager.json.dump', hold), patch.object(MessageBox, 'question', return_value=B.Yes):
            manager.auto_save()
            assert entered.wait(2)
            dialog._delete_session()
            assert not manager.current_session and window._recording_terminal is None
            assert not window.auto_save_timer.isActive()
            assert session not in window.tab_sessions.values()
            release.set()
            manager.flush()
        assert other.load_session(sid) is None
        assert not list(tmp_path.glob('.session_*'))
        wait_for(lambda: dialog.table.rowCount() == 0)
    finally:
        release.set()
        dialog.close()
        other.shutdown(wait=True)


@pytest.mark.parametrize('sequence, expected', [
    (['lemon', 'ctrl-u', 'fig'], 'fig'),
    # Windows and Linux reserve Ctrl+W for closing a tab. Use the terminal's
    # backspace key there and exercise physical Ctrl+W on macOS.
    (['pick red', *(['ctrl-w'] if sys.platform == 'darwin' else ['backspace'] * 3), 'pear'], 'pick pear'),
    (['ble', 'left', 'u'], 'blue'),
    (['apple', 'home', 'delete', 'P', 'end', 'backspace'], 'Pppl'),
    (['fruit', 'ctrl-a', 'ctrl-k', 'lime'], 'lime'),
    (['mint', 'left', 'ctrl-k', 'e'], 'mine'),
])
def test_verified_line_edits(window, sequence, expected):
    from types import SimpleNamespace
    term = window.terminal
    ctrl = Qt.KeyboardModifier.MetaModifier if sys.platform == 'darwin' else Qt.KeyboardModifier.ControlModifier
    navigation = {'left': Qt.Key.Key_Left, 'home': Qt.Key.Key_Home, 'end': Qt.Key.Key_End,
                  'backspace': Qt.Key.Key_Backspace, 'delete': Qt.Key.Key_Delete}
    fake = SimpleNamespace(is_running=True, write=lambda data: True)
    with patch.object(term, '_backend', fake):
        session = start(window)
        for action in sequence:
            if action.startswith('ctrl-'):
                QTest.keyClick(term, getattr(Qt.Key, 'Key_' + action[-1].upper()), ctrl)
            elif action in navigation:
                QTest.keyClick(term, navigation[action])
            else:
                QTest.keyClicks(term, action)
        assert term.input_buffer == expected
        term._on_output(expected.encode())
        QTest.keyClick(term, Qt.Key.Key_Return)
        window._stop_terminal_recording()
    window.session_manager.flush()
    assert [e.content for e in session.entries if e.type == 'input'] == [expected]


def test_unconfirmed_input_channels_are_omitted(window):
    from types import SimpleNamespace
    term = window.terminal
    with patch.object(term, '_backend', SimpleNamespace(is_running=True, write=lambda data: True)):
        session = start(window)
        term._commit_ime_text('紫罗兰')
        term.send_text('\r')
        term.send_text('violet\r')
        term._execute_commands(['daisy'])
        term._paste_text_value('garden')
        term._on_output(b'******')
        QTest.keyClick(term, Qt.Key.Key_Return)
        window._stop_terminal_recording()
    window.session_manager.flush()
    assert not [e for e in session.entries if e.type == 'input']
    assert '******' in ''.join(e.content for e in session.entries)


def test_delete_while_finishing_and_unlink_error(window, tmp_path):
    manager = window.session_manager
    session = start(window)
    sid = session.session_id
    window.terminal.output_recorded.emit('first')
    manager.auto_save()
    manager.flush()
    with patch('pathlib.Path.unlink', side_effect=PermissionError('read only')):
        with pytest.raises(PermissionError):
            manager.delete_session(sid, stop_active=True)
    assert manager.current_session is session
    assert not manager.was_discarded(sid)
    entered, release = Event(), Event()
    original = manager._write_session_data

    def wait(data, key):
        entered.set()
        assert release.wait(5)
        return original(data, key)

    other = SessionManager()
    other.sessions_dir = tmp_path
    try:
        with patch.object(manager, '_write_session_data', wait):
            window._stop_terminal_recording()
            assert entered.wait(2)
            assert other.delete_session(sid)
            release.set()
            manager.flush()
        window._check_record_saves()
        assert other.load_session(sid) is None
        assert window.statusbar.currentMessage() not in (t('history.recording_saved'), t('history.saving'))
    finally:
        release.set()
        other.shutdown(wait=True)
