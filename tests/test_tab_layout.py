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


def test_missing_recent_does_not_hide_older_tab(window, tmp_path):
    win, starts = window
    win._close_tab(0)
    win._add_new_tab(tab_name='Later', tab_cwd=str(tmp_path / 'missing'))
    win._close_tab(0)
    win._reopen_tab()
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
        button.click()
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
