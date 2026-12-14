import pytest
from PyQt6.QtCore import QEvent, Qt
from PyQt6.QtWidgets import QApplication
from PyQt6.QtTest import QTest

from main_window import MainWindow
from terminal_widget import TerminalWidget
import tab_layout


_start_process = TerminalWidget.start_process


@pytest.fixture
def window(monkeypatch, tmp_path):
    global app
    app = QApplication.instance() or QApplication([])
    starts = []
    monkeypatch.setattr(TerminalWidget, 'start_process',
                        lambda term, command, **kwargs: starts.append((term, command, kwargs)))
    win = MainWindow()
    win.show()
    win.tab_cwds[0] = str(tmp_path)
    win.terminal.set_working_dir(str(tmp_path))
    app.processEvents()
    yield win, starts
    win._force_closing = True
    win.close()
    win.deleteLater()
    app.sendPostedEvents(None, QEvent.Type.DeferredDelete)
    app.processEvents()


def wait_layout(win):
    for _ in range(150):
        if not getattr(win, '_checking_layout', False) and not getattr(win, '_layout_launcher', None):
            return
        QTest.qWait(20)
    raise AssertionError('layout operation did not finish')


def test_reopen_nested(window, tmp_path):
    win, starts = window
    win._split_current_tab()
    win._split_vertical_current_terminal()
    win.terminal.set_split_label('Pear')
    win.tab_widget.setTabText(0, 'Plants')
    QTest.qWait(60)
    saved = tab_layout.capture_tab(win, 0)
    assert len(list(tab_layout.leaves(saved['tree']))) == 3
    starts.clear()
    win._close_tab(0)
    assert win.tab_widget.count() == 0
    win._reopen_tab()
    wait_layout(win)
    assert win.tab_widget.tabText(0) == 'Plants'
    assert len(starts) == 3
    assert all(not args['preset_commands'] for _, _, args in starts)
    assert win.terminal.get_split_label() == 'Pear'
    assert win.tab_splitters[0].orientation() == Qt.Orientation.Horizontal
    assert win.tab_splitters[0].widget(1).orientation() == Qt.Orientation.Vertical
    assert not win._closed_tabs


def test_missing_directory_leaves_tab_in_history(window, tmp_path):
    win, starts = window
    win.terminal.set_working_dir(str(tmp_path / 'missing'))
    win._close_tab(0)
    win._reopen_tab()
    wait_layout(win)
    assert not starts and len(win._closed_tabs) == 1
    (tmp_path / 'missing').mkdir()
    win._reopen_tab()
    wait_layout(win)
    assert starts[0][2]['cwd'] == str(tmp_path / 'missing')


def test_template_save_confirm_and_open(window, monkeypatch, tmp_path):
    import app_config
    import workspace_templates as templates
    from PyQt6.QtCore import QTimer
    from PyQt6.QtWidgets import QLineEdit, QDialogButtonBox

    monkeypatch.setattr(app_config, 'get_config_path', lambda: tmp_path / 'settings.json')
    win, starts = window
    win._split_current_tab()
    win._add_new_tab(tab_name="Field", tab_cwd=str(tmp_path))
    win.tab_widget.setCurrentIndex(0)
    starts.clear()

    def fill():
        dialog = QApplication.activeModalWidget()
        fields = dialog.findChildren(QLineEdit)
        fields[0].setText("Garden")
        fields[1].setText("echo pear")
        dialog.findChild(QDialogButtonBox).button(QDialogButtonBox.StandardButton.Save).click()

    QTimer.singleShot(0, fill)
    templates.save(win)
    data = templates.templates()['Garden']
    assert templates.valid(data)
    assert not templates.valid(dict(data, current=-1))
    assert not templates.valid(dict(data, tabs=[{}]))
    monkeypatch.setattr(templates, 'confirm_preset_run', lambda *args: False)
    templates.launch(win, 'Garden', data)
    wait_layout(win)
    assert not starts and win.tab_widget.count() == 2
    monkeypatch.setattr(templates, 'confirm_preset_run', lambda *args: True)
    templates.launch(win, 'Garden', data)
    wait_layout(win)
    assert win.tab_widget.count() == 4
    assert win.tab_widget.currentIndex() == 2
    assert [args['preset_commands'] for _, _, args in starts] == [('echo pear',), (), ()]
    win._close_tab(2)
    starts.clear()
    win._reopen_tab()
    wait_layout(win)
    assert all(not args['preset_commands'] for _, _, args in starts)
    monkeypatch.setattr(templates, 'confirm', lambda *args: True)
    templates.remove(win, 'Garden')
    assert not templates.templates()


