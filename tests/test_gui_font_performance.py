"""GUI 字号切换不能触发应用全局 polish 或内容区的重渲染。"""
import os
from unittest.mock import patch

os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')

import pytest
from PyQt6.QtCore import QEvent, QObject
from PyQt6.QtGui import QPalette
from PyQt6.QtTest import QTest
from PyQt6.QtWidgets import QApplication, QPushButton
from main_window import MainWindow
from appearance_helpers import wait_for_appearance


_app = None  # Keep QApplication alive across test modules.


@pytest.fixture
def windows():
    global _app
    _app = QApplication.instance() or QApplication([])
    app = _app
    wins = [MainWindow(), MainWindow()]
    for w in wins:
        w._gui_font_size = 0
        w._select_combo_value(w.gui_font_spin, 0)
        w._apply_gui_font()
        w.show()
    app.processEvents()
    yield app, wins
    for w in wins:
        w._force_closing = True
        w.close()
        w.deleteLater()
    for _ in range(3):
        app.sendPostedEvents(None, QEvent.Type.DeferredDelete)
        app.processEvents()


def select(w, size):
    w.gui_font_spin.setCurrentIndex(w.gui_font_spin.findData(size))


def test_toolbar_controls_share_height_across_font_and_layout_changes(windows):
    app, (w, _) = windows
    controls = (
        w.preset_combo, w.preset_switch_btn, w.manage_preset_btn, w.start_btn,
        w.start_options, w.stop_btn, w.command_palette.line_edit, w.git_toggle_btn,
        w.split_btn, w.export_btn, w.llm_config_btn, w.phone_btn, w.toolbar_settings_btn,
        w.gui_font_spin, w.opacity_spin, w.lang_combo, w.theme_combo,
        w.working_dir_combo, w.dir_back_btn, w.open_dir_window_btn,
    )
    for pinned, size in ((True, 13), (False, 32), (True, 13)):
        w.pin_row2_checkbox.setChecked(pinned)
        select(w, size)
        wait_for_appearance(w)
        app.processEvents()
        height = w.gui_font_spin.height()
        assert height >= 28
        assert all(control.height() == height for control in controls)
        assert height >= w.command_palette.line_edit.fontMetrics().height() + 6
        assert (w.llm_config_btn.width(), w.toolbar_settings_btn.width()) == (40, 32)


class StyleCounter(QObject):
    def __init__(self):
        super().__init__()
        self.changes = 0

    def eventFilter(self, obj, event):
        if event.type() == QEvent.Type.StyleChange:
            self.changes += 1
        return False


def test_gui_change_keeps_app_style_and_content_untouched(windows):
    app, (a, b) = windows
    # An unrelated top-level widget must not receive a global style invalidation.
    unrelated = QPushButton('unrelated')
    unrelated.show()
    app.processEvents()
    counter = StyleCounter()
    unrelated.installEventFilter(counter)
    original = app.styleSheet()
    with patch.object(a.editor_area, 'set_editor_font_size') as editor, \
            patch.object(a, '_apply_global_zoom') as content:
        select(a, 14)
        app.processEvents()
        editor.assert_not_called()
        content.assert_not_called()
    assert app.styleSheet() == original
    assert counter.changes == 0
    unrelated.close()
    unrelated.deleteLater()


def file_lists(win):
    local = win._ensure_explorer_panel()
    remote = win._ensure_remote_panel()
    return (local.tree_view, local.search_results, remote._hosts_list, remote._tree, remote._search_results)


def test_file_lists_keep_their_size_across_gui_font_theme_and_content_zoom(windows):
    app, (win, _) = windows
    lists = file_lists(win)
    size = win._file_browser_font_size
    for gui_size, theme in ((11, '午夜黑'), (16, '石墨灰'), (32, '浅色'), (0, '石墨灰')):
        select(win, gui_size)
        win.theme_combo.setCurrentIndex(win.theme_combo.findData(theme))
        win._change_content_zoom(1)
        app.processEvents()
        for listing in lists:
            listing.ensurePolished()
            assert listing.font().pixelSize() == size
            assert listing.palette().color(QPalette.ColorRole.Text) == lists[2].palette().color(QPalette.ColorRole.Text)


