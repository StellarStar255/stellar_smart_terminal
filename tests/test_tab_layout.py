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
    assert not starts and len(win._closed_tabs) == 1
    (tmp_path / 'missing').mkdir()
    win._reopen_tab()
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
    assert not starts and win.tab_widget.count() == 2
    monkeypatch.setattr(templates, 'confirm_preset_run', lambda *args: True)
    templates.launch(win, 'Garden', data)
    assert win.tab_widget.count() == 4
    assert win.tab_widget.currentIndex() == 2
    assert [args['preset_commands'] for _, _, args in starts] == [('echo pear',), (), ()]
    win._close_tab(2)
    starts.clear()
    win._reopen_tab()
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
    QTest.qWait(50)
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
    QTest.qWait(900)
    assert win.terminal.is_running()
    assert marker.read_bytes() == before