def test_layout_shortcuts_with_terminal_focus(window, activate_test_window):
    from live_search import LiveSearch

    win, starts = window
    win._add_new_tab(tab_name='Pine')
    win._close_tab(1)
    activate_test_window(win)
    win.terminal.setFocus()
    modifiers = Qt.KeyboardModifier.ControlModifier | Qt.KeyboardModifier.ShiftModifier
    QTest.keyClick(win.terminal, Qt.Key.Key_T, modifiers)
    wait_layout(win)
    assert win.tab_widget.count() == 2
    assert win.tab_widget.tabText(1) == 'Pine'
    assert len(starts) == 1
    QTest.keyClick(win.terminal, Qt.Key.Key_F, modifiers)
    QTest.qWait(50)
    search = win.findChild(LiveSearch)
    assert search and search.isVisible()
    search.reject()


def test_template_real_start_and_reopen_without_replay(window, monkeypatch, tmp_path):
    import workspace_templates as templates
    win, _ = window
    monkeypatch.setattr(TerminalWidget, 'start_process', _start_process)
    monkeypatch.setattr(templates, 'confirm_preset_run', lambda *args: True)
    tab = tab_layout.capture_tab(win, 0)
    pane = next(tab_layout.leaves(tab['tree']))
    pane['command'] = 'echo plum >> fruit.txt'
    templates.launch(win, 'Harvest', dict(tabs=[tab], current=0))
    marker = tmp_path / 'fruit.txt'
    for _ in range(200):
        QTest.qWait(25)
        if marker.exists() and marker.stat().st_size:
            break
    assert marker.read_bytes().replace(b'\x00', b'').count(b'plum') == 1
    before = marker.read_bytes()
    win.terminal.stop_process()
    win._close_tab(1)
    win._reopen_tab()
    wait_layout(win)
    QTest.qWait(900)
    assert win.terminal.is_running()
    assert marker.read_bytes() == before


def test_missing_recent_does_not_hide_older_tab(window, tmp_path):
    win, starts = window
    win._close_tab(0)
    win._add_new_tab(tab_name='Later', tab_cwd=str(tmp_path / 'missing'))
    win._close_tab(0)
    win._reopen_tab()
    wait_layout(win)
    assert starts[0][2]['cwd'] == str(tmp_path)
    assert len(win._closed_tabs) == 1 and win._closed_tabs[0]['name'] == 'Later'


def test_recent_menu_opens_selected_entry(window):
    from PyQt6.QtWidgets import QMenu
    win, starts = window
    win.tab_widget.setTabText(0, 'Berry')
    win._close_tab(0)
    win._add_new_tab(tab_name='Lime')
    win._close_tab(0)
    menu = QMenu(win)
    win._fill_closed_tabs(menu)
    assert 'Berry' in menu.actions()[1].text()
    menu.actions()[1].trigger()
    wait_layout(win)
    assert win.tab_widget.tabText(0) == 'Berry'
    assert len(starts) == 1 and win._closed_tabs[-1]['name'] == 'Lime'