@pytest.mark.parametrize('dock_mode', ['embed', 'float'])
def test_clicked_browser_zoom_is_shared_and_persistent(windows, tmp_path, dock_mode):
    import app_config
    from PyQt6.QtCore import Qt
    from PyQt6.QtTest import QTest

    app, (win, other) = windows
    with patch.object(MainWindow, '_navigator_dock_mode', dock_mode):
        (tmp_path / 'sample.sh').write_text('echo hello\n')
        if not win.explorer_panel_visible:
            win._toggle_explorer_panel()
        local = win.explorer_panel
        local.set_root_path(str(tmp_path))
        local.single_preview = True
        QTest.qWait(350)
        win.raise_()
        win.activateWindow()
        QApplication.setActiveWindow(win)
        assert QTest.qWaitForWindowActive(win)
        index = local._proxy.mapFromSource(local.model.index(str(tmp_path / 'sample.sh')))
        tree = local.tree_view
        tree.scrollTo(index)
        app.processEvents()
        QTest.mouseClick(tree.viewport(), Qt.MouseButton.LeftButton, pos=tree.visualRect(index).center())
        assert app.focusWidget() is tree
        assert win._editor_has_any_file()
        assert not hasattr(other, 'remote_panel')
        initial = win._file_browser_font_size
        terminal_size = win.terminal.term_font.pointSize()
        button_size = win.explorer_toggle_btn.font().pixelSize()
        ctrl = Qt.KeyboardModifier.ControlModifier
        QTest.keyClick(tree, Qt.Key.Key_Minus, ctrl)
        app.processEvents()
        assert app_config.read_config()['file_browser_font_size'] == initial - 1
        for listing in (*file_lists(other), *file_lists(win)):
            listing.ensurePolished()
            assert listing.font().pixelSize() == initial - 1
        assert win.terminal.term_font.pointSize() == terminal_size
        assert win.editor_area.active_pane.editor.font().pointSize() == terminal_size
        assert win.explorer_toggle_btn.font().pixelSize() == button_size

        other._toggle_remote_panel(focus_view=True)
        other.raise_()
        other.activateWindow()
        QApplication.setActiveWindow(other)
        assert QTest.qWaitForWindowActive(other)
        hosts = other.remote_panel._hosts_list
        hosts.setFocus()
        for key, mods, expected in ((Qt.Key.Key_Equal, ctrl, initial),
                                    (Qt.Key.Key_Plus, ctrl | Qt.KeyboardModifier.ShiftModifier, initial + 1)):
            QTest.keyClick(hosts, key, mods)
            app.processEvents()
            assert hosts.font().pixelSize() == tree.font().pixelSize() == expected
        assert len(other.tab_terminals[0]) == 1
        other.terminal.setFocus()
        QTest.keyClick(other.terminal, Qt.Key.Key_Minus, ctrl)
        app.processEvents()
        assert hosts.font().pixelSize() == initial + 1
        fresh = MainWindow()
        try:
            assert fresh._file_browser_font_size == initial + 1
            assert fresh._ensure_explorer_panel().tree_view.font().pixelSize() == initial + 1
        finally:
            fresh._force_closing = True
            fresh.close()
            fresh.deleteLater()



def test_embed_sync_and_auto_restore_without_compounding(windows):
    app, (a, b) = windows
    baseline = a.styleSheet()
    with patch.object(MainWindow, '_navigator_dock_mode', 'embed'):
        for size in (14, 16, 14):
            select(a, size)
            wait_for_appearance(b)
            for w in (a, b):
                assert w._gui_font_size == size
                assert w.gui_font_spin.currentData() == size
                assert w.styleSheet().count('QWidget { font-size:') == 1
                probe = QPushButton('probe', w)
                probe.ensurePolished()
                assert probe.font().pixelSize() == size
                probe.deleteLater()
        a._apply_theme(a.current_theme)
        assert a.styleSheet().count('QWidget { font-size:') == 1
        select(a, 0)
        assert a.styleSheet() == baseline
        wait_for_appearance(b)
        assert 'QWidget { font-size:' not in b.styleSheet()


def test_background_appearance_uses_latest_theme_and_font(windows, monkeypatch):
    app, (src, background) = windows
    closing = MainWindow()
    monkeypatch.setattr(MainWindow, '_navigator_dock_mode', 'embed')
    closing.show()
    src.activateWindow()
    app.processEvents()
    with patch.object(background, '_apply_theme', wraps=background._apply_theme) as apply:
        for theme, size in (('石墨灰', 18), ('浅色', 15)):
            src.theme_combo.setCurrentIndex(src.theme_combo.findData(theme))
            select(src, size)
        assert background.theme_combo.currentData() == '浅色'
        assert background.gui_font_spin.currentData() == 15
        apply.assert_not_called()
        closing._force_closing = True
        closing.close()
        closing.deleteLater()
        app.sendPostedEvents(None, QEvent.Type.DeferredDelete)
        for _ in range(100):
            if not MainWindow._pending_appearance:
                break
            QTest.qWait(10)
        apply.assert_called_once_with('浅色', shared=False)
        assert background.styleSheet() == src.styleSheet()
        assert background.nav_panel._gui_font_scale == 15 / 12
        assert not MainWindow._pending_appearance


def test_reopened_dropdown_keeps_background_restyling_paused(windows, monkeypatch):
    from PyQt6.QtCore import Qt

    app, (src, background) = windows
    monkeypatch.setattr(MainWindow, '_navigator_dock_mode', 'embed')
    src.activateWindow()
    QApplication.setActiveWindow(src)
    app.processEvents()
    target = next(key for key in src.THEMES if key != src.current_theme)
    src.theme_combo.setCurrentIndex(src.theme_combo.findData(target))
    timer = MainWindow._appearance_timer
    assert background in MainWindow._pending_appearance
    assert timer.interval() == app.doubleClickInterval()

    combo = src.gui_font_spin
    QTest.mouseClick(combo, Qt.MouseButton.LeftButton)
    assert app.activePopupWidget() is not None
    try:
        # Deliver a real timer expiry while the user is navigating the list.
        timer.start(0)
        app.processEvents()
        assert timer.isActive() and timer.interval() == app.doubleClickInterval()
        assert background in MainWindow._pending_appearance
        QTest.keyClick(combo.view(), Qt.Key.Key_Down)
        QTest.keyClick(combo.view(), Qt.Key.Key_Return)
    finally:
        combo.hidePopup()
    assert src._gui_font_size == combo.currentData() != 0
    wait_for_appearance(background)
    assert background.styleSheet() == src.styleSheet()
    assert background.gui_font_spin.currentData() == src._gui_font_size


def test_floating_mode_syncs_other_window(windows):
    app, (a, b) = windows
    with patch.object(MainWindow, '_navigator_dock_mode', 'float'):
        select(a, 16)
        app.processEvents()
        assert b.gui_font_spin.currentData() == b._gui_font_size == 16
        wait_for_appearance(b)
        assert b.styleSheet() == a.styleSheet()


def test_window_content_shortcuts_keep_editor_and_terminal_in_sync(windows, tmp_path):
    from PyQt6.QtCore import Qt
    from PyQt6.QtTest import QTest

    app, (win, other) = windows
    source = tmp_path / 'example.sh'
    source.write_text('echo hello\n')
    win._open_file_in_editor(str(source))
    select(win, 16)
    app.processEvents()
    editor = win.editor_area.active_pane.editor
    terminal = win.terminal
    initial = terminal.term_font.pointSize()
    other_initial = other.terminal.term_font.pointSize()
    if not win.explorer_panel_visible:
        win._toggle_explorer_panel()
    panel = win.explorer_panel
    panel.set_root_path(str(tmp_path))
    QTest.qWait(350)
    win.raise_()
    win.activateWindow()
    QApplication.setActiveWindow(win)
    assert QTest.qWaitForWindowActive(win)
    tree = panel.tree_view
    index = panel._proxy.mapFromSource(panel.model.index(str(source)))
    assert index.isValid()
    tree.setCurrentIndex(index)
    tree.scrollTo(index)
    app.processEvents()
    browser_size = tree.font().pixelSize()
    rect = tree.visualRect(index)
    point = rect.center()
    point.setX(rect.left() + 12)
    QTest.mouseClick(tree.viewport(), Qt.MouseButton.LeftButton, pos=point)
    assert app.focusWidget() is tree
    assert tree._rename_timer.isActive()
    QTest.mouseClick(terminal, Qt.MouseButton.LeftButton, pos=terminal.rect().center())
    assert not tree._rename_timer.isActive()
    QTest.qWait(app.doubleClickInterval() + 100)
    assert app.focusWidget() is terminal
    ctrl = Qt.KeyboardModifier.ControlModifier
    shifted = ctrl | Qt.KeyboardModifier.ShiftModifier
    pane_count = len(win.tab_terminals[win.tab_widget.currentIndex()])
    for widget, key, modifiers, delta in (
        (terminal, Qt.Key.Key_Plus, shifted, 1),
        (terminal, Qt.Key.Key_Minus, ctrl, 0),
        (terminal, Qt.Key.Key_Equal, shifted, 1),
        (terminal, Qt.Key.Key_Plus, ctrl, 2),
        (terminal, Qt.Key.Key_Minus, ctrl, 1),
        (terminal, Qt.Key.Key_Equal, ctrl, 2),
        (editor, Qt.Key.Key_Minus, ctrl, 1),
    ):
        widget.setFocus()
        QTest.keyClick(widget, key, modifiers)
        app.processEvents()
        assert terminal.term_font.pointSize() == initial + delta
        assert editor.font().pointSize() == initial + delta
        assert tree.font().pixelSize() == browser_size
        assert win.gui_font_spin.currentData() == 16
        assert len(win.tab_terminals[win.tab_widget.currentIndex()]) == pane_count
        assert other.terminal.term_font.pointSize() == other_initial

    terminal.setFocus()
    assert terminal._shortcut_hint('split_h', 'Ctrl+Shift++') == ''
    QTest.keyClick(terminal, Qt.Key.Key_Underscore, shifted)
    app.processEvents()
    panes = win.tab_terminals[win.tab_widget.currentIndex()]
    assert len(panes) == pane_count + 1
    panes[-1].setFocus()
    QTest.keyClick(panes[-1], Qt.Key.Key_Plus, shifted)
    assert all(pane.term_font.pointSize() == initial + 2 for pane in panes)