def test_template_copy_rename_repair_and_open_new_window(window, tmp_path, monkeypatch):
    import app_config
    import workspace_templates as templates
    from PyQt6.QtCore import QTimer
    from PyQt6.QtWidgets import (QCheckBox, QDialogButtonBox, QFileDialog,
                                 QInputDialog, QPushButton, QTreeWidget)
    from i18n import t
    win, starts = window
    monkeypatch.setattr(app_config, 'get_config_path', lambda: tmp_path / 'settings.json')
    tab = tab_layout.capture_tab(win, 0)
    next(tab_layout.leaves(tab['tree']))['cwd'] = str(tmp_path / 'absent')
    data = dict(tabs=[tab], current=0)
    templates.store(win, 'Pine', data)
    names = iter(['Pear', 'Orange'])
    monkeypatch.setattr(QInputDialog, 'getText', lambda *a, **kw: (next(names), True))
    templates.rename(win, 'Pine', data, True)
    templates.rename(win, 'Pear', data, False)
    assert set(templates.templates()) == {'Pine', 'Orange'}
    monkeypatch.setattr(QFileDialog, 'getExistingDirectory', lambda *a: str(tmp_path))
    disabled = []
    def repair():
        dialog = QApplication.activeModalWidget()
        button = dialog.findChild(QDialogButtonBox).button(QDialogButtonBox.StandardButton.Open)
        disabled.append(not button.isEnabled())
        disabled.append(dialog.findChild(QTreeWidget).topLevelItemCount() == 1)
        next(b for b in dialog.findChildren(QPushButton) if b.text() == t('dir.browse')).click()
        for box in dialog.findChildren(QCheckBox):
            box.setChecked(True)
        def accept_checked():
            if button.isEnabled():
                button.click()
            else:
                QTimer.singleShot(10, accept_checked)
        accept_checked()
    QTimer.singleShot(0, repair)
    templates.preview(win, 'Orange', data)
    assert disabled == [True, True]
    assert len(starts) == 1
    other = starts[0][0].window()
    try:
        assert other is not win and other.tab_widget.count() == 1
        assert not other._closed_tabs and win.tab_widget.count() == 1
        assert templates.templates()['Pine'] != templates.templates()['Orange']
        assert starts[0][2]['cwd'] == str(tmp_path)
    finally:
        other._force_closing = True
        other.close()
        other.deleteLater()


def test_diagnostic_button(window, tmp_path, monkeypatch):
    import app_logging
    from PyQt6.QtWidgets import QDialog, QTreeWidget, QPlainTextEdit
    from i18n import t
    win, _ = window
    path = tmp_path / 'garden.log'
    path.write_text('2026-01-02 11:22:33,100 INFO ui_watchdog: UI heartbeat gap 3.12s '
                    'windows=1 panes=2 prior_output_Bps=71 stack=tree.py:8:grow\n', encoding='utf-8')
    monkeypatch.setattr(app_logging, 'LOG_FILE', path)
    win.diagnostic_btn.click()
    dialog = next(d for d in win.findChildren(QDialog) if d.windowTitle() == t('watch.title'))
    table = dialog.findChild(QTreeWidget)
    for _ in range(100):
        QTest.qWait(10)
        if table.topLevelItemCount():
            break
    assert table.topLevelItem(0).text(4) == '71'
    assert dialog.findChild(QPlainTextEdit).toPlainText() == 'tree.py:8:grow'
    dialog.close()


def test_edit_template_keeps_original_until_saved(window, monkeypatch, tmp_path):
    import app_config
    import workspace_templates as templates
    from PyQt6.QtCore import QTimer
    from PyQt6.QtWidgets import QDialogButtonBox, QLineEdit

    monkeypatch.setattr(app_config, 'get_config_path', lambda: tmp_path / 'settings.json')
    win, starts = window
    data = dict(tabs=[tab_layout.capture_tab(win, 0)], current=0)
    templates.store(win, 'Citrus', data)

    def change():
        dialog = QApplication.activeModalWidget()
        name, command = dialog.findChildren(QLineEdit)
        name.setText('Melon')
        command.setText('echo melon')
        dialog.findChild(QDialogButtonBox).button(QDialogButtonBox.StandardButton.Save).click()

    QTimer.singleShot(0, change)
    templates.edit_template(win, 'Citrus', data)
    saved = templates.templates()
    assert set(saved) == {'Melon'}
    assert next(tab_layout.leaves(saved['Melon']['tabs'][0]['tree']))['command'] == 'echo melon'
    assert 'command' not in next(tab_layout.leaves(data['tabs'][0]['tree']))
    assert not starts


def test_directory_timeout_coalesces_and_ignores_late_reply(window, tmp_path, monkeypatch):
    import threading
    import time
    win, _ = window
    slow = str(tmp_path / 'slow')
    original = tab_layout.os.path.isdir
    seen, results = [], []
    release = threading.Event()

    def check(path):
        if path == slow:
            seen.append(threading.get_ident())
            release.wait(1)
        return original(path)

    monkeypatch.setattr(tab_layout.os.path, 'isdir', check)
    start = time.monotonic()
    tab_layout.check_paths(win, [slow] * 15 + [str(tmp_path)], results.append, timeout=.15)
    QTest.qWait(220)
    release.set()
    assert time.monotonic() - start < .8
    assert len(seen) == 1 and seen[0] != threading.get_ident()
    QTest.qWait(50)
    assert results == [{str(tmp_path): True}]