@pytest.mark.parametrize(('boundary', 'direction'), [(8, -1), (32, 1)])
def test_content_zoom_reverses_immediately_at_limit(windows, boundary, direction):
    _, (win, _) = windows
    win._global_zoom_delta = boundary - 12
    win._apply_global_zoom()
    forward, reverse = win._global_zoom_in, win._global_zoom_out
    if direction < 0:
        forward, reverse = reverse, forward
    for _ in range(3):
        forward()
    reverse()
    assert win.terminal.term_font.pointSize() == boundary - direction
    assert win.editor_area.active_pane.editor.font().pointSize() == boundary - direction


def test_moved_split_tab_uses_destination_zoom(windows):
    _, (src, dst) = windows
    src._global_zoom_delta = 4
    src._apply_global_zoom()
    dst._global_zoom_delta = -2
    dst._apply_global_zoom()
    moving = src._add_new_tab()
    src._split_current_tab()
    terms = list(src.tab_terminals[moving])
    assert len(terms) == 2
    assert [term.term_font.pointSize() for term in terms] == [16, 16]
    target = dst._adopt_tab_from(src, moving)
    assert dst.tab_terminals[target] == terms
    assert [term.term_font.pointSize() for term in terms] == [10, 10]


def test_independent_split_zoom_follows_the_pane_across_windows(windows, activate_test_window):
    from PyQt6.QtCore import Qt
    from PyQt6.QtWidgets import QMenu

    app, (src, dst) = windows
    src._global_zoom_delta = 4
    dst._global_zoom_delta = -2
    src._apply_global_zoom()
    dst._apply_global_zoom()
    moving = src._add_new_tab()
    src._split_current_tab()
    regular, independent = src.tab_terminals[moving]
    activate_test_window(src)

    menu = QMenu(src)
    independent.add_independent_font_size_action(menu)
    action = menu.actions()[0]
    assert action.isCheckable() and not action.isChecked()
    action.trigger()
    independent.setFocus()
    QTest.keyClick(independent, Qt.Key.Key_Minus, Qt.KeyboardModifier.ControlModifier)
    app.processEvents()
    assert independent.term_font.pointSize() == 15
    assert regular.term_font.pointSize() == src._content_point_size == 16

    regular.setFocus()
    QTest.keyClick(regular, Qt.Key.Key_Equal, Qt.KeyboardModifier.ControlModifier)
    app.processEvents()
    assert regular.term_font.pointSize() == 17
    assert independent.term_font.pointSize() == 15

    target = dst._adopt_tab_from(src, moving)
    assert dst.tab_terminals[target] == [regular, independent]
    assert regular.term_font.pointSize() == 10
    assert independent.term_font.pointSize() == 15
    restored_menu = QMenu(dst)
    independent.add_independent_font_size_action(restored_menu)
    assert restored_menu.actions()[0].isChecked()
    restored_menu.actions()[0].trigger()
    assert independent.term_font.pointSize() == 10
    assert not independent.independent_font_size