def test_shared_directory_reply_uses_each_deadline_when_ui_poll_is_delayed(window, tmp_path, monkeypatch):
    import threading
    from types import SimpleNamespace

    win, _ = window
    path = str(tmp_path)
    release = threading.Event()
    started = threading.Event()
    clock = [0.0]
    original = tab_layout.os.path.isdir

    def delayed_check(candidate):
        if candidate == path:
            started.set()
            release.wait(3)
        return original(candidate)

    monkeypatch.setattr(tab_layout, 'time', SimpleNamespace(monotonic=lambda: clock[0]))
    monkeypatch.setattr(tab_layout.os.path, 'isdir', delayed_check)
    early, late = [], []
    first = tab_layout.check_paths(win, [path], early.append, timeout=1)
    second = tab_layout.check_paths(win, [path], late.append, timeout=3)
    try:
        first.timeout.emit()
        assert started.wait(2)
        second.timeout.emit()
        future = tab_layout._probes[path]
        clock[0] = 2.0
    finally:
        release.set()
    future.result(timeout=2)
    # Both UI callbacks run after their deadlines. Only the second request
    # received the shared result in time.
    clock[0] = 4.0
    first.timeout.emit()
    second.timeout.emit()
    assert early == [{}]
    assert late == [{path: True}]


def test_template_batch_cancel_and_retry_only_failed(window, monkeypatch):
    import workspace_templates as templates
    win, starts = window
    tab = tab_layout.capture_tab(win, 0)
    data = dict(tabs=[tab] * 10, current=0)
    templates._launch_checked(win, 'Garden', data, False)
    launcher = win._layout_launcher
    assert len(starts) == launcher.batch_size
    launcher.cancel.click()
    QTest.qWait(120)
    assert len(starts) == 4 and win.tab_widget.count() == 5
    starts.clear()

    def launch(term, *args, **kwargs):
        starts.append(term)
        term._failed_process_start = (['sh'], '.', (), (), ()) if len(starts) == 2 else None

    monkeypatch.setattr(TerminalWidget, 'start_process', launch)
    templates._launch_checked(win, 'Garden', data, False)
    launcher = win._layout_launcher
    for _ in range(100):
        QTest.qWait(10)
        if launcher.retry.isVisible():
            break
    assert len(starts) == 10 and launcher.progress.value() == 10
    launcher.retry.click()
    wait_layout(win)
    assert len(starts) == 11 and starts[-1] is starts[1]


def test_cancel_inside_split_removes_only_unstarted_panes(window):
    import workspace_templates as templates
    win, starts = window
    tab = tab_layout.capture_tab(win, 0)
    node = next(tab_layout.leaves(tab['tree']))
    tab['tree'].update(children=[dict(node, active=(i == 6)) for i in range(8)], sizes=[80] * 8)
    templates._launch_checked(win, 'Plants', dict(tabs=[tab], current=0), False)
    win._layout_launcher.reject()
    assert len(starts) == 4
    assert win.tab_terminals[1] == [term for term, _, _ in starts]
    assert win.active_terminal in win.tab_terminals[1]
    assert win.tab_widget.widget(1).count() == 4


def test_real_template_retry_keeps_successful_shell(window, tmp_path, monkeypatch):
    import os
    import workspace_templates as templates
    if os.name == 'nt':
        pytest.skip('POSIX exec failure')
    win, _ = window
    monkeypatch.setattr(TerminalWidget, 'start_process', _start_process)
    tab = tab_layout.capture_tab(win, 0)
    missing = tmp_path / 'missing-shell'
    shells = iter(['/bin/sh', str(missing)])
    monkeypatch.setattr(tab_layout, 'get_terminal_shell', lambda: next(shells))
    templates._launch_checked(win, 'Orchard', dict(tabs=[tab, tab], current=0), False)
    launcher = win._layout_launcher
    for _ in range(150):
        QTest.qWait(20)
        if launcher.failed and launcher.retry.isVisible():
            break
    first, second = win.tab_terminals[1][0], win.tab_terminals[2][0]
    original = first._backend
    assert first.is_running() and second._failed_process_start and launcher.retry.isVisible()
    missing.symlink_to('/bin/sh')
    launcher.retry.click()
    wait_layout(win)
    assert first.is_running() and first._backend is original and second.is_running()