def test_independent_font_size_in_tab_menus_and_workspace_restore(windows):
    from PyQt6.QtCore import QPoint
    from PyQt6.QtGui import QContextMenuEvent
    from PyQt6.QtWidgets import QMenu
    from i18n import t

    _, (source, restored) = windows
    original = source.terminal
    bar = source.tab_widget.tabBar()
    label = t('ctx.independent_font_size')

    def choose_single(menu, *_):
        action = next(a for a in menu.actions() if a.text() == label)
        assert not action.isChecked()
        action.trigger()

    with patch.object(QMenu, 'exec', choose_single):
        source._show_tab_context_menu(bar.tabRect(0).center())
    assert original.independent_font_size

    def use_terminal_menu(menu, *_):
        action = next(a for a in menu.actions() if a.text() == label)
        assert action.isChecked()

    with patch.object(QMenu, 'exec', use_terminal_menu):
        original.contextMenuEvent(QContextMenuEvent(QContextMenuEvent.Reason.Mouse, QPoint(5, 5)))
    original.apply_font_size(19)
    source._split_current_tab()
    first, second = source.tab_terminals[0]

    def choose_second_split(menu, *_):
        submenu = next(a.menu() for a in menu.actions() if a.text() == label)
        first_action, second_action = submenu.actions()
        assert first_action.isChecked() and not second_action.isChecked()
        second_action.trigger()

    with patch.object(QMenu, 'exec', choose_second_split):
        source._show_tab_context_menu(bar.tabRect(0).center())
    assert first.independent_font_size and second.independent_font_size
    assert first.term_font.pointSize() != second.term_font.pointSize()
    source.active_terminal = first
    snapshot = next(item for item in MainWindow._collect_windows_snapshot()
                    if item['window_id'] == source._workspace_id)
    restored._restore_tabs_from_snapshot(snapshot['tabs'], 0)
    assert restored.terminal.independent_font_size
    assert restored.terminal.term_font.pointSize() == 19


def test_independent_zoom_stays_with_a_single_pane_when_dragged(windows, activate_test_window):
    from PyQt6.QtCore import Qt

    app, (source, destination) = windows
    source._split_current_tab()
    sibling, moving = source.tab_terminals[0]
    target = destination.terminal
    moving.set_independent_font_size(True)
    moving.apply_font_size(32)
    assert destination._move_pane_next_to(source, moving, target, Qt.Orientation.Vertical, False)
    activate_test_window(destination)
    moving.setFocus()
    ctrl = Qt.KeyboardModifier.ControlModifier
    for key in (Qt.Key.Key_Equal, Qt.Key.Key_Minus):
        QTest.keyClick(moving, key, ctrl)
    app.processEvents()
    assert moving.term_font.pointSize() == 31
    assert target.term_font.pointSize() == destination._content_point_size
    assert sibling.term_font.pointSize() == source._content_point_size

    moving.set_independent_font_size(False)
    QTest.keyClick(moving, Qt.Key.Key_Minus, ctrl)
    app.processEvents()
    assert moving.term_font.pointSize() == target.term_font.pointSize() == destination._content_point_size
    assert destination._content_point_size == source._content_point_size - 1


def test_git_font_matches_across_panel_open_order(windows):
    from i18n import get_language, t

    app, (early, late) = windows
    early._toggle_git_panel()
    with patch.object(MainWindow, '_navigator_dock_mode', 'embed'):
        select(early, 11)
        late._toggle_git_panel()
        original_lang = get_language()
        try:
            for lang, size, expected in (('es', 11, (12, 11)), ('zh', 16, (17, 16)),
                                         ('es', 0, (13, 12))):
                early.lang_combo.setCurrentIndex(early.lang_combo.findData(lang))
                late._toggle_git_panel()
                select(early, size)
                late._toggle_git_panel()
                wait_for_appearance(late)
                for window in (early, late):
                    panel = window.git_panel
                    labels = (panel.header.title_label,
                              panel.changes_widget.staged_section.title_label)
                    assert window.lang_combo.currentData() == lang
                    assert labels[0].text() == t('git.source_control')
                    assert tuple(label.font().pixelSize() for label in labels) == expected
        finally:
            early.lang_combo.setCurrentIndex(early.lang_combo.findData(original_lang))


def test_git_refresh_keeps_row_action_fonts(windows, tmp_path):
    import subprocess
    from PyQt6.QtTest import QTest

    _, (win, _) = windows
    subprocess.run(['git', 'init', '-q', str(tmp_path)], check=True)
    (tmp_path / 'staged.txt').touch()
    subprocess.run(['git', '-C', str(tmp_path), 'add', 'staged.txt'], check=True)
    (tmp_path / 'new.txt').touch()

    select(win, 16)
    panel = win._ensure_git_panel()
    panel.set_repository(str(tmp_path))
    changes = panel.changes_widget
    def refreshing():
        # A full refresh can be queued behind the initial status-only worker.
        return panel._status_refresh_running or panel._refresh_pending or panel._refresh_running

    for size, expected in ((16, 16), (8, 8), (32, 32), (0, 12)):
        select(win, size)
        win._apply_theme(next(name for name in win.THEMES if name != win.current_theme))
        (tmp_path / f'new-{size}.txt').touch()
        panel.refresh()
        for _ in range(300):
            if not refreshing():
                break
            QTest.qWait(10)
        assert not refreshing()
        assert changes.staged_layout.count() == 1
        assert changes.unstaged_layout.count() == len(list(tmp_path.glob('new*.txt')))
        for layout, button in ((changes.staged_layout, 'unstage_btn'),
                               (changes.unstaged_layout, 'stage_btn')):
            for i in range(layout.count()):
                action = getattr(layout.itemAt(i).widget(), button)
                action.ensurePolished()
                assert action.font().pixelSize() == expected


@pytest.mark.parametrize('dock_mode', ['embed', 'float'])
def test_new_window_uses_latest_font(windows, dock_mode):
    import app_config

    app, (source, _) = windows
    with patch.object(MainWindow, '_navigator_dock_mode', dock_mode):
        app_config.update_config({'gui_font_size': 11, 'navigator_dock_mode': dock_mode})
        select(source, 20)
        assert app_config.read_config()['gui_font_size'] == 20
        fresh = source._open_new_window()
        try:
            assert fresh.gui_font_spin.currentData() == 20
            panel = fresh._ensure_git_panel()
            panel.header.title_label.ensurePolished()
            assert panel.header.title_label.font().pixelSize() == 22
            assert panel.graph_widget._canvas._font.pixelSize() == 20
        finally:
            fresh._force_closing = True
            fresh.close()
            fresh.deleteLater()
            app.sendPostedEvents(None, QEvent.Type.DeferredDelete)


def test_git_header_fits_spanish_title_and_actions(windows):
    from PyQt6.QtCore import Qt
    from i18n import get_language, t

    app, (win, _) = windows
    original_lang = get_language()
    try:
        win.lang_combo.setCurrentIndex(win.lang_combo.findData('es'))
        panel = win._ensure_git_panel()
        header = panel.header
        header.setParent(win, Qt.WindowType.Window)
        header.branch_combo.addItem("feature/long-branch-name")
        header.show()
        for size in (11, 20, 32):
            select(win, size)
            label = header.title_label
            app.processEvents()
            label.ensurePolished()
            text_width = label.fontMetrics().horizontalAdvance(label.text())
            for width in (285, max(850, 2 * text_width + header.minimumSizeHint().width()), 285):
                header.resize(width, header.sizeHint().height())
                app.processEvents()
                assert label.text() == t('git.source_control')
                assert header.minimumSizeHint().width() <= width
                assert header.settings_btn.geometry().right() < width
                if width == 285:
                    assert label.isHidden()
                    assert header.branch_combo.width() > header.branch_combo.minimumWidth()
                else:
                    assert label.isVisible()
                    assert label.width() >= text_width
    finally:
        win.lang_combo.setCurrentIndex(win.lang_combo.findData(original_lang))


@pytest.mark.parametrize('from_navigator', [False, True])
def test_reembedding_preserves_shared_font(windows, from_navigator):
    app, (first, second) = windows
    MainWindow._set_embed_enabled_all(True)
    MainWindow._set_navigator_dock_mode('float')
    try:
        select(first, 11)
        select(second, 18)
        assert first.gui_font_spin.currentData() == 18
        second.raise_()
        second.activateWindow()
        app.processEvents()
        assert app.activeWindow() is second
        if from_navigator:
            navigator = MainWindow._global_window_navigator
            navigator.select_window(second)
            navigator.activateWindow()
            app.processEvents()
            navigator.embed_checkbox.click()
        else:
            MainWindow._set_navigator_dock_mode('embed')
        assert [w.gui_font_spin.currentData() for w in (first, second)] == [18, 18]
    finally:
        MainWindow._set_navigator_dock_mode('embed')