def test_delayed_first_poll_gives_recent_directory_a_head_start(window, tmp_path, monkeypatch):
    from types import SimpleNamespace
    win, _ = window
    recent, old = str(tmp_path), str(tmp_path / 'unmounted')
    now = [0.]
    monkeypatch.setattr(tab_layout, 'time', SimpleNamespace(monotonic=lambda: now[0]))
    results = []
    timer = tab_layout.check_paths(win, [recent, old], results.append,
                                   priority_groups=[[recent], [old]])
    tab_layout._probes[recent].result(timeout=2)
    now[0] = .25
    assert old not in tab_layout._probes
    timer.timeout.emit()
    assert results == [{recent: True}]


def test_reopen_recent_does_not_probe_older_mount(window, tmp_path, monkeypatch):
    win, _ = window
    old = str(tmp_path / 'unmounted')
    recent = str(tmp_path)
    seen = []
    monkeypatch.setattr(tab_layout.os.path, 'isdir', lambda path: seen.append(path) or True)
    opened = []
    tabs = [dict(tree=dict(cwd=path)) for path in (recent, old)]
    tab_layout.check_tabs(win, tabs, opened.append, first_available=True)
    wait_layout(win)
    assert opened == tabs[:1] and old not in seen


def test_skip_then_open_only_repaired_pane(window, tmp_path, monkeypatch):
    from PyQt6.QtCore import QTimer
    from PyQt6.QtWidgets import QTreeWidget, QPushButton, QDialogButtonBox
    from i18n import t
    import workspace_templates as templates
    win, starts = window
    missing = tmp_path / 'later'
    a = dict(cwd=str(tmp_path), label='Pear', active=False)
    b = dict(cwd=str(missing), label='Lime', active=True, command='echo lime')
    tree = dict(vertical=False, children=[a, b], sizes=[1, 2])
    data = dict(tabs=[dict(name='Garden', tree=tree)], current=0)
    commands = []
    monkeypatch.setattr(templates, 'confirm_preset_run', lambda w, preset, cmds: commands.extend(cmds) or True)
    for retry in (False, True):
        if retry:
            missing.mkdir()

        def choose():
            dialog = QApplication.activeModalWidget()
            button = dialog.findChild(QDialogButtonBox).button(QDialogButtonBox.StandardButton.Open)
            skip = next(b for b in dialog.findChildren(QPushButton) if b.text() == t('layout.skip_missing'))
            if retry:
                dialog.findChild(QTreeWidget).topLevelItem(0).child(0).child(0).setCheckState(0, Qt.CheckState.Unchecked)
            elif skip.isVisible():
                skip.click()
            if button.isEnabled():
                button.click()
            else:
                QTimer.singleShot(20, choose)
        QTimer.singleShot(20, choose)
        templates.preview(win, 'Garden', data)
        wait_layout(win)
        assert len(starts) == 1 + retry
        assert len(commands) == int(retry)
        assert starts[-1][2]['cwd'] == str(missing if retry else tmp_path)
        assert tree['children'] == [a, b] and tree['sizes'] == [1, 2]


def test_slow_newest_tab_keeps_older_fallback(window, tmp_path, monkeypatch):
    import threading
    from types import SimpleNamespace
    # Keep the real workers and fallback timer. Control only the request
    # deadline so runner scheduling cannot consume it before the probe starts.
    clock = [0.0]
    monkeypatch.setattr(tab_layout, 'time', SimpleNamespace(monotonic=lambda: clock[0]))
    win, _ = window
    unavailable, valid = str(tmp_path / 'waiting'), str(tmp_path)
    release = threading.Event()
    fallback = threading.Event()
    original = tab_layout.os.path.isdir

    def check(path):
        if path == unavailable:
            release.wait(8)
        if path == valid:
            fallback.set()
        return original(path)

    monkeypatch.setattr(tab_layout.os.path, 'isdir', check)
    results = []
    try:
        timer = tab_layout.check_paths(win, [unavailable, valid], results.append, timeout=.25,
                                       priority_groups=[[unavailable], [valid]])
        # Simulate an occupied UI thread. The filesystem work must still
        # start on time, but the callback must run on the UI thread.
        assert fallback.wait(3)
        tab_layout._probes[valid].result(timeout=2)
        assert not results
        clock[0] = .4
        timer.timeout.emit()
        assert results == [{valid: True}]
    finally:
        release.set()