@pytest.mark.parametrize('dock_mode', ['float', 'embed'])
def test_workspace_ignores_legacy_per_window_fonts(windows, dock_mode):
    _, (first, second) = windows
    with patch.object(MainWindow, '_navigator_dock_mode', dock_mode):
        select(first, 15)
        for window, old_size in ((first, 13), (second, 0)):
            window._apply_restored_window_state({'gui_font_size': old_size})
            assert window.gui_font_spin.currentData() == 15
        assert all('gui_font_size' not in entry for entry in MainWindow._collect_windows_snapshot())


def test_floating_navigator_font_stays_consistent_when_switching_windows(windows):
    from PyQt6.QtTest import QTest

    app, (first, second) = windows
    MainWindow._set_embed_enabled_all(True)
    MainWindow._set_navigator_dock_mode('float')
    try:
        nav = MainWindow._global_window_navigator
        select(first, 11)
        select(second, 20)
        for win, size in ((first, 20), (second, 20), (first, 20)):
            win.raise_()
            win.activateWindow()
            assert QTest.qWaitForWindowActive(win)
            app.processEvents()
            assert nav.window_list.viewed_window_id == id(win)
            expected = round((max(nav._font_size, 14) + 2) * size / 12)
            assert nav.window_list.font().pixelSize() == expected
            assert win._ensure_git_panel().graph_widget._canvas._font.pixelSize() == size
        select(second, 32)
        wait_for_appearance(first)
        assert nav.window_list.font().pixelSize() == round((max(nav._font_size, 14) + 2) * 32 / 12)
        first.window_nav_checkbox.click()
        assert not nav.isVisible()
        second.raise_()
        second.activateWindow()
        assert QTest.qWaitForWindowActive(second)
        second.window_nav_checkbox.click()
        assert nav.isVisible()
        assert nav.window_list.viewed_window_id == id(second)
        assert nav.window_list.font().pixelSize() == round((max(nav._font_size, 14) + 2) * 32 / 12)
    finally:
        MainWindow._set_navigator_dock_mode('embed')


def test_git_controls_fit_large_fonts(windows):
    from PyQt6.QtCore import Qt
    from PyQt6.QtTest import QTest
    from git_manager import FileStatus, GitFile
    from git_widget import GitChangesWidget

    app, (win, _) = windows
    changes = GitChangesWidget(parent=win)
    changes.setWindowFlag(Qt.WindowType.Window)
    changes.update_files([GitFile('staged.txt', FileStatus.ADDED)],
                         [GitFile('subfolder/' * 8 + 'conflict.txt', FileStatus.UNMERGED, is_conflict=True)])
    changes.show()
    section = changes.unstaged_section
    row = changes.unstaged_layout.itemAt(0).widget()
    lengths = []
    for size, width in ((32, 320), (32, 700), (11, 700), (0, 320)):
        select(win, size)
        changes.resize(width, 120)
        wait_for_appearance(win)
        app.processEvents()
        row.btn_container.show()
        app.processEvents()
        for button in (row.stage_btn, changes.stage_all_btn, changes.unstage_all_btn):
            assert button.width() >= button.sizeHint().width()
            assert button.height() >= button.sizeHint().height()
        for label in (row.status_label, section.toggle_icon):
            assert label.width() >= label.fontMetrics().horizontalAdvance(label.text())
        filename = row.filename_label.display_text()
        full_name = row.filename_label.text()
        if filename != full_name:
            prefix, ellipsis, suffix = filename.partition('…')
            assert ellipsis and prefix and suffix
            assert full_name.startswith(prefix) and full_name.endswith(suffix)
        assert row.filename_label.fontMetrics().horizontalAdvance(filename) <= row.filename_label.contentsRect().width()
        lengths.append(len(filename))
        for expanded in (False, True):
            QTest.mouseClick(section.header, Qt.MouseButton.LeftButton)
            app.processEvents()
            assert section.content.isVisible() == expanded
            arrow = section.toggle_icon
            assert arrow.width() >= arrow.fontMetrics().horizontalAdvance(arrow.text())
        assert not changes.grab().isNull()
    assert lengths[0] < lengths[1] < lengths[2]
