"""目录栏的新窗口入口：真实分离、路径记忆及错误处理，禁用外部 shell。"""
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')

from PyQt6.QtCore import QEvent, Qt
from PyQt6.QtGui import QCloseEvent
from PyQt6.QtTest import QTest
from PyQt6.QtWidgets import QApplication, QMainWindow


class DirectoryNewWindowTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])
        import main_window
        cls.MW = main_window.MainWindow

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix='directory-window-')
        self.addCleanup(self.tmp.cleanup)
        env = patch.dict(os.environ, {'STELLAR_DATA_DIR': self.tmp.name})
        env.start()
        self.addCleanup(env.stop)
        import app_config
        self.config = app_config.get_config_path()
        self.config.write_text('{"onboarding_shown":true,"auto_update_check":false,'
                               '"workspace_restore_enabled":false}', encoding='utf-8')
        config_patch = patch.object(self.MW, 'CONFIG_FILE', self.config)
        config_patch.start()
        self.addCleanup(config_patch.stop)
        self.win = self.MW()
        self.win.show()
        self.started = []

        def start(window, cwd=None):
            self.started.append((cwd, window.presets[window.preset_combo.currentIndex()]))

        sessions = patch.object(self.MW, '_start_session', start)
        sessions.start()
        self.addCleanup(sessions.stop)
        self.addCleanup(self.close_windows)

    def test_directory_width_tracks_late_toolbar_extension(self):
        from main_window_toolbar import FoldoutToolBar
        with patch.object(FoldoutToolBar, 'findChild', return_value=None):
            bar = FoldoutToolBar(self.win._toolbar_scroll)
            self.addCleanup(bar.deleteLater)
            self.assertGreaterEqual(bar.extension_width(), 0)
            bar._open_under_pointer()
            bar._expand()
        bar.show()
        self.addCleanup(bar.close)
        self.app.processEvents()
        self.assertIsNotNone(bar._extension)
        self.assertEqual(bar._extension.focusPolicy(), Qt.FocusPolicy.StrongFocus)

    def close_windows(self):
        for window in list(self.win.detached_windows) + [self.win]:
            window._force_closing = True
            QApplication.sendEvent(window, QCloseEvent())
            window.deleteLater()
        self.app.sendPostedEvents(None, QEvent.Type.DeferredDelete)
        self.app.processEvents()

    def test_reveal_editor_file_from_header_with_closed_sidebar_and_search(self):
        from PyQt6.QtWidgets import QMenu
        from PyQt6.QtCore import QPoint
        from i18n import t

        w = self.win
        root = Path(self.tmp.name).resolve() / 'garden'
        target = root / 'plants' / 'trees' / 'maple.txt'
        target.parent.mkdir(parents=True)
        target.write_text('maple', encoding='utf-8')
        for n in range(60):
            (target.parent / f'leaf{n}.txt').touch()
        w._window_cwd = str(root)
        if w.explorer_panel_visible:
            w._toggle_explorer_panel(sync_visibility=False)
        w._open_file_in_editor(str(target))
        pane = w.editor_area.active_pane
        def select(menu, pos):
            action = next(a for a in menu.actions() if a.text() == t('editor.reveal_tree'))
            action.trigger()
            return action
        with patch.object(QMenu, 'exec', select):
            pane.file_label.customContextMenuRequested.emit(QPoint())
        self.assertTrue(w.explorer_panel_visible)
        panel = w.explorer_panel
        tree = panel.tree_view
        for _ in range(150):
            if tree.currentIndex().row() == 60 and tree.viewport().rect().intersects(
                    tree.visualRect(tree.currentIndex())):
                break
            QTest.qWait(20)
        self.assertEqual(tree.currentIndex().row(), 60)

        def check():
            idx = tree.currentIndex()
            self.assertTrue(idx.isValid())
            self.assertEqual(Path(panel._proxy.filePath(idx)), target)
            self.assertTrue(tree.isExpanded(idx.parent()))
            self.assertTrue(tree.isExpanded(idx.parent().parent()))
            self.assertTrue(tree.viewport().rect().intersects(tree.visualRect(idx)))
        check()
        # Once the user scrolls away, later layout changes must not pull them back.
        bar = tree.verticalScrollBar()
        QTest.mouseClick(bar, Qt.MouseButton.LeftButton)
        bar.setValue(0)
        panel._keep_reveal_visible()
        self.assertEqual(bar.value(), 0)
        tree.collapseAll()
        panel.search_edit.setText('leaf')
        w._reveal_editor_file(str(target))
        self.assertEqual(panel.search_edit.text(), '')
        check()
        panel.search_edit.setText('preserve')
        outside = root.parent / 'outside.txt'
        outside.touch()
        for path in (outside, root / 'missing.txt'):
            w._reveal_editor_file(str(path))
            self.assertEqual(w.statusbar.currentMessage(), t('editor.reveal_unavailable'))
            self.assertEqual(panel.search_edit.text(), 'preserve')
        self.assertEqual(w._window_cwd, str(root))
        panel.set_project_filters(['trees'])
        self.assertFalse(panel.file_index_in_tree(str(target)).isValid())

    def wait_for_directory_layout(self):
        w = self.win
        # When the toolbar wraps, a temporary scrollbar can take width
        # until the parent layout grants the new row its natural height.
        scroll = w._toolbar_scroll
        for _ in range(100):
            QTest.qWait(10)
            if (not scroll.verticalScrollBar().isVisible()
                    and scroll.height() == w._toolbar_host.sizeHint().height()
                    and w.dir_toolbar.width() == scroll.viewport().width()):
                break
        else:
            self.fail((scroll.size(), w._toolbar_host.sizeHint(), w.dir_toolbar.size()))

    def test_directory_draft_keeps_current_path_in_label_tooltip(self):
        w = self.win
        w.resize(1500, 780)
        path = Path(self.tmp.name).joinpath(*(['archive'] * 20))
        path.mkdir(parents=True)
        w.working_dir_combo.setCurrentText(str(path))
        w._apply_working_dir()
        self.wait_for_directory_layout()
        self.assertFalse(w.dir_toolbar._extension.isVisible())
        self.assertIs(w.dir_toolbar.widgetForAction(w.dir_toolbar.actions()[-1]), w.open_dir_window_btn)
        editor = w.working_dir_combo.lineEdit()
        editor.setText('draft')
        self.assertEqual(editor.toolTip(), 'draft')
        self.assertIn(str(path), w.dir_label.toolTip())

    def test_directory_width_tracks_available_space_only(self):
        w = self.win
        combo = w.working_dir_combo
        editor = combo.lineEdit()
        long_path = '/archive/' + 'illustrations/' * 20 + 'index'

        def geometry():
            self.wait_for_directory_layout()
            controls = (w.dir_label, combo, w.dir_dropdown_btn, w.dir_back_btn,
                        w.browse_btn, w.open_dir_window_btn, w.dir_toolbar._extension)
            visible = [control for control in controls if control.isVisible()]
            self.assertIn(w.open_dir_window_btn, visible)
            self.assertIn(combo, visible)
            for left, right in zip(visible, visible[1:]):
                self.assertFalse(left.geometry().intersects(right.geometry()),
                                 (left.geometry(), right.geometry()))
            return combo.width(), w.dir_dropdown_btn.x(), w.open_dir_window_btn.x()

        w.resize(1600, 800)
        wide = geometry()
        self.assertEqual(wide[0], 600)
        w.working_dir_history = [long_path]
        w._populate_working_dirs()
        combo.setCurrentText(long_path)
        self.assertEqual(geometry(), wide)
        self.assertEqual(editor.toolTip(), long_path)
        editor.home(False)
        editor.end(False)
        self.assertEqual(editor.cursorPosition(), len(long_path))
        self.assertEqual(editor.text(), long_path)

        w._set_full_height_sidebar(True)
        w._toggle_explorer_panel()
        w.resize(1000, 800)
        w.sidebar_splitter.moveSplitter(250, 1)
        narrow = geometry()
        self.assertLess(narrow[0], 600)
        self.assertGreaterEqual(narrow[0], 240)
        combo.setCurrentText('/archive')
        self.assertEqual(geometry(), narrow)
        self.assertEqual(editor.toolTip(), '/archive')
        for size in (1600, 1000, 1600, 1000, 1600):
            # Restore the same sidebar state as the reference measurement.
            # A native desktop may cap a requested 1600 px window.
            w._toggle_explorer_panel()
            w.resize(size, 800)
            if size == 1000:
                w.sidebar_splitter.moveSplitter(250, 1)
            actual = geometry()
            self.assertEqual(actual, wide if size == 1600 else narrow,
                             (size, w.size(), w.sidebar_splitter.sizes(), w.dir_toolbar.width(), actual))

    def test_directory_width_tracks_sidebar_across_overflow(self):
        import i18n
        self.addCleanup(i18n.set_language, i18n.get_language())
        i18n.set_language('de')
        w = self.win
        w._apply_language()
        w._set_full_height_sidebar(True)
        w._toggle_explorer_panel()
        bar = w.dir_toolbar
        combo = w.working_dir_combo
        # The Windows offscreen font can make the German action alone 300 px
        # wide. Sweep across the overflow threshold for the actual font.
        controls = (w.dir_label, w.dir_dropdown_btn, w.dir_back_btn,
                    w.browse_btn, w.open_dir_window_btn)
        buttons = sum(max(x.minimumWidth(), x.sizeHint().width()) for x in controls)
        w.resize(buttons + 740, 800)

        def wait_for_restored_row():
            for _ in range(50):
                QTest.qWait(20)
                if w.open_dir_window_btn.isVisible() and not bar._expanded_actions:
                    return
            self.fail((w.size(), w.sidebar_splitter.sizes(), bar.geometry(),
                       [(x.geometry(), x.sizeHint(), x.isVisible()) for x in
                        (w.dir_label, combo, w.dir_dropdown_btn, w.dir_back_btn,
                         w.browse_btn, w.open_dir_window_btn, bar._extension)]))

        w.sidebar_splitter.moveSplitter(200, 1)
        wait_for_restored_row()
        for position in range(200, 651, 10):
            w.sidebar_splitter.moveSplitter(position, 1)
            QTest.qWait(15)
            self.assertTrue(combo.isVisible())
            self.assertFalse(combo.geometry().intersects(w.dir_dropdown_btn.geometry())
                             and w.dir_dropdown_btn.isVisible(), position)
        self.assertTrue(bar._extension.isVisible())
        QTest.keyClick(bar._extension, Qt.Key.Key_Return)
        QTest.qWait(30)
        self.assertTrue(w.open_dir_window_btn.isVisible())
        bar.collapse()
        w.sidebar_splitter.moveSplitter(200, 1)
        wait_for_restored_row()

    def test_managed_paths_survive_filter_save_restart_and_stale_window(self):
        import app_config
        from dialogs import DirectoryHistoryDialog
        from PyQt6.QtWidgets import QFileDialog, QDialog
        from message_box import MessageBox as QMessageBox

        paths = [str(Path(self.tmp.name, d)) for d in ('north/maps', 'notes', 'south/maps')]
        first, middle, last = paths
        app_config.update_config({
            'working_dir_history': paths, 'working_dir_freq': dict(zip(paths, (9, 5, 1))),
            'working_dir_removed': [os.getcwd()],
        })
        self.win._reload_dir_history_from_config()
        stale = self.MW()
        self.win.detached_windows.append(stale)

        def reorder(dialog):
            dialog.search_input.setText('MAPS')
            dialog.down_btn.click()
            return QDialog.DialogCode.Accepted

        with patch.object(DirectoryHistoryDialog, 'exec', reorder):
            self.win._manage_quick_launch_dirs()
        expected = [last, middle, first]
        stale._save_config()
        self.assertEqual(app_config.read_config()['working_dir_history'], expected)
        reopened = self.MW()
        self.win.detached_windows.append(reopened)
        self.assertEqual(reopened.working_dir_history, expected)

        def remove(dialog):
            dialog.search_input.setText('south maps')
            dialog.delete_btn.click()
            return QDialog.DialogCode.Accepted

        with patch.object(QMessageBox, 'question', return_value=QMessageBox.StandardButton.Yes):
            with patch.object(DirectoryHistoryDialog, 'exec', remove):
                reopened._manage_quick_launch_dirs()
        self.assertEqual(app_config.read_config()['working_dir_history'], [middle, first])
        # Another window observes the deletion before the user explicitly restores it.
        stale._reload_dir_history_from_config()

        def restore(dialog):
            dialog.search_input.setText('no match')
            dialog.add_btn.click()
            return QDialog.DialogCode.Accepted

        with patch.object(DirectoryHistoryDialog, 'exec', restore):
            with patch.object(QFileDialog, 'getExistingDirectory', return_value=last):
                reopened._manage_quick_launch_dirs()
        stale._save_config()
        stale._reload_dir_history_from_config()
        self.assertEqual(stale.working_dir_history, expected)
        self.assertNotIn(last, app_config.read_config()['working_dir_removed'])

        def cancel(dialog):
            dialog.search_input.setText('maps')
            dialog.down_btn.click()
            return QDialog.DialogCode.Rejected

        with patch.object(DirectoryHistoryDialog, 'exec', cancel):
            stale._manage_quick_launch_dirs()
        self.assertEqual(stale.working_dir_history, expected)
        self.assertEqual(app_config.read_config()['working_dir_history'], expected)

    def test_two_open_managers_reorder_different_filtered_paths(self):
        import app_config
        from dialogs import DirectoryHistoryDialog
        from PyQt6.QtWidgets import QDialog

        paths = ['north/maps', 'north/notes', 'south/maps', 'south/notes']
        app_config.update_config({'working_dir_history': paths, 'working_dir_removed': [os.getcwd()]})
        self.win._reload_dir_history_from_config()
        other = self.MW()
        self.win.detached_windows.append(other)

        def edit(dialog):
            if dialog.parent() is self.win:
                dialog.search_input.setText('maps')
                other._manage_quick_launch_dirs()
            else:
                dialog.search_input.setText('notes')
            dialog.down_btn.click()
            return QDialog.DialogCode.Accepted

        with patch.object(DirectoryHistoryDialog, 'exec', edit):
            self.win._manage_quick_launch_dirs()
        expected = [paths[2], paths[3], paths[0], paths[1]]
        self.assertEqual(app_config.read_config()['working_dir_history'], expected)

    def test_new_window_uses_path_and_preset_and_persists_recent_directory(self):
        import app_config
        target = Path(self.tmp.name) / 'project with spaces'
        target.mkdir()
        original_cwd = self.win._window_cwd
        original_tabs = self.win.tab_widget.count()
        preset = {'name': 'Selected preset', 'commands': ['zsh', 'echo project']}
        self.win.presets = [preset]
        self.win._populate_presets()
        self.win.working_dir_combo.setCurrentText(str(target) + os.sep)
        self.win.open_dir_window_btn.click()
        QTest.qWait(450)
        self.assertEqual(len(self.win.detached_windows), 1)
        child = self.win.detached_windows[0]
        self.assertEqual(child._window_cwd, str(target))
        self.assertEqual(child.tab_cwds[0], str(target))
        self.assertFalse(child.dir_back_btn.isEnabled())
        self.assertEqual(self.started, [(str(target), preset)])
        self.assertEqual(self.win._window_cwd, original_cwd)
        self.assertEqual(self.win.working_dir_combo.currentText(), original_cwd)
        self.assertEqual(self.win.tab_widget.count(), original_tabs)
        self.assertIn(str(target), app_config.read_config()['working_dir_history'])
        child._reload_dir_history_from_config()
        self.assertIn(str(target), child.working_dir_history)

    def test_browsed_directory_moves_to_new_window_and_source_returns(self):
        from PyQt6.QtWidgets import QFileDialog
        original = self.win._window_cwd
        source_page = self.win.tab_widget.currentWidget()
        target = Path(self.tmp.name) / 'browsed project'
        target.mkdir()
        self.win._toggle_explorer_panel()
        self.win.sidebar_splitter.moveSplitter(345, 1)
        width = self.win.sidebar_splitter.sizes()[0]
        with patch.object(QFileDialog, 'getExistingDirectory', return_value=str(target)):
            self.win.browse_btn.click()
        self.assertEqual(self.win._window_cwd, str(target))
        with patch.object(self.win.active_terminal, 'set_working_dir') as change:
            self.win.open_dir_window_btn.click()
            QTest.qWait(450)
            change.assert_called_once_with(original)
        child = self.win.detached_windows[0]
        self.assertEqual(child._window_cwd, str(target))
        self.assertEqual(child.sidebar_splitter.sizes()[0], width)
        self.assertEqual(self.win.sidebar_splitter.sizes()[0], width)
        self.assertEqual(self.started[0][0], str(target))
        self.assertIs(self.win.tab_widget.currentWidget(), source_page)
        self.assertEqual(self.win._window_cwd, original)
        self.assertEqual(self.win.working_dir_combo.currentText(), original)
        self.assertEqual(self.win.tab_cwds[self.win.tab_widget.currentIndex()], original)
        self.assertEqual(self.win.explorer_panel._current_path, original)
        self.assertFalse(self.win.dir_back_btn.isEnabled())

    def test_invalid_path_does_not_open_or_remember_a_window(self):
        import app_config
        target = str(Path(self.tmp.name) / 'missing-project')
        self.win.working_dir_combo.setCurrentText(target)
        with patch.object(self.win, '_styled_message_box') as warning:
            self.win.open_dir_window_btn.click()
        QTest.qWait(150)
        warning.assert_called_once()
        self.assertEqual(self.win.detached_windows, [])
        self.assertNotIn(target, app_config.read_config().get('working_dir_history', []))
        self.assertEqual(self.started, [])

    def test_empty_tab_bar_keeps_both_launch_buttons_clickable(self):
        from terminal_widget import TerminalWidget

        win = self.win
        tabs = win.tab_widget
        recent = Path(self.tmp.name) / 'recent project'
        recent.mkdir()
        win._add_to_dir_history(str(recent))

        def click_corner(button):
            self.app.processEvents()
            self.assertEqual(tabs.count(), 0)
            self.assertEqual(button.visibleRegion().boundingRect(), button.rect())
            center = button.mapTo(tabs, button.rect().center())
            self.assertIs(tabs.childAt(center), button)
            self.assertLess(center.y(), tabs.cornerWidget().sizeHint().height())
            self.assertLess(tabs.width() - center.x(), tabs.cornerWidget().sizeHint().width())
            QTest.mouseClick(button, Qt.MouseButton.LeftButton)

        win._close_tab(0)
        click_corner(win.quick_launch_btn)
        self.assertTrue(win._ql_popup.isVisible())
        win._ql_search.setText('recent project')
        QTest.keyClick(win._ql_search, Qt.Key.Key_Return)
        QTest.qWait(150)
        self.assertEqual(tabs.count(), 1)
        self.assertEqual(win.tab_cwds[0], str(recent))
        self.assertEqual([cwd for cwd, _ in self.started], [str(recent)])

        win._apply_restored_window_state({'tabs': []})
        win.resize(win.width() + 80, win.height())
        with patch.object(TerminalWidget, 'start_process') as start:
            click_corner(win.new_tab_btn)
            self.assertEqual(tabs.count(), 1)
            start.assert_called_once()
            self.assertEqual(start.call_args.kwargs['cwd'], win._window_cwd)
        self.assertFalse(tabs.empty_terminal_button.isVisible())

    def test_quick_launch_starts_each_preset_in_its_own_tab(self):
        win = self.win
        win._close_tab(0)
        folders = [Path(self.tmp.name) / name for name in ('日本語', 'español')]
        starts = []
        with patch.object(win, '_start_session', side_effect=lambda cwd: starts.append(
                (win.tab_widget.currentWidget(), win.working_dir_combo.currentText(), cwd))):
            pages = []
            for folder in folders:
                folder.mkdir()
                win._quick_launch_with_dir(str(folder))
                pages.append(win.tab_widget.currentWidget())
            QTest.qWait(150)
        self.assertEqual(starts, [(page, str(folder), str(folder))
                                  for page, folder in zip(pages, folders)])

    def test_open_directory_in_new_window_from_empty_window(self):
        win = self.win
        target = Path(self.tmp.name) / '新規 proyecto'
        target.mkdir()
        win._close_tab(0)
        source_cwd = win._window_cwd
        win.working_dir_combo.setCurrentText(str(target))
        win.open_dir_window_btn.click()
        QTest.qWait(150)
        self.assertEqual(len(win.detached_windows), 1)
        child = win.detached_windows[0]
        self.assertEqual(child.tab_cwds, {0: str(target)})
        self.assertEqual(win.tab_widget.count(), 0)
        self.assertIsNone(win.terminal)
        self.assertEqual(win._window_cwd, source_cwd)
        self.assertEqual(win.working_dir_combo.currentText(), source_cwd)
        self.assertEqual([cwd for cwd, _ in self.started], [str(target)])

    def test_quick_launch_prepares_hidden_and_opens_on_press(self):
        win = self.win
        self.app.processEvents()
        win.terminal.setFocus()
        focus = win.focusWidget()
        QTest.qWait(450)
        popup = win._ql_popup
        self.assertFalse(popup.isVisible())
        self.assertIs(win.focusWidget(), focus)
        if self.app.platformName() == 'cocoa':
            # The hidden picker must not split the host into native views.
            # A single mouse move from the status bar must reach the terminal.
            self.assertIsNotNone(popup.windowHandle())
            self.assertIsNone(win.statusBar().windowHandle())
            self.assertIsNone(win.centralWidget().windowHandle())
        for opened in (True, False, True):
            QTest.mousePress(win.quick_launch_btn, Qt.MouseButton.LeftButton)
            self.assertEqual(popup.isVisible(), opened)
            QTest.mouseRelease(win.quick_launch_btn, Qt.MouseButton.LeftButton)
            self.assertEqual(popup.isVisible(), opened)
            if opened:
                self.assertIs(popup.focusWidget(), win._ql_search)
        self.assertIs(win._ql_popup, popup)

    def test_quick_launch_toggle_after_owner_activation(self):
        win = self.win
        self.app.processEvents()
        button = win.quick_launch_btn
        QTest.mouseClick(button, Qt.MouseButton.LeftButton)
        popup = win._ql_popup
        # Native activation reaches embedded main windows before the second press.
        embedded = QMainWindow(win)
        embedded.setWindowFlags(Qt.WindowType.Widget)
        self.assertFalse(embedded.isWindow())
        self.app.sendEvent(embedded, QEvent(QEvent.Type.WindowActivate))
        self.assertTrue(popup.isVisible())
        QTest.mouseClick(button, Qt.MouseButton.LeftButton)
        self.app.processEvents()
        self.assertFalse(popup.isVisible())

        QTest.mouseClick(button, Qt.MouseButton.LeftButton)
        self.assertTrue(popup.isVisible())
        other = QMainWindow()
        self.app.sendEvent(other, QEvent(QEvent.Type.WindowActivate))
        self.assertFalse(popup.isVisible())

    def test_quick_launch_dismisses_on_outside_press_without_consuming_click(self):
        win = self.win
        self.app.processEvents()
        button = win.quick_launch_btn
        QTest.mouseClick(button, Qt.MouseButton.LeftButton)
        popup = win._ql_popup
        self.assertTrue(popup.isVisible())
        # A mouse-press notification can arrive without a QMouseEvent wrapper.
        self.assertFalse(win._ql_filter.eventFilter(button, QEvent(QEvent.Type.MouseButtonPress)))
        self.assertTrue(popup.isVisible())
        QTest.mouseClick(win._ql_search, Qt.MouseButton.LeftButton)
        QTest.keyClicks(win._ql_search, 'abc')
        self.assertEqual(win._ql_search.text(), 'abc')
        self.assertTrue(popup.isVisible())

        # A click in the terminal need not change the active native window.
        QTest.mouseClick(win.active_terminal, Qt.MouseButton.LeftButton)
        self.assertFalse(popup.isVisible())
        QTest.mouseClick(button, Qt.MouseButton.LeftButton)
        self.assertTrue(popup.isVisible())
        tabs = win.tab_widget.count()
        with patch('terminal_widget.TerminalWidget.start_process'):
            QTest.mouseClick(win.new_tab_btn, Qt.MouseButton.LeftButton)
        self.assertFalse(popup.isVisible())
        self.assertEqual(win.tab_widget.count(), tabs + 1)

        QTest.mouseClick(button, Qt.MouseButton.LeftButton)
        QTest.mouseClick(button, Qt.MouseButton.LeftButton)
        self.assertFalse(popup.isVisible())
        QTest.mouseClick(button, Qt.MouseButton.LeftButton)
        self.assertTrue(popup.isVisible())
        QTest.keyClick(win._ql_search, Qt.Key.Key_Escape)
        self.assertFalse(popup.isVisible())

    def test_quick_launch_stays_anchored_when_dragging_footer(self):
        from PyQt6.QtCore import QPoint
        win = self.win
        self.app.processEvents()
        win._show_quick_launch_menu()
        popup = win._ql_popup
        self.app.processEvents()  # Let pending toolbar layout changes settle.
        origin = popup.pos()
        for target in (win._ql_window_hint, win._ql_tab_hint.parentWidget(), popup):
            start = target.rect().center()
            end = start + QPoint(-95, 70)
            QTest.mousePress(target, Qt.MouseButton.LeftButton, pos=start)
            QTest.mouseMove(target, end)
            QTest.mouseRelease(target, Qt.MouseButton.LeftButton, pos=end)
            self.app.processEvents()
            self.assertEqual(popup.pos(), origin)
            self.assertTrue(popup.isVisible())

    def test_quick_launch_footer_cannot_stretch_on_external_resize(self):
        win = self.win
        win.working_dir_history = [str(Path(self.tmp.name, f'plot-{n}')) for n in range(12)]
        self.app.processEvents()
        for _ in range(2):
            win._show_quick_launch_menu()
            self.app.processEvents()
            popup = win._ql_popup
            for query in ('', 'plot', 'no-such-garden'):
                win._ql_search.setText(query)
                self.app.processEvents()
                size = popup.size()
                footer_height = win._ql_footer.height()
                popup.resize(size.width() + 20, size.height() + 390)
                self.app.processEvents()
                self.assertEqual(win._ql_footer.height(), footer_height)
                self.assertEqual(popup.size(), size)
                self.assertEqual(popup.minimumSize(), popup.maximumSize())
                self.assertLessEqual(footer_height, win._ql_footer.sizeHint().height() + 2)
            win._ql_hide()

    def test_quick_launch_closes_before_late_input_method_commit(self):
        from PyQt6.QtGui import QInputMethodEvent

        win = self.win
        win._show_quick_launch_menu()
        self.assertTrue(win._ql_popup.isVisible())
        win._force_closing = True
        self.app.sendEvent(win, QCloseEvent())
        self.assertFalse(win._ql_popup.isVisible())
        event = QInputMethodEvent()
        event.setCommitString('茶')
        self.app.sendEvent(win._ql_search, event)
        self.assertFalse(win._ql_popup.isVisible())

    def test_quick_launch_recovers_from_native_resize(self):
        if self.app.platformName() != 'cocoa':
            self.skipTest('Requires a macOS native window')
        win = self.win
        self.app.processEvents()
        win._show_quick_launch_menu()
        QTest.qWait(100)
        popup = win._ql_popup
        native = win._native_ns_window(popup)
        if native is None:
            self.skipTest('Requires the AppKit bridge')
        size = popup.size()
        footer_height = win._ql_footer.height()
        frame = native.frame()
        frame.origin.y -= 320
        frame.size.height += 320
        native.setFrame_display_(frame, True)
        QTest.qWait(150)
        self.assertEqual(popup.size(), size)
        self.assertEqual(native.frame().size.height, size.height())
        self.assertEqual(win._ql_footer.height(), footer_height)

    def test_quick_launch_follows_window_geometry(self):
        from PyQt6.QtCore import QPoint
        win = self.win
        win.resize(900, 600)
        win.move(60, 60)
        self.app.processEvents()
        win._show_quick_launch_menu()
        self.app.processEvents()
        popup = win._ql_popup
        if self.app.platformName() == 'cocoa':
            native = win._native_ns_window(popup)
            if native is not None:
                self.assertFalse(native.isMovable())
        for change in (lambda: win.move(120, 110), lambda: win.resize(780, 600),
                       lambda: popup.move(popup.pos() + QPoint(-80, 90))):
            change()
            self.app.processEvents()
            self.assertEqual(popup.y(), win.quick_launch_btn.mapToGlobal(
                QPoint(0, win.quick_launch_btn.height())).y())
            self.assertLessEqual(popup.geometry().right(), win.geometry().right())

    def test_quick_launch_popup_retranslates_without_losing_selection(self):
        from i18n import get_language, set_language, t

        self.addCleanup(set_language, get_language())
        win = self.win
        win.lang_combo.setCurrentIndex(win.lang_combo.findData('ja'))
        win._show_quick_launch_menu()
        listing = win._ql_list
        listing.setCurrentRow(listing.count() - 1)
        win.lang_combo.setCurrentIndex(win.lang_combo.findData('es'))
        self.assertEqual(listing.currentItem().text(), t('quick_launch.manage_paths'))
        self.assertEqual(win._ql_browse.text(), t('dir.browse'))
        self.assertEqual(win._ql_tab_hint.text(), t('shortcuts.act.new_tab'))
        self.assertEqual(win._ql_window_hint.text(), t('menu.new_window'))

    def test_quick_launch_directory_error_types_and_retry(self):
        from i18n import t
        from quick_launch import directory_error

        with patch('quick_launch.os.stat', side_effect=FileNotFoundError):
            self.assertEqual(directory_error('/Volumes/Orchard/plots'), 'quick_launch.unavailable')
            self.assertEqual(directory_error('missing-plot'), 'quick_launch.missing')
        for failure, key in [(PermissionError(), 'msg.permission_denied'),
                             (OSError(), 'quick_launch.unavailable')]:
            with patch('quick_launch.os.stat', side_effect=failure):
                self.assertEqual(directory_error('private-plot'), key)
        win = self.win
        folder = Path(self.tmp.name, 'greenhouse')
        folder.mkdir()
        win.working_dir_history = [str(folder)]
        self.app.processEvents()
        win._show_quick_launch_menu()
        win._ql_search.setText('greenhouse')
        for key in ('msg.permission_denied', 'quick_launch.unavailable'):
            with patch('main_window.directory_error', return_value=key):
                QTest.keyClick(win._ql_search, Qt.Key.Key_Return)
                self._wait_for_path_hint()
            self.assertEqual(win._ql_list.currentItem().text(), t(key) + '   📁 greenhouse')
            self.assertIn(str(folder), win.working_dir_history)
        QTest.keyClick(win._ql_search, Qt.Key.Key_Return)
        self._wait_for_path_hint()
        self.assertEqual(self.started[-1][0], str(folder))

    @staticmethod
    def _wait_for_picker_state(ready, timeout_ms=1000):
        """Pump events until the condition can be asserted by the caller."""
        for _ in range(timeout_ms // 10):
            if ready():
                break
            QTest.qWait(10)

    def test_quick_launch_timeout_ignores_old_result_and_retries_selected_folder(self):
        from threading import Event
        win = self.win
        folder = Path(self.tmp.name, 'lake-shore')
        folder.mkdir()
        win.working_dir_history = [str(folder)]
        self.app.processEvents()
        win._show_quick_launch_menu()
        field = win._ql_search
        field.setText('lake-shore')
        self.assertEqual(win._ql_timeout.interval(), 8000)
        win._ql_timeout.setInterval(400)
        release = Event()
        with patch('main_window.directory_error', side_effect=lambda path: release.wait(3) and ''):
            try:
                QTest.keyClick(field, Qt.Key.Key_Return, Qt.KeyboardModifier.ShiftModifier)
                old = win._ql_path_request
                self.assertIsNotNone(old)
                self.assertTrue(win._ql_timeout.isActive())
                # Wait for actual timer delivery, still well before the
                # simulated filesystem request can return on its own.
                self._wait_for_picker_state(win._ql_retry.isVisible, 1500)
                self.assertTrue(win._ql_retry.isVisible())
                self.assertIsNone(win._ql_path_request)
                self.assertEqual(field.text(), 'lake-shore')
                self.assertIn(str(folder), win.working_dir_history)
                win._ql_apply_path(old, str(folder), '')
                self.assertFalse(self.started)
                QTest.mouseClick(win._ql_retry, Qt.MouseButton.LeftButton)
                self.assertFalse(win._ql_retry.isVisible())
                self.assertIsNotNone(win._ql_path_request)
                win._ql_apply_path(old, str(folder), '')
                self.assertFalse(self.started)
            finally:
                release.set()
            self._wait_for_path_hint()
        self.assertEqual(len(self.started), 1)
        self.assertEqual(len(win.detached_windows), 1)

    def test_quick_launch_timeout_preview_never_auto_opens(self):
        win = self.win
        self.app.processEvents()
        win._show_quick_launch_menu()
        field = win._ql_search
        field.setText(self.tmp.name)
        win._ql_check_timed_out()
        self.assertTrue(win._ql_retry.isVisible())
        QTest.mouseClick(win._ql_retry, Qt.MouseButton.LeftButton)
        self._wait_for_path_hint()
        self.assertFalse(self.started)
        self.assertEqual(win._ql_list.currentItem().toolTip(), self.tmp.name)
        field.setText(self.tmp.name + os.sep)
        win._ql_check_timed_out()
        field.clear()
        self.assertFalse(win._ql_retry.isVisible())
        self.assertIsNone(win._ql_retry_target)

    def test_quick_launch_browse_timeout_retry(self):
        win = self.win
        self.app.processEvents()
        win._show_quick_launch_menu()
        with patch('main_window.QFileDialog.getExistingDirectory', return_value=self.tmp.name):
            win._quick_launch_browse()
        win._ql_check_timed_out()
        self.assertFalse(win._ql_popup.isVisible())
        self.assertIsNotNone(win._ql_browse_retry)
        win._ql_browse_retry.click()
        self._wait_for_path_hint()
        self.assertIsNone(win._ql_browse_retry)
        self.assertEqual(self.started[0][0], self.tmp.name)

    def test_quick_launch_slow_check_is_cancelable_and_deduplicated(self):
        from threading import Event, get_ident

        win = self.win
        folder = Path(self.tmp.name, 'wetland')
        folder.mkdir()
        win.working_dir_history = [str(folder)]
        self.app.processEvents()
        win._show_quick_launch_menu()
        field = win._ql_search
        field.setText('wetland')
        from quick_launch import directory_error as real
        release, done = Event(), Event()
        calls = []

        def slow_check(path):
            if path == str(folder):
                calls.append(get_ident())
                release.wait(2)
                done.set()
            return real(path)

        with patch('main_window.directory_error', slow_check):
            try:
                QTest.keyClick(field, Qt.Key.Key_Return)
                QTest.keyClick(field, Qt.Key.Key_Return)
                QTest.qWait(100)
                self.assertFalse(win._ql_checking.isVisible())
                self._wait_for_picker_state(win._ql_checking.isVisible)
                self.assertTrue(win._ql_checking.isVisible())
                self.assertEqual(len(calls), 1)
                self.assertNotIn(get_ident(), calls)
                field.setText('different')
                self.assertFalse(win._ql_checking.isVisible())
            finally:
                release.set()
            self.assertTrue(done.wait(1))
            QTest.qWait(60)
        self.assertFalse(self.started)
        self.assertTrue(win._ql_popup.isVisible())
        self.assertEqual(field.text(), 'different')

    def test_quick_launch_escape_ignores_late_result_on_reopen(self):
        win = self.win
        self.app.processEvents()
        win._show_quick_launch_menu()
        with patch.object(win, '_ql_check_path'):
            QTest.keyClick(win._ql_search, Qt.Key.Key_Return)
            request = win._ql_path_request
            self.assertIsNotNone(request)
            QTest.keyClick(win._ql_search, Qt.Key.Key_Escape)
            win._show_quick_launch_menu()
            win._ql_apply_path(request, self.tmp.name, '')
        self.assertFalse(self.started)
        self.assertTrue(win._ql_popup.isVisible())

    def test_quick_launch_hints_and_shift_return(self):
        win = self.win
        folder = Path(self.tmp.name) / 'arboretum'
        folder.mkdir()
        self.app.processEvents()
        win._show_quick_launch_menu()
        field = win._ql_search
        field.setText(str(folder))
        self.assertTrue(win._ql_window_hint.isVisible())
        QTest.keyPress(field, Qt.Key.Key_Shift)
        self.assertTrue(win._ql_window_hint.property('highlight'))
        QTest.keyRelease(field, Qt.Key.Key_Shift)
        self.assertFalse(win._ql_window_hint.property('highlight'))
        QTest.keyClick(field, Qt.Key.Key_Return, Qt.KeyboardModifier.ShiftModifier)
        self._wait_for_path_hint()
        self.assertEqual(len(win.detached_windows), 1)
        self.assertEqual(self.started[-1][0], str(folder))
        QTest.mouseClick(win.quick_launch_btn, Qt.MouseButton.LeftButton)
        self.assertTrue(win._ql_popup.isVisible())
        self.assertFalse(win._ql_window_hint.property('highlight'))
        field.setText('arboretum')
        QTest.keyClick(field, Qt.Key.Key_Return)
        self._wait_for_path_hint()
        self.assertEqual(len(win.detached_windows), 1)
        self.assertEqual(len(self.started), 2)

    def test_quick_launch_six_full_rows(self):
        win = self.win
        root = Path(self.tmp.name)
        win.working_dir_history = [str(root / f'orchard-{i}') for i in range(25)]
        win.working_dir_history.append(str(root / ('meadow-' * 15)))
        self.app.processEvents()
        win._show_quick_launch_menu()
        listing = win._ql_list
        footer = win._ql_footer
        self.assertLess(listing.geometry().bottom(), footer.y())
        for size in (0, 14, 18, 12):
            win._gui_font_size = size
            win._apply_gui_font()
            for query in ('orchard', ''):
                win._ql_search.setText(query)
                self.app.processEvents()
                self.assertEqual(listing.horizontalScrollBar().isVisible(), not query)
                self.assertEqual(listing.verticalScrollBar().width(), 10)
                self.assertLess(listing.geometry().bottom(), footer.y())
                for first in (0, 3, listing.count() - 6):
                    listing.verticalScrollBar().setValue(first)
                    self.app.processEvents()
                    with self.subTest(size=size, query=query, first=first):
                        self.assertEqual(listing.visualItemRect(listing.item(first)).top(), 0)
                        bottom = listing.visualItemRect(listing.item(first + 5)).bottom()
                        self.assertEqual(bottom, listing.viewport().rect().bottom())

    def test_quick_launch_mixed_font_heights_keep_six_rows(self):
        from PyQt6.QtGui import QFont

        win = self.win
        win.working_dir_history = [str(Path(self.tmp.name) / f'meadow-{n}') for n in range(12)]
        self.app.processEvents()
        win._show_quick_launch_menu()
        listing = win._ql_list
        normal_height = listing.viewport().height()
        # Model a fallback font with taller glyphs in the middle of the list.
        tall = QFont(listing.font())
        tall.setPixelSize(normal_height // 6 + 12)
        listing.item(7).setFont(tall)
        win._ql_fit_rows()
        self.app.processEvents()
        self.assertGreater(listing.viewport().height(), normal_height)
        for first in (0, 4, listing.count() - 6):
            listing.verticalScrollBar().setValue(first)
            self.app.processEvents()
            self.assertEqual(listing.visualItemRect(listing.item(first)).top(), 0)
            self.assertEqual(listing.visualItemRect(listing.item(first + 5)).bottom(),
                             listing.viewport().rect().bottom())
        win._ql_search.setText("meadow-0")
        self.app.processEvents()
        self.assertLess(listing.viewport().height(), 6 * tall.pixelSize())

    def test_quick_launch_scroll_moves_only_overflowing_names(self):
        win = self.win
        root = Path(self.tmp.name)
        win.working_dir_history = [str(root / ('garden-' * 14 + 'atlas')), str(root / 'fern')]
        self.app.processEvents()
        win._show_quick_launch_menu()
        listing = win._ql_list
        bar = listing.horizontalScrollBar()
        self.assertGreater(bar.maximum(), 0)

        def snapshot(row):
            rect = listing.visualItemRect(listing.item(row)).intersected(listing.viewport().rect())
            rect.setWidth(180)
            return listing.viewport().grab(rect).toImage()

        long_row, short_row = snapshot(1), snapshot(2)
        bar.setValue(bar.maximum())
        self.assertNotEqual(snapshot(1), long_row)
        self.assertEqual(snapshot(2), short_row)
        win._ql_search.setText('fern')
        self.assertFalse(bar.isVisible())
        self.assertEqual(bar.value(), 0)

    def test_quick_launch_long_label_keeps_suffix_and_full_path(self):
        win = self.win
        name = 'orchard-' + '苗圃-' * 18 + 'atlas'
        folder = Path(self.tmp.name, name)
        folder.mkdir()
        win.working_dir_history = [str(folder)]
        self.app.processEvents()
        win._show_quick_launch_menu()
        win._ql_search.setText('atlas')
        listing = win._ql_list
        item = listing.currentItem()
        self.assertEqual(item.toolTip(), str(folder))
        self.assertEqual(item.text(), '📁 ' + name)
        bar = listing.horizontalScrollBar()
        self.assertTrue(bar.isVisible())
        self.assertGreater(bar.maximum(), 0)
        pos = listing.viewport().rect().center()
        pos.setY(listing.visualItemRect(item).center().y())
        win._ql_position_remove(pos)
        button_rect = win._ql_remove.geometry()
        bar.setValue(bar.maximum())
        win._ql_position_remove(pos)
        self.assertEqual(win._ql_remove.geometry(), button_rect)
        self.assertLess(listing.visualItemRect(item).left(), 0)
        self.assertEqual(listing.itemAt(button_rect.center()), item)
        QTest.keyClick(win._ql_search, Qt.Key.Key_Return)
        self._wait_for_path_hint()
        self.assertEqual(self.started[-1][0], str(folder))

    def test_quick_launch_parent_match_keeps_text_style(self):
        win = self.win
        root = Path(self.tmp.name)
        folder = str(root / 'River[2]' / '苗圃')
        win.working_dir_history = [folder, str(root / 'river2' / 'seeds')]
        self.app.processEvents()
        win._show_quick_launch_menu()
        win._ql_search.setText('rivER[2] 苗')
        listing = win._ql_list
        self.assertEqual(listing.count(), 1)
        self.assertEqual(listing.item(0).toolTip(), folder)
        self.assertIn('River[2]', listing.item(0).text())
        self.assertNotIn(str(root), listing.item(0).text())
        # Changing the matched substring must not restyle either row state.
        for row in (0, -1):
            win._ql_search.setText('rivER[2] 苗')
            listing.setCurrentRow(row)
            before = listing.viewport().grab().toImage()
            win._ql_search.setText('[2] 圃')
            listing.setCurrentRow(row)
            self.assertEqual(listing.viewport().grab().toImage(), before)
        win._ql_search.setText('苗')
        self.assertNotIn('River[2]', listing.item(0).text())

    def test_quick_launch_word_start_beats_interior_match(self):
        from quick_launch import directory_results

        names = ['pineapple', 'red_apple', 'green-apple', 'wild apple', 'applewood',
                 'apple', 'apple/notes', 'crabapple']
        dirs = [('history', os.path.normpath(name), name.split('/')[-1]) for name in names]
        results = directory_results(dirs, 'APPle', {})
        self.assertEqual([row[1] for row in results],
                         [dirs[i][1] for i in (5, 4, 1, 2, 3, 0, 7, 6)])
        self.assertEqual([row[1] for row in directory_results(dirs, '', {})],
                         [row[1] for row in dirs])

    def test_quick_launch_adjacent_ordered_and_reversed_keywords(self):
        win = self.win
        root = Path(self.tmp.name)
        names = ('flower_blue', 'blue_spring_flower', 'local_blue-flower', 'blue_flower',
                 'blue_flower/archive', 'blue flower-beds')
        paths = [str(root / name) for name in names]
        Path(paths[-1]).mkdir()
        win.working_dir_history = paths.copy()
        self.app.processEvents()
        win._show_quick_launch_menu()
        field, listing = win._ql_search, win._ql_list
        field.setText('BLUE flo')
        self.assertEqual([listing.item(i).toolTip() for i in range(listing.count())],
                         [paths[i] for i in (5, 2, 3, 1, 0, 4)])
        field.setText('flower  blue')
        self.assertEqual(listing.currentItem().toolTip(), paths[0])
        self.assertEqual(listing.count(), len(paths))
        field.setText('blue flo')
        QTest.keyClick(field, Qt.Key.Key_Return)
        self._wait_for_path_hint()
        self.assertEqual(self.started[-1][0], paths[-1])

    def test_quick_launch_rank_and_enter(self):
        win = self.win
        root = Path(self.tmp.name)
        paths = [str(root / part) for part in
                 ('cedar/archive', 'red-cedar', 'cedar-west', 'cedar-east', 'cedar')]
        Path(paths[-1]).mkdir()
        win.working_dir_history = paths.copy()
        self.app.processEvents()
        win._show_quick_launch_menu()
        listing = win._ql_list
        original = [listing.item(i).text() for i in range(listing.count())]
        win._ql_search.setText('CEDAR')
        self.assertEqual([listing.item(i).toolTip() for i in range(listing.count())],
                         [paths[i] for i in (4, 2, 3, 1, 0)])
        win._ql_search.clear()
        self.assertEqual([listing.item(i).text() for i in range(listing.count())], original)
        win._ql_search.setText('cedar')
        QTest.keyClick(win._ql_search, Qt.Key.Key_Return)
        self._wait_for_path_hint()
        self.assertEqual(self.started[-1][0], paths[-1])

    def test_quick_launch_clear_button_preserves_popup_and_focus(self):
        from PyQt6.QtWidgets import QToolButton
        win = self.win
        self.app.processEvents()
        win._show_quick_launch_menu()
        field = win._ql_search
        count = win._ql_list.count()
        width = win._ql_popup.width()
        hint = field.sizeHint().width()
        field.setText('missing-orchard')
        QTest.qWait(200)
        self.assertEqual(field.sizeHint().width(), hint)
        self.assertEqual(win._ql_popup.width(), width)
        self.assertTrue(win._ql_empty.isVisible())
        button = field.findChild(QToolButton)
        self.assertTrue(button.isVisible())
        QTest.mouseClick(button, Qt.MouseButton.LeftButton)
        self.assertEqual(field.text(), '')
        self.assertEqual(win._ql_list.count(), count)
        self.assertTrue(win._ql_popup.isVisible())
        self.assertIs(win._ql_popup.focusWidget(), field)
        self.assertFalse(button.isVisible())
        field.setText('orchard')
        win._ql_hide()
        win._show_quick_launch_menu()
        self.assertEqual(field.text(), '')
        self.assertFalse(button.isVisible())
        self.assertEqual(field.textMargins().right(), 0)
        self.assertEqual(win._ql_list.count(), count)
        self.assertFalse(self.started)

    def test_quick_launch_shortest_unique_parent_hints(self):
        win = self.win
        root = Path(self.tmp.name)
        paths = [str(root / part) for part in
                 ('east/plots/maps', 'west/plots/maps', 'garden/maps', 'seeds')]
        win._window_cwd = paths[0]
        win.working_dir_history = paths.copy()
        self.app.processEvents()
        win._show_quick_launch_menu()
        listing = win._ql_list
        for query in ('', 'maps'):
            win._ql_search.setText(query)
            for row, suffix in enumerate(('east/plots', 'west/plots', 'garden')):
                item = listing.item(row)
                self.assertEqual(item.toolTip(), paths[row])
                self.assertTrue(item.text().endswith(os.path.normpath(suffix)))
                self.assertNotIn(str(root), item.text())
            if not query:
                self.assertEqual(listing.item(3).text(), '📁 seeds')
        win._ql_search.setText('west maps')
        self.assertEqual(listing.count(), 1)
        self.assertEqual(listing.currentItem().toolTip(), paths[1])

    def test_quick_launch_hover_without_mouse_move_and_after_filter(self):
        win = self.win
        root = Path(self.tmp.name)
        paths = [str(root / name) for name in ('orchard', 'river-map', 'river-guide', 'river/notes')]
        win.working_dir_history = paths.copy()
        self.app.processEvents()
        win._show_quick_launch_menu()
        QTest.qWait(100)
        listing = win._ql_list
        viewport = listing.viewport()

        def point(row):
            return listing.visualItemRect(listing.item(row)).center()

        def background(row):
            pixmap = viewport.grab()
            y = int(point(row).y() * pixmap.devicePixelRatio())
            return pixmap.toImage().pixelColor(pixmap.width() // 2, y).name()

        # Simulate a Tool window receiving no native mouse events.
        with patch('main_window.QCursor') as cursor:
            cursor.pos.return_value = viewport.mapToGlobal(point(2))
            win._ql_check_pointer()
            self.assertTrue(win._ql_remove.isVisible())
            self.assertEqual(win._ql_remove_path, paths[1])
            self.assertEqual(background(2), '#3d3d5c')
            # A checkout under /private also matches 'riv' in its parent path.
            win._ql_search.setText('river')
            self.assertEqual(win._ql_remove_path, paths[3])
            self.assertTrue(win._ql_remove.isVisible())
            self.assertEqual(background(2), '#3d3d5c')
            cursor.pos.return_value = viewport.mapToGlobal(point(1))
            self.assertTrue(win._ql_hover_timer.isActive())
            self._wait_for_picker_state(lambda: win._ql_remove_path == paths[2])
            self.assertEqual(win._ql_remove_path, paths[2])
            self.assertEqual(background(1), '#3d3d5c')
            self.assertEqual(listing.currentRow(), 0)
            cursor.pos.return_value = win._ql_search.mapToGlobal(win._ql_search.rect().center())
            win._ql_check_pointer()
            self.assertFalse(win._ql_remove.isVisible())
            self.assertNotEqual(background(1), '#3d3d5c')
        win._ql_hide()
        self.assertFalse(win._ql_hover_timer.isActive())

    def test_quick_launch_keyboard_suppresses_hover_until_pointer_moves(self):
        win = self.win
        root = Path(self.tmp.name)
        paths = [str(root / f'brook-{i}') for i in range(12)]
        win.working_dir_history = paths.copy()
        self.app.processEvents()
        win._show_quick_launch_menu()
        QTest.qWait(100)
        listing = win._ql_list
        viewport = listing.viewport()
        point = listing.visualItemRect(listing.item(3)).center()

        def hovered():
            pixmap = viewport.grab()
            y = int(point.y() * pixmap.devicePixelRatio())
            return pixmap.toImage().pixelColor(pixmap.width() // 2, y).name() == '#3d3d5c'

        with patch('main_window.QCursor') as cursor:
            cursor.pos.return_value = viewport.mapToGlobal(point)
            win._ql_sync_hover()
            self.assertTrue(hovered())
            self.assertTrue(win._ql_remove.isVisible())
            QTest.keyClick(win._ql_search, Qt.Key.Key_Down)
            self.assertEqual(listing.currentRow(), 1)
            self.assertFalse(win._ql_remove.isVisible())
            self.assertFalse(hovered())
            listing.verticalScrollBar().setValue(1)
            win._ql_sync_hover()
            self.assertFalse(hovered())
            self.assertFalse(win._ql_remove.isVisible())
            point.setX(point.x() + 4)
            cursor.pos.return_value = viewport.mapToGlobal(point)
            win._ql_check_pointer()
            self.assertTrue(hovered())
            self.assertTrue(win._ql_remove.isVisible())
            self.assertEqual(listing.currentRow(), 1)
            QTest.keyClicks(win._ql_search, 'brook')
            self.assertFalse(hovered())
            self.assertFalse(win._ql_remove.isVisible())

    def test_quick_launch_shift_delete_uses_selection_and_supports_undo(self):
        from PyQt6.QtGui import QKeyEvent

        win = self.win
        folders = [Path(self.tmp.name, 'plot-' + name) for name in ('east', 'west', 'north')]
        for folder in folders:
            folder.mkdir()
        win.working_dir_history = [str(folder) for folder in folders]
        self.app.processEvents()
        win._show_quick_launch_menu()
        field, listing = win._ql_search, win._ql_list
        shift = Qt.KeyboardModifier.ShiftModifier
        QTest.keyClick(field, Qt.Key.Key_Delete, shift)
        self.assertFalse(win._ql_removed)
        field.setText('plot-')
        QTest.keyClick(field, Qt.Key.Key_Down)
        win._ql_position_remove(listing.visualItemRect(listing.item(0)).center())
        QTest.keyClick(field, Qt.Key.Key_Delete, shift)
        self.assertEqual(win._ql_removed[-1][0], str(folders[1]))
        self.assertEqual(listing.currentItem().toolTip(), str(folders[2]))
        self.app.sendEvent(field, QKeyEvent(QEvent.Type.KeyPress, Qt.Key.Key_Delete, shift, '', True))
        self.assertEqual(len(win._ql_removed), 1)
        self.assertTrue(win._ql_popup.isVisible())
        self.assertEqual(field.text(), 'plot-')
        QTest.mouseClick(win._ql_undo, Qt.MouseButton.LeftButton)
        self.assertEqual(listing.count(), 3)
        self.assertTrue(all(folder.is_dir() for folder in folders))
        field.setText(str(folders[1]))
        self._wait_for_path_hint()
        QTest.keyClick(field, Qt.Key.Key_Delete, shift)
        self.assertFalse(win._ql_removed)
        self.assertFalse(self.started)

    def _quick_launch_pointer(self):
        # QTest sends window events without moving the system cursor. Keep
        # the hover timer and simulated events on the same popup coordinate.
        popup = self.win._ql_popup
        pointer = patch('main_window.QCursor')
        cursor = pointer.start()
        self.addCleanup(pointer.stop)

        def move(pos):
            cursor.pos.side_effect = lambda: popup.mapToGlobal(pos)
            QTest.mouseMove(popup.windowHandle(), pos)

        return move

    def test_quick_launch_remove_and_undo_history(self):
        import app_config
        from i18n import t

        win = self.win
        paths = [str(Path(self.tmp.name, name)) for name in ('north/maps', 'notes', 'south/maps')]
        for path in paths:
            Path(path).mkdir(parents=True)
        app_config.update_config({
            'working_dir_history': paths, 'working_dir_freq': dict.fromkeys(paths, 5),
            'working_dir_removed': [os.getcwd()], 'working_dir_manual_order': True,
        })
        win._reload_dir_history_from_config()
        stale = self.MW()
        win.detached_windows.append(stale)
        self.app.processEvents()
        win._show_quick_launch_menu()
        listing = win._ql_list
        button = win._ql_remove
        move = self._quick_launch_pointer()

        def hover(row):
            item = listing.item(row)
            move(listing.viewport().mapTo(win._ql_popup, listing.visualItemRect(item).center()))
            self.app.processEvents()
            # Windows may coalesce mouse moves. Allow the popup's normal
            # hover timer to catch up without sending another event.
            data = item.data(Qt.ItemDataRole.UserRole)
            expected = bool(data and data[0] == "history")
            self._wait_for_picker_state(lambda: button.isVisible() == expected)

        hover(0)
        self.assertFalse(button.isVisible())
        hover(1)
        self.assertTrue(button.isVisible())
        self.assertEqual(button.toolTip(), t('quick_launch.remove'))
        hover(listing.count() - 1)
        self.assertFalse(button.isVisible())
        win._ql_search.setText('maps')
        for count in (1, 0):
            hover(0)
            self.assertTrue(button.isVisible())
            pos = button.mapTo(win._ql_popup, button.rect().center())
            move(pos)
            # A delayed leave can follow a layout change even while the
            # pointer remains over the button. Recover without another move.
            QApplication.sendEvent(listing.viewport(), QEvent(QEvent.Type.Leave))
            # A loaded desktop can deliver the hover timer late. Keep the
            # original click coordinate so a moving button still fails.
            self._wait_for_picker_state(lambda: win._ql_popup.childAt(pos) is button)
            self.assertIs(win._ql_popup.childAt(pos), button, (
                count, win._ql_popup.isVisible(), win._ql_hover_timer.isActive(),
                button.isVisible(), button.geometry(), pos, win._ql_pointer,
                listing.viewport().geometry(), listing.visualItemRect(listing.item(0)),
            ))
            QTest.mouseClick(win._ql_popup.windowHandle(), Qt.MouseButton.LeftButton, pos=pos)
            self.app.processEvents()
            self.assertTrue(win._ql_popup.isVisible())
            self.assertTrue(win._ql_undo.isVisible())
            self.assertEqual(win._ql_search.text(), 'maps')
            self.assertEqual(listing.count(), count)
        self.assertTrue(win._ql_empty.isVisible())
        stale._save_config()
        self.assertEqual(app_config.read_config()['working_dir_history'], [paths[1]])
        self.assertTrue(all(Path(p).is_dir() for p in paths))
        for expected in (paths[1:], paths):
            QTest.mouseClick(win._ql_undo, Qt.MouseButton.LeftButton)
            config = app_config.read_config()
            self.assertEqual(config['working_dir_history'], expected)
            self.assertTrue(config['working_dir_manual_order'])
            self.assertEqual(config['working_dir_freq'][expected[-1]], 5)
        self.assertTrue(win._ql_window_hint.isVisible())
        self.assertEqual(self.started, [])

    def test_quick_launch_remove_preserves_scroll_and_keyboard_selection(self):
        win = self.win
        paths = [str(Path(self.tmp.name, f'fern-{i}')) for i in range(15)]
        win.working_dir_history = paths.copy()
        self.app.processEvents()
        win._show_quick_launch_menu()
        listing = win._ql_list
        listing.setCurrentRow(8)
        listing.verticalScrollBar().setValue(5)
        pos = listing.viewport().mapTo(win._ql_popup, listing.visualItemRect(listing.item(6)).center())
        move = self._quick_launch_pointer()
        move(pos)
        QTest.qWait(win._ql_hover_timer.interval() + 20)
        self.assertTrue(win._ql_remove.isVisible())
        self.assertEqual(win._ql_remove_path, paths[5])
        QTest.mouseClick(win._ql_remove, Qt.MouseButton.LeftButton)
        self.assertNotIn(paths[5], win.working_dir_history)
        self.assertEqual(listing.verticalScrollBar().value(), 5)
        self.assertEqual(listing.currentItem().toolTip(), paths[7])
        win._ql_hide()
        self.assertFalse(win._ql_removed)
        win._show_quick_launch_menu()
        self.assertTrue(win._ql_tab_hint.isVisible())

    def test_quick_launch_removal_timeout_and_path_hint(self):
        import app_config
        win = self.win
        folder = Path(self.tmp.name, 'fern-study')
        folder.mkdir()
        win.working_dir_history = [str(folder)]
        self.app.processEvents()
        win._show_quick_launch_menu()
        listing = win._ql_list
        win._ql_search.setText(str(folder))
        self._wait_for_path_hint()
        move = self._quick_launch_pointer()
        move(listing.viewport().mapTo(win._ql_popup, listing.visualItemRect(listing.item(0)).center()))
        self.assertFalse(win._ql_remove.isVisible())
        win._ql_search.clear()
        move(listing.viewport().mapTo(win._ql_popup, listing.visualItemRect(listing.item(1)).center()))
        self.assertTrue(win._ql_remove.isVisible())
        QTest.mouseClick(win._ql_remove, Qt.MouseButton.LeftButton)
        self.assertTrue(win._ql_undo.isVisible())
        win._ql_undo_timer.start(20)
        self._wait_for_picker_state(win._ql_tab_hint.isVisible)
        self.assertTrue(win._ql_tab_hint.isVisible())
        self.assertFalse(win._ql_removed)
        config = app_config.read_config()
        self.assertFalse(config.get('working_dir_manual_order'))
        self.assertIn(str(folder), config['working_dir_removed'])

    def _wait_for_path_hint(self):
        for _ in range(100):
            if self.win._ql_path_request is None:
                return
            QTest.qWait(20)
        self.fail("Path validation did not finish")

    def test_quick_launch_open_path_hint_click_and_keys(self):
        from i18n import t
        win = self.win
        folder = Path(self.tmp.name) / 'Garden notes'
        folder.mkdir()
        win.working_dir_history = [str(folder)]
        self.app.processEvents()
        for action in ('click', 'enter', 'shift'):
            win._show_quick_launch_menu()
            listing = win._ql_list
            win._ql_search.setText(str(folder))
            self._wait_for_path_hint()
            self.assertEqual(listing.count(), 1)
            item = listing.currentItem()
            self.assertIn(t('quick_launch.open', name=folder.name), item.text())
            self.assertIn('↵ Enter', item.text())
            self.assertEqual(item.toolTip(), str(folder))
            self.assertFalse(win._ql_empty.isVisible())
            if action == 'click':
                QTest.mouseClick(listing.viewport(), Qt.MouseButton.LeftButton,
                                 pos=listing.visualItemRect(item).center())
            else:
                mods = Qt.KeyboardModifier.ShiftModifier if action == 'shift' else Qt.KeyboardModifier.NoModifier
                QTest.keyClick(win._ql_search, Qt.Key.Key_Return, mods)
            self._wait_for_path_hint()
            self.assertFalse(win._ql_popup.isVisible())
            self.assertEqual(self.started[-1][0], str(folder))
            self.assertEqual(len(win.detached_windows), int(action == 'shift'))
        self.assertEqual(len(self.started), 3)

    def test_quick_launch_missing_history_remove_undo_and_retry(self):
        from i18n import t
        win = self.win
        path = Path(self.tmp.name, 'seasonal-plot')
        win.working_dir_history = [str(path)]
        self.app.processEvents()
        win._show_quick_launch_menu()
        field = win._ql_search
        field.setText('seasonal')
        listing = win._ql_list
        item = listing.currentItem()
        self.assertNotIn(t('quick_launch.missing'), item.text())
        with patch.object(win, '_styled_message_box') as warning:
            QTest.mouseClick(listing.viewport(), Qt.MouseButton.LeftButton,
                             pos=listing.visualItemRect(item).center())
            QTest.keyClick(field, Qt.Key.Key_Return, Qt.KeyboardModifier.ShiftModifier)
            self._wait_for_path_hint()
            warning.assert_not_called()
        self.assertEqual(item.text().count(t('quick_launch.missing')), 1)
        self.assertTrue(win._ql_popup.isVisible())
        self.assertEqual(field.text(), 'seasonal')
        self.assertEqual(self.started, [])
        self.assertFalse(win.detached_windows)
        win._ql_position_remove(listing.visualItemRect(item).center())
        QTest.mouseClick(win._ql_remove, Qt.MouseButton.LeftButton)
        self.assertEqual(listing.count(), 0)
        QTest.mouseClick(win._ql_undo, Qt.MouseButton.LeftButton)
        self.assertIn(t('quick_launch.missing'), listing.currentItem().text())
        path.mkdir()
        QTest.keyClick(field, Qt.Key.Key_Return)
        self._wait_for_path_hint()
        self.assertFalse(win._ql_popup.isVisible())
        self.assertEqual(self.started[-1][0], str(path))

    def test_quick_launch_path_feedback_and_stale_results(self):
        from i18n import t
        win = self.win
        root = Path(self.tmp.name)
        missing = root / 'removed'
        document = root / 'index.txt'
        document.touch()
        win.working_dir_history = [str(missing)]
        self.app.processEvents()
        win._show_quick_launch_menu()
        for path in (missing, document):
            win._ql_search.setText(str(path))
            self._wait_for_path_hint()
            if path == missing:
                self.assertFalse(win._ql_empty.isVisible())
                self.assertIn(t('quick_launch.missing'), win._ql_list.item(0).text())
                self.assertEqual(win._ql_list.item(0).toolTip(), str(missing))
            else:
                self.assertTrue(win._ql_empty.isVisible())
                self.assertEqual(win._ql_empty.text(), t('quick_launch.missing'))
            self.assertIsNone(win._ql_list.currentItem())
        win._ql_search.setText(str(root))
        old = win._ql_path_request
        win._ql_search.setText('absent-keyword')
        win._ql_apply_path(old, str(root), '')
        self.assertTrue(win._ql_empty.isVisible())
        self.assertEqual(win._ql_empty.text(), t('quick_launch.no_matches'))
        self.assertEqual(win._ql_list.count(), 0)
        win._ql_search.clear()
        self.assertFalse(win._ql_empty.isVisible())
        self.assertIsNotNone(win._ql_list.currentItem())
        self.assertFalse(self.started)

    def test_quick_launch_partial_path_needs_explicit_selection(self):
        win = self.win
        folder = Path(self.tmp.name) / 'arboretum'
        folder.mkdir()
        win.working_dir_history = [str(folder)]
        self.app.processEvents()
        win._show_quick_launch_menu()
        win._ql_search.setText(str(folder)[:-2])
        self._wait_for_path_hint()
        self.assertEqual(win._ql_list.count(), 1)
        QTest.keyClick(win._ql_search, Qt.Key.Key_Return)
        self._wait_for_path_hint()
        self.assertFalse(self.started)
        QTest.keyClick(win._ql_search, Qt.Key.Key_Down)
        self._wait_for_path_hint()
        QTest.keyClick(win._ql_search, Qt.Key.Key_Return)
        self._wait_for_path_hint()
        self.assertEqual(self.started[0][0], str(folder))

    def test_quick_launch_browse_stays_available(self):
        win = self.win
        folder = Path(self.tmp.name) / 'orchard'
        folder.mkdir()
        win.working_dir_history = [str(folder / f'plot-{i}') for i in range(30)]
        for choice in ('', str(folder)):
            win._show_quick_launch_menu()
            hint_pos = win._ql_window_hint.mapToGlobal(win._ql_window_hint.rect().center())
            win._ql_list.scrollToBottom()
            self.assertGreater(win._ql_list.verticalScrollBar().value(), 0)
            self.assertEqual(win._ql_window_hint.mapToGlobal(win._ql_window_hint.rect().center()), hint_pos)
            win._ql_search.setText('no-matching-directory')
            self.assertEqual(win._ql_list.count(), 0)
            self.assertTrue(win._ql_browse.isVisible())
            with patch('main_window.QFileDialog.getExistingDirectory', return_value=choice) as picker:
                QTest.mouseClick(win._ql_browse, Qt.MouseButton.LeftButton)
                picker.assert_called_once()
            self._wait_for_path_hint()
            self.assertFalse(win._ql_popup.isVisible())
            self.assertEqual(len(self.started), int(bool(choice)))
        self.assertEqual(self.started[0][0], str(folder))

    def test_empty_path_does_not_start_a_session(self):
        self.win.working_dir_combo.setCurrentText('  ')
        self.win.open_dir_window_btn.click()
        QTest.qWait(150)
        self.assertEqual(self.started, [])
        self.assertEqual(self.win.detached_windows, [])

    def test_enter_with_history_suggestions_switches_to_typed_parent_directory(self):
        target = Path(self.tmp.name) / 'projects'
        child = target / 'recent-project'
        child.mkdir(parents=True)
        self.win._add_to_dir_history(str(child))
        self.win._toggle_explorer_panel()
        edit = self.win.working_dir_combo.lineEdit()
        edit.setFocus()
        edit.selectAll()
        QTest.keyClicks(edit, str(target) + os.sep)
        self.app.processEvents()
        edit.setText(str(target) + os.sep)
        self.win._dir_completer.setCompletionPrefix(edit.text())
        self.win._dir_completer.complete()
        self.app.processEvents()
        self.assertTrue(self.win._dir_completer.popup().isVisible())
        QTest.keyClick(self.win._dir_completer.popup(), Qt.Key.Key_Return)
        self.app.processEvents()
        self.assertEqual(os.path.normpath(self.win._window_cwd), str(target))
        self.assertEqual(os.path.normpath(self.win.explorer_panel._current_path), str(target))
        self.assertFalse(self.win._dir_completer.popup().isVisible())

    def test_button_retranslates_at_runtime(self):
        import i18n
        language = i18n.get_language()
        try:
            for value, expected in [('en', 'Open as New Window'), ('zh', '在新窗口打开')]:
                i18n.set_language(value)
                self.win._apply_language()
                self.assertEqual(self.win.open_dir_window_btn.text(), expected)
                self.assertEqual(self.win.dir_back_btn.text(),
                                 '← Back' if value == 'en' else '← 返回')
        finally:
            i18n.set_language(language)

    def test_turkish_terminal_spring_click_and_restore(self):
        from PyQt6.QtCore import QTimer
        from PyQt6.QtGui import QContextMenuEvent
        from PyQt6.QtWidgets import QMenu
        import app_config
        import i18n

        self.addCleanup(i18n.set_language, i18n.get_language())
        window = self.win
        self.assertTrue(window._spring_mode_enabled)
        picker = window.lang_combo
        self.assertTrue(QTest.qWaitForWindowExposed(window))
        picker.showPopup()
        self.app.processEvents()
        view = picker.view()
        index = picker.model().index(picker.findData('tr'), 0)
        view.scrollTo(index)
        self.assertTrue(QTest.qWaitForWindowExposed(view.window()))
        self.app.processEvents()
        self.assertTrue(view.isVisible())
        self.assertTrue(view.viewport().rect().contains(view.visualRect(index).center()))
        QTest.mouseClick(view.viewport(), Qt.MouseButton.LeftButton,
                         pos=view.visualRect(index).center())
        self.assertEqual(window.start_btn.text(), 'Başlat')

        def click_spring(target, expected):
            terminal = target.terminal
            observed = []

            def click():
                menu = self.app.activePopupWidget()
                if isinstance(menu, QMenu):
                    for action in menu.actions():
                        if action.text() == 'Otomatik genişletme (tüm pencereler)':
                            observed.append(action.isChecked())
                            QTest.mouseClick(menu, Qt.MouseButton.LeftButton,
                                             pos=menu.actionGeometry(action).center())
                            break
                    menu.close()

            pos = terminal.rect().center()
            timer = QTimer(terminal)
            timer.setSingleShot(True)
            timer.timeout.connect(click)
            timer.start(100)
            self.app.sendEvent(terminal, QContextMenuEvent(
                QContextMenuEvent.Reason.Mouse, pos, terminal.mapToGlobal(pos)))
            timer.stop()
            self.assertEqual(observed, [expected])
            self.assertEqual(app_config.read_config()['spring_mode_enabled'], not expected)

        click_spring(window, True)
        restored = self.MW()
        window.detached_windows.append(restored)
        restored.show()
        self.app.processEvents()
        self.assertEqual(restored.lang_combo.currentText(), 'Türkçe')
        self.assertFalse(restored._remote_spring_checkbox.isChecked())
        with patch.object(type(window.terminal), 'start_process'):
            window._split_current_tab(whole_tab=True)
        left, right = window.tab_terminals[0]
        splitter = window._synced_tab_splitter(0)
        QTest.qWait(300)
        splitter.setSizes([300, 900])
        self.app.processEvents()
        before = left.width()
        self.assertLess(before, right.width())
        QTest.mouseClick(left, Qt.MouseButton.LeftButton)
        QTest.qWait(300)
        self.assertEqual(left.width(), before)

        click_spring(restored, False)
        self.assertTrue(window._remote_spring_checkbox.isChecked())
        QTest.mouseClick(left, Qt.MouseButton.LeftButton)
        # Mouse release starts a quiet period before the splitter animation.
        for _ in range(150):
            QTest.qWait(20)
            if left.width() > right.width() and getattr(splitter, '_spring_anim', None) is None:
                break
        self.assertIsNone(getattr(splitter, '_spring_anim', None))
        self.assertGreater(left.width(), right.width())

    def test_language_selection_persists_and_restores(self):
        import app_config
        import i18n
        self.addCleanup(i18n.set_language, i18n.get_language())
        for code, label, start, open_window in (
            ('de', 'Deutsch', 'Starten', 'In neuem Fenster öffnen'),
            ('it', 'Italiano', 'Avvia', 'Apri in una nuova finestra'),
            ('tr', 'Türkçe', 'Başlat', 'Yeni pencerede aç'),
            ('ru', 'Русский', 'Запустить', 'Открыть в новом окне'),
            ('pt', 'Português', 'Iniciar', 'Abrir em uma nova janela'),
            ('zh-TW', '繁體中文', '啟動', '在新視窗開啟'),
            ('fr', 'Français', 'Démarrer', 'Ouvrir dans une nouvelle fenêtre'),
            ('ko', '한국어', '시작', '새 창에서 열기'),
            ('ar', 'العربية', 'بدء', 'فتح في نافذة جديدة'),
            ('ja', '日本語', '起動', '新しいウィンドウで開く'),
            ('es', 'Español', 'Iniciar', 'Abrir en una ventana nueva'),
        ):
            with self.subTest(language=code):
                index = self.win.lang_combo.findData(code)
                self.assertGreaterEqual(index, 0)
                self.assertEqual(self.win.lang_combo.itemText(index), label)
                self.win.lang_combo.setCurrentIndex(index)
                self.assertEqual(self.win.start_btn.text(), start)
                self.assertEqual(self.win.open_dir_window_btn.text(), open_window)
                self.assertEqual(app_config.read_config()['language'], code)
                i18n.set_language('en')
                restored = self.MW()
                self.win.detached_windows.append(restored)
                self.assertEqual(i18n.get_language(), code)
                self.assertEqual(restored.lang_combo.currentData(), code)
                self.assertEqual(restored.start_btn.text(), start)
                self.assertEqual(restored.isRightToLeft(), code == 'ar')
                self.assertFalse(restored.terminal.isRightToLeft())
                if code in ('ko', 'ar', 'de', 'it', 'pt', 'zh-TW', 'ru', 'tr'):
                    self.assertNotEqual(QApplication.translate('QPlatformTheme', 'Cancel'), 'Cancel')

    def test_switch_language_with_search_and_transfer_dialogs_open(self):
        from i18n import get_language, set_language, t
        from transfer_progress import FileProgressDialog, ProgressText, TransferProgressDialog

        self.addCleanup(set_language, get_language())
        picker = self.win.lang_combo
        picker.setCurrentIndex(picker.findData("en"))
        self.win._show_shortcut_cheatsheet()
        sheet = self.win._cheatsheet_dialog
        sheet.search_input.setText("сохранить")
        destination = "/example/Документы"
        header = ProgressText("remote.pasting_progress", dst=destination)
        single = FileProgressDialog(header, 100, self.win)
        stats = ProgressText("remote.transfer_stats", prefix="12 MB / 50 MB · ",
                             rate="1 MB/s", eta="0:38")
        single.set_detail(stats)
        single.setValue(24)
        self.addCleanup(single.deleteLater)
        job = TransferProgressDialog(["Report", "Waiting", "Draft", "Notes"],
                                     parent=self.win, header=header, delay_ms=0)
        job.finish_row(0, error="EIO")
        job.set_active_rows([1], detail="12 MB / 50 MB")
        job.skip_row(2)
        job.hide_for_now()
        picker.setCurrentIndex(picker.findData("ru"))
        self.assertEqual(sheet.windowTitle(), t("shortcuts.cheatsheet_title"))
        self.assertEqual(sheet.search_input.text(), "сохранить")
        editor = sheet.tree.topLevelItem(2)
        self.assertFalse(editor.isHidden())
        self.assertEqual(editor.child(0).text(0), t("shortcuts.sc.edit_save"))
        self.assertFalse(editor.child(0).isHidden())
        self.assertFalse(job.isVisible())
        job.reopen()
        self.assertEqual(job._tree.headerItem().text(1), t("transfer.col_status"))
        self.assertEqual(job.row_status_text(0), t("transfer.state_failed", error="EIO"))
        self.assertEqual(job.row_status_text(1), "12 MB / 50 MB")
        self.assertEqual(job.row_status_text(2), t("transfer.state_skipped_user"))
        self.assertEqual(job.row_status_text(3), t("transfer.state_pending"))
        self.assertEqual(job._button.text(), t("transfer.cancel"))
        job.set_stage(ProgressText("explorer.pasting"), "24 MB")
        job._button.click()
        for code in ("de", "it", "pt", "zh-TW", "ru", "tr"):
            with self.subTest(language=code):
                picker.setCurrentIndex(picker.findData(code))
                self.assertEqual(single.value(), 24)
                self.assertEqual(single.labelText(), f"{header} · {stats}")
                self.assertEqual(single.windowTitle(), t("remote.title"))
                self.assertEqual(job._header.text(), str(header))
                self.assertEqual(job._tree.topLevelItem(0).text(0), "Report")
                self.assertEqual(job._button.text(), t("transfer.force_stop"))
                self.assertEqual(job.stage_text(), t("transfer.finishing_current"))
                self.assertTrue(job.was_canceled())
                self.assertFalse(job.was_force_canceled())
                self.assertEqual(sheet.search_input.text(), "сохранить")
                self.assertEqual(sheet.windowTitle(), t("shortcuts.cheatsheet_title"))
        job.finish_all()
        picker.setCurrentIndex(picker.findData("en"))
        self.assertEqual(job._button.text(), t("transfer.close"))
        self.assertEqual(job.row_status_text(3), t("transfer.state_skipped"))
        self.assertEqual(job.row_status_text(2), t("transfer.state_skipped_user"))
        job.close()

    def test_imported_language_survives_saving_an_already_open_window(self):
        import json
        import app_config
        import i18n
        from PyQt6.QtWidgets import QFileDialog
        from message_box import MessageBox as QMessageBox

        self.addCleanup(i18n.set_language, i18n.get_language())
        self.win.lang_combo.setCurrentIndex(self.win.lang_combo.findData("en"))
        other = self.MW()
        self.win.detached_windows.append(other)
        package = Path(self.tmp.name, "settings.json")
        for language in ("it", "pt", "de", "zh-TW", "ru", "tr"):
            package.write_text(json.dumps({
                "stellar_settings_export": 1, "settings": {"language": language},
            }), encoding="utf-8")
            with (patch.object(QFileDialog, "getOpenFileName", return_value=(str(package), "")),
                  patch.object(QMessageBox, "question", return_value=QMessageBox.StandardButton.Yes),
                  patch.object(self.win, "_styled_message_box")):
                self.win._import_settings_clicked()
            other._save_config()
            self.assertEqual(app_config.read_config()["language"], language)
            self.assertEqual(other.lang_combo.currentData(), language)
            self.assertEqual(self.win.lang_combo.currentData(), language)
            self.assertEqual(other.start_btn.text(), i18n.TRANSLATIONS["toolbar.start"][language])

    def test_toolbar_checkbox_spacing_tracks_visible_neighbours(self):
        from PyQt6.QtWidgets import QCheckBox

        win = self.win
        first = win.image_prefix_checkbox
        for pinned in (True, False, True):
            win._pin_toolbar_row2 = pinned
            win._relayout_toolbars()
            margins = win.gui_font_container.layout().contentsMargins()
            self.assertEqual((margins.left(), margins.right()), (0, 0))
            for adjacent in (True, False, True):
                win._apply_toolbar_config({'visible_buttons': {
                    'image_prefix_checkbox': True, 'image_local_checkbox': adjacent,
                    'window_nav_checkbox': False, 'icon_tint_checkbox': True,
                }})
                tint = win.icon_tint_checkbox
                self.assertEqual(tint.sizeHint(), QCheckBox.sizeHint(tint))
                if adjacent:
                    self.assertGreater(first.sizeHint().width(), QCheckBox.sizeHint(first).width())
                else:
                    self.assertEqual(first.sizeHint(), QCheckBox.sizeHint(first))

    def test_arabic_directory_and_toolbar_layout(self):
        from i18n import get_language, set_language, t
        from PyQt6.QtWidgets import QStyle, QStyleOptionButton

        self.addCleanup(set_language, get_language())
        self.win.resize(1505, 800)
        picker = self.win.lang_combo
        picker.setCurrentIndex(picker.findData('ar'))
        self.app.processEvents()

        path = '/archive/فنون/folio-12'
        edit = self.win.working_dir_combo.lineEdit()
        edit.setText(path)
        self.assertTrue(self.win.dir_toolbar.isRightToLeft())
        self.assertFalse(edit.isRightToLeft())
        self.assertEqual(edit.text(), path)
        self.assertIn('\u2066' + path + '\u2069', t('dir.current', cwd=path))

        for box in (self.win.image_local_checkbox, self.win.window_nav_checkbox,
                    self.win.icon_tint_checkbox):
            opt = QStyleOptionButton()
            box.initStyleOption(opt)
            opt.rect.setSize(box.sizeHint())
            contents = box.style().subElementRect(QStyle.SubElement.SE_CheckBoxContents, opt, box)
            self.assertGreaterEqual(contents.width(), box.fontMetrics().horizontalAdvance(box.text()))

    def test_language_selection_updates_all_existing_windows_and_navigators(self):
        import app_config
        from i18n import get_language, set_language, t
        from window_navigator import WindowNavigatorPanel

        original_language = get_language()
        other = self.MW()  # 隐藏窗口也应更新，重新显示时不能保留旧语言。
        self.win.detached_windows.append(other)
        floating_nav = WindowNavigatorPanel()
        self.addCleanup(floating_nav.deleteLater)
        other.nav_panel.search_input.setText("project")
        other._ensure_quick_launch_popup()
        page = other.tab_widget.currentWidget()
        tab_title = "ターミナル 1"
        other._apply_tab_name(0, tab_title)
        second = self.win._add_new_tab()
        self.win.tab_widget.setCurrentIndex(0)
        self.win._on_tab_session_ended(self.win.tab_terminals[second][0])
        self.win._on_openai_server_started(second, 8765)
        other._update_running_state(False)

        try:
            for source, language in [(self.win, 'fr'), (other, 'ja'), (self.win, 'es'),
                                     (other, 'ar'), (self.win, 'ru'), (other, 'ko'),
                                     (other, 'de'), (self.win, 'it'), (other, 'pt'),
                                     (self.win, 'zh-TW'), (other, 'tr'), (other, 'en'), (self.win, 'zh')]:
                with patch.object(source, '_save_config', wraps=source._save_config) as save:
                    source.lang_combo.setCurrentIndex(source.lang_combo.findData(language))
                    save.assert_called_once_with()
                self.assertEqual(get_language(), language)
                self.assertEqual(app_config.read_config()['language'], language)
                for window in (self.win, other):
                    self.assertEqual(window.isRightToLeft(), language == "ar")
                    self.assertEqual(window.lang_combo.currentData(), language)
                    self.assertEqual(window.start_btn.text(), t("toolbar.start"))
                    self.assertEqual(window.menuBar().actions()[0].text(), t("menu.file"))
                    self.assertEqual(window.browse_btn.text(), t("dir.browse"))
                    self.assertEqual(window.open_dir_window_btn.text(), t("dir.open_new_window"))
                    self.assertEqual(window.command_palette.line_edit.placeholderText(),
                                     t("palette.placeholder"))
                    self.assertIn(t("toolbar.start"),
                                  [command.title for command in window.command_palette._commands])
                    fold = window.nav_panel.fold_button
                    self.assertEqual(fold.accessibleName(), t(
                        "window.show_window_list" if fold.isChecked() else "window.hide_window_list"))
                    self.assertEqual(window.nav_panel.window_menu_button.accessibleName(),
                                     t("window.switch_window"))
                    self.assertEqual(window.nav_panel.search_input.placeholderText(),
                                     t("window.search_placeholder"))
                self.assertEqual(floating_nav.windowTitle(), t("window.navigator_title"))
                self.assertEqual(other.nav_panel.search_input.text(), "project")
                self.assertEqual(other._ql_search.placeholderText(), t("quick_launch.placeholder"))
                self.assertEqual(other.session_label.text(), t("status.stopped"))
                self.assertIs(other.tab_widget.currentWidget(), page)
                self.assertEqual(other.tab_widget.tabText(0), tab_title)
                default = t("terminal.default_name", n=1)
                self.assertEqual(self.win.tab_widget.tabText(0), default)
                self.assertEqual(self.win.windowTitle(), f"{default} - Smart Terminal")
                self.assertEqual(self.win.tab_widget.tabText(second),
                                 f"[API:8765] {t('terminal.default_name', n=2)} {t('status.tab_stopped')}")
        finally:
            set_language(original_language)

    def test_language_switch_with_split_panes_and_named_stopped_tab(self):
        from i18n import get_language, set_language, t
        self.addCleanup(set_language, get_language())
        w = self.win
        w.lang_combo.setCurrentIndex(w.lang_combo.findData("en"))
        name = "Example (Stopped) notes"
        w._apply_tab_name(0, name)
        with patch.object(type(w.terminal), "start_process"):
            w._split_current_tab(whole_tab=True)
        first, second = w.tab_terminals[0]
        second.set_split_label("Example pane")
        first._scrollback_level = 1
        first._update_scrollback_dot_widget()
        w._on_scrollback_pressure(first)
        w._on_tab_session_ended(first)
        w._on_tab_session_ended(first)
        for language in ("ja", "ar", "tr", "en", "zh"):
            w.lang_combo.setCurrentIndex(w.lang_combo.findData(language))
            self.assertEqual(first._header_label.text(), t("split.pane_default"))
            self.assertEqual(second._header_label.text(), "Example pane")
            self.assertEqual(first._scrollback_dot_btn.toolTip(), first.scrollback_tooltip())
            self.assertEqual(w.tab_widget.tabToolTip(0), first.scrollback_tooltip())
            self.assertEqual(first._header_rename_btn.toolTip(), t("ctx.rename_split"))
            self.assertEqual(second._header_clear_btn.toolTip(), t("split.clear_name"))
            self.assertEqual(w.tab_widget.tabText(0), name + " " + t("status.tab_stopped"))
            self.assertEqual(w.windowTitle(), name + " - Smart Terminal")

    def test_moved_default_tab_keeps_number_across_language_changes(self):
        from i18n import get_language, set_language, t
        self.addCleanup(set_language, get_language())
        other = self.MW()
        self.win.detached_windows.append(other)
        index = self.win._add_new_tab()
        terminal = self.win.tab_terminals[index][0]
        moved = other._adopt_tab_from(self.win, index, insert_index=0)
        for language in ("ja", "en", "ar", "fr"):
            self.win.lang_combo.setCurrentIndex(self.win.lang_combo.findData(language))
            self.assertEqual(other.tab_widget.tabText(moved), t("terminal.default_name", n=2))
            self.assertIs(other.tab_terminals[moved][0], terminal)
        other._apply_tab_name(moved, "Terminal 99")
        other.lang_combo.setCurrentIndex(other.lang_combo.findData("zh"))
        self.assertEqual(other.tab_widget.tabText(moved), "Terminal 99")
        other._apply_tab_name(moved, "")
        other.lang_combo.setCurrentIndex(other.lang_combo.findData("ja"))
        self.assertEqual(other.tab_widget.tabText(moved), t("terminal.default_name", n=moved + 1))

    def test_language_switch_while_renaming_a_tab(self):
        from i18n import get_language, set_language, t
        self.addCleanup(set_language, get_language())
        w = self.win
        w.lang_combo.setCurrentIndex(w.lang_combo.findData("ja"))
        w._begin_inline_tab_rename(0)
        editor = w._tab_rename_editor
        w.lang_combo.setCurrentIndex(w.lang_combo.findData("en"))
        QTest.keyClick(editor, Qt.Key.Key_Return)
        self.assertEqual(w.tab_widget.tabText(0), t("terminal.default_name", n=1))
        w._add_new_tab()
        w._begin_inline_tab_rename(1)
        editor = w._tab_rename_editor
        editor.setText("Example draft")
        w.tab_widget.tabBar().moveTab(1, 0)
        w.lang_combo.setCurrentIndex(w.lang_combo.findData("ar"))
        QTest.keyClick(editor, Qt.Key.Key_Return)
        self.assertEqual(w.tab_widget.tabText(0), "Example draft")
        self.assertEqual(w.tab_widget.tabText(1), t("terminal.default_name", n=1))

    def test_renaming_decorated_tab_and_moving_to_another_window(self):
        from i18n import get_language, set_language, t
        self.addCleanup(set_language, get_language())
        w = self.win
        other = self.MW()
        w.detached_windows.append(other)
        index = w._add_new_tab()
        w._on_tab_session_ended(w.tab_terminals[index][0])
        name = "[API:1234] Example"
        w._apply_tab_name(index, name)
        w._on_openai_server_started(index, 8765)
        w._begin_inline_tab_rename(index)
        editor = w._tab_rename_editor
        self.assertEqual(editor.text(), name)
        name += " draft"
        editor.setText(name)
        QTest.keyClick(editor, Qt.Key.Key_Return)
        w.lang_combo.setCurrentIndex(w.lang_combo.findData("ja"))
        suffix = " " + t("status.tab_stopped")
        self.assertEqual(w.tab_widget.tabText(index), "[API:8765] " + name + suffix)
        w._on_openai_server_stopped(index)
        self.assertEqual(w.tab_widget.tabText(index), name + suffix)
        self.assertEqual(w.windowTitle(), name + " - Smart Terminal")
        w._on_openai_server_started(index, 8765)
        moved = other._adopt_tab_from(w, index)
        self.assertEqual(other.tab_widget.tabText(moved), name + suffix)
        other.lang_combo.setCurrentIndex(other.lang_combo.findData("fr"))
        self.assertEqual(other.tab_widget.tabText(moved), name + " " + t("status.tab_stopped"))

    @unittest.skipUnless(sys.platform == "darwin", "macOS Option shortcuts")
    def test_option_digits_focus_current_windows_ordered_tabs(self):
        def press(window, number):
            if self.app.platformName() != "cocoa":
                QTest.keyClick(window.focusWidget(), Qt.Key(Qt.Key.Key_0 + number),
                               Qt.KeyboardModifier.AltModifier)
                return
            import objc
            from AppKit import (NSApp, NSEvent, NSEventModifierFlagOption,
                                NSEventTypeKeyDown, NSEventTypeKeyUp)
            ns_window = objc.objc_object(c_void_p=int(window.winId())).window()
            for kind in (NSEventTypeKeyDown, NSEventTypeKeyUp):
                event = NSEvent.keyEventWithType_location_modifierFlags_timestamp_windowNumber_context_characters_charactersIgnoringModifiers_isARepeat_keyCode_(
                    kind, (0, 0), NSEventModifierFlagOption, 0, ns_window.windowNumber(),
                    None, "¡™£"[number - 1], str(number), False, 17 + number)
                NSApp.postEvent_atStart_(event, False)
            QTest.qWait(30)

        a = self.win
        b = self.MW()
        a.detached_windows.append(b)
        a._add_new_tab()
        a._add_new_tab()
        page = a.tab_widget.widget(2)
        a.tab_widget.tabBar().moveTab(2, 0)
        for window in (a, b, a):
            window.show()
            window.raise_()
            window.activateWindow()
            if self.app.platformName() == "cocoa":
                import objc
                from AppKit import NSApp
                NSApp.activateIgnoringOtherApps_(True)
                objc.objc_object(c_void_p=int(window.winId())).window().makeKeyAndOrderFront_(None)
            self.app.setActiveWindow(window)
            self.app.processEvents()
            window.terminal.setFocus()
            for number in (1, 3, 2):
                received = []
                def record_key(event):
                    if event.text():
                        received.append(event.text())
                with patch.object(window.terminal, "keyPressEvent", new=record_key):
                    press(window, number)
                self.assertEqual(received, [])
                index = number - 1 if window is a else 0
                self.assertEqual(window.tab_widget.currentIndex(), index)
                self.assertIs(self.app.focusWidget(), window.terminal)
                if window is b:
                    self.assertEqual(a.tab_widget.currentIndex(), 1)
                elif number == 1:
                    self.assertIs(a.tab_widget.currentWidget(), page)

    def test_shortcut_edit_updates_existing_windows_and_survives_restart(self):
        from PyQt6.QtCore import QTimer
        from PyQt6.QtGui import QKeySequence
        from PyQt6.QtWidgets import QPushButton, QScrollArea
        from dialogs import ShortcutSettingsDialog
        import app_config

        other = self.MW()
        self.win.detached_windows.append(other)
        observed = []
        def save():
            dialog = QApplication.activeModalWidget()
            if not isinstance(dialog, ShortcutSettingsDialog):
                return
            scroll = dialog.findChild(QScrollArea)
            button = dialog.findChild(QPushButton, "scSave")
            observed.append((dialog.height() < dialog.screen().availableGeometry().height(),
                             scroll.verticalScrollBar().maximum() > 0,
                             dialog.rect().contains(button.mapTo(dialog, button.rect().center()))))
            dialog.number_combo.setCurrentIndex(dialog.number_combo.findData("Ctrl+Alt"))
            capture = dialog._buttons["focus_tab_2"]
            scroll.ensureWidgetVisible(capture)
            capture.click()
            QTest.keyClick(capture, Qt.Key.Key_F8)
            capture = dialog._buttons["next_window"]
            scroll.ensureWidgetVisible(capture)
            capture.click()
            QTest.keyClick(capture, Qt.Key.Key_F9)
            capture = dialog._buttons["recent_window"]
            scroll.ensureWidgetVisible(capture)
            capture.click()
            QTest.keyClick(capture, Qt.Key.Key_F7)
            button.click()

        QTimer.singleShot(50, save)
        self.win._show_shortcut_settings()
        self.assertEqual(observed, [(True, True, True)])
        self.assertEqual(app_config.read_config()["keyboard_shortcuts"]["focus_tab_2"], "F8")
        self.assertEqual(app_config.read_config()["keyboard_shortcuts"]["next_window"], "F9")
        self.assertEqual(app_config.read_config()["window_number_modifier"], "Ctrl+Alt")
        fresh = self.MW()
        self.win.detached_windows.append(fresh)
        for window in (self.win, other, fresh):
            for number, shortcut in window.nav_panel._number_shortcuts.items():
                self.assertEqual(shortcut.key(), QKeySequence(f"Ctrl+Alt+{number}"))
                self.assertTrue(shortcut.isEnabled())
            self.assertEqual(window.shortcut_actions["focus_tab_2"].shortcut(), QKeySequence("F8"))
            self.assertEqual(window.shortcut_actions["next_window"].shortcut(), QKeySequence("F9"))
            self.assertEqual(window.shortcut_actions["recent_window"].shortcut(), QKeySequence("F7"))

    def test_saved_opacity_binding_takes_priority_over_new_window_default(self):
        import app_config
        from PyQt6.QtGui import QKeySequence
        from dialogs import ShortcutSettingsDialog

        app_config.update_config({"keyboard_shortcuts": {"opacity_up": "Ctrl+Shift+Up"}})
        restored = self.MW()
        self.win.detached_windows.append(restored)
        self.assertEqual(restored.shortcut_actions["opacity_up"].shortcut(), QKeySequence("Ctrl+Shift+Up"))
        self.assertTrue(restored.shortcut_actions["prev_window"].shortcut().isEmpty())
        self.assertEqual(restored.shortcut_actions["next_window"].shortcut(), QKeySequence("Ctrl+Shift+Down"))
        expected = "" if sys.platform == "darwin" else "Ctrl+Shift+PgDown"
        self.assertEqual(restored.shortcut_actions["opacity_down"].shortcut(), QKeySequence(expected))

        def clear_opacity(dialog):
            self.assertEqual(dialog.get_shortcuts()["prev_window"], "")
            dialog._on_captured("opacity_up", "")
            return dialog.DialogCode.Accepted

        with patch.object(ShortcutSettingsDialog, "exec", clear_opacity):
            restored._show_shortcut_settings()
        self.assertEqual(restored.shortcut_actions["prev_window"].shortcut(), QKeySequence("Ctrl+Shift+Up"))
        self.assertNotIn("prev_window", app_config.read_config().get("keyboard_shortcuts", {}))

    def test_open_shortcut_sheet_tracks_disabled_and_restored_number_keys(self):
        from dialogs import ShortcutSettingsDialog

        self.win._show_shortcut_cheatsheet()
        sheet = self.win._cheatsheet_dialog
        group = sheet.tree.topLevelItem(0)
        sheet.search_input.setText("6")
        original_count = group.childCount()

        def disable(dialog):
            dialog.number_combo.setCurrentIndex(dialog.number_combo.findData(""))
            return dialog.DialogCode.Accepted

        def restore(dialog):
            dialog._reset_all()
            return dialog.DialogCode.Accepted

        with patch.object(ShortcutSettingsDialog, "exec", disable):
            self.win._show_shortcut_settings()
        self.assertEqual(group.childCount(), original_count - 9)
        with patch.object(ShortcutSettingsDialog, "exec", restore):
            self.win._show_shortcut_settings()
        self.assertEqual(group.childCount(), original_count)
        self.assertEqual(sheet.search_input.text(), "6")
        self.assertTrue(any(not group.child(i).isHidden() and "6" in group.child(i).text(1)
                            for i in range(group.childCount())))

    def test_number_group_conflicts_disable_only_reserved_digits(self):
        from config_schema import DEFAULT_NUMBER_MODIFIER
        from dialogs import ShortcutSettingsDialog

        window = self.win
        window._custom_shortcuts = {"history": "Alt+6"}
        dialog = ShortcutSettingsDialog(window._SHORTCUT_SPECS, window._custom_shortcuts, window)
        self.addCleanup(dialog.deleteLater)
        dialog.number_combo.setCurrentIndex(dialog.number_combo.findData("Alt"))
        self.assertIn(dialog._labels["history"], dialog.number_conflicts.text())
        nav = window.nav_panel
        nav.bind_number_shortcuts(window, "Alt", window._active_action_shortcuts())
        self.assertFalse(nav._number_shortcuts[6].isEnabled())
        self.assertTrue(nav._number_shortcuts[7].isEnabled())
        dialog.number_combo.setCurrentIndex(dialog.number_combo.findData(""))
        self.assertFalse(dialog.number_conflicts.text())
        nav.bind_number_shortcuts(window, dialog.number_combo.currentData(), window._active_action_shortcuts())
        self.assertFalse(any(s.isEnabled() for s in nav._number_shortcuts.values()))
        dialog._reset_all()
        self.assertEqual(dialog.number_combo.currentData(), DEFAULT_NUMBER_MODIFIER)

    def test_record_tab_shortcuts_and_use_them_with_terminal_focus(self):
        from dialogs import ShortcutSettingsDialog
        from PyQt6.QtGui import QKeySequence

        w = self.win
        w._add_new_tab()
        dialog = ShortcutSettingsDialog(w._SHORTCUT_SPECS, {}, w)
        self.addCleanup(dialog.deleteLater)
        button = dialog._buttons["focus_tab_2"]
        for key, mods, expected in (
            (Qt.Key.Key_Tab, Qt.KeyboardModifier.NoModifier, "Tab"),
            (Qt.Key.Key_Backtab, Qt.KeyboardModifier.ShiftModifier, "Shift+Tab"),
        ):
            dialog.show()
            dialog.activateWindow()
            button.setFocus()
            button.click()
            QTest.keyClick(button, key, mods)
            self.assertEqual(dialog.get_shortcuts()["focus_tab_2"], expected)
            dialog.hide()
            w.activateWindow()
            self.app.setActiveWindow(w)
            self.app.processEvents()
            w.tab_widget.setCurrentIndex(0)
            w.terminal.setFocus()
            w.shortcut_actions["focus_tab_2"].setShortcut(QKeySequence(expected))
            QTest.keyClick(w.terminal, key, mods)
            self.assertEqual(w.tab_widget.currentIndex(), 1)
            self.assertIs(self.app.focusWidget(), w.terminal)

    def test_equivalent_saved_shortcut_is_rejected_as_a_duplicate(self):
        from dialogs import ShortcutSettingsDialog
        dialog = ShortcutSettingsDialog(self.win._SHORTCUT_SPECS, {"history": "alt+2"}, self.win)
        self.addCleanup(dialog.deleteLater)
        with patch("dialogs.QMessageBox.warning") as warning:
            dialog._on_captured("focus_tab_1", "Alt+2")
        warning.assert_called_once()
        self.assertEqual(dialog.get_shortcuts()["history"], "alt+2")
        self.assertEqual(dialog.get_shortcuts()["focus_tab_1"], dialog._defaults["focus_tab_1"])

    @unittest.skipUnless(sys.platform == "darwin", "macOS Option shortcuts")
    def test_existing_option_binding_takes_priority_over_new_tab_default(self):
        import app_config
        from PyQt6.QtGui import QKeySequence
        app_config.update_config({"keyboard_shortcuts": {"history": "Alt+2"}})
        other = self.MW()
        self.win.detached_windows.append(other)
        self.assertEqual(other.shortcut_actions["history"].shortcut(), QKeySequence("Alt+2"))
        self.assertTrue(other.shortcut_actions["focus_tab_2"].shortcut().isEmpty())
        self.assertEqual(other._effective_shortcut("focus_tab_2", "Alt+2"), "")

    def test_dialog_renames_original_tab_after_reorder(self):
        w = self.win
        original = w.tab_widget.currentWidget()
        w._add_new_tab()
        def reorder(*_):
            w.tab_widget.tabBar().moveTab(0, 1)
            return "Example work", True
        with patch.object(w, "_prompt_label_name", side_effect=reorder):
            w._rename_tab(0)
        self.assertEqual(w.tab_widget.tabText(w.tab_widget.indexOf(original)), "Example work")

    def test_open_git_views_follow_language_while_hidden(self):
        from i18n import get_language, set_language, t
        self.addCleanup(set_language, get_language())
        other = self.MW()
        self.win.detached_windows.append(other)
        panel = other._ensure_git_panel()
        commit = panel.commit_widget
        commit.set_message("Example draft")
        commit.set_ahead_behind(3, 2)
        header = panel.header
        header.update_branches([], ("detached", "abc1234"), ["example-tag"])
        with patch.object(panel, "_run_git_async") as run:
            panel._on_commit_clicked("abc1234567")
            callback = run.call_args.args[2]
        for language in ("ja", "en", "ar", "fr"):
            other.hide()
            self.win.lang_combo.setCurrentIndex(self.win.lang_combo.findData(language))
            other.show()
            if language == "ja":
                callback("example output", "show")
            self.assertEqual(other.git_output_view.title_label.text(), t("git.commit_show_title", short="abc1234"))
            self.assertEqual(other.git_output_view.output_edit.toPlainText(), "example output")
            self.assertEqual(header.branch_combo.currentText(), t("git.detached_head", ref="abc1234"))
            self.assertEqual(header.branch_combo.itemText(header.branch_combo.count() - 1),
                             t("git.tag_option", ref="example-tag"))
            self.assertEqual(commit.push_btn.text(), "↑ " + t("git.push_action") + " (3)")
            self.assertEqual(commit.pull_btn.text(), "↓ " + t("git.pull_action") + " (2)")
            self.assertEqual(commit.message_input.toPlainText(), "Example draft")
        panel._on_op_output("pull", "example pull")
        other._show_git_diff("sample.txt", "", "sample.txt", True)
        commit.set_busy("pull", True)
        self.win.lang_combo.setCurrentIndex(self.win.lang_combo.findData("ko"))
        self.assertEqual(other.git_output_view.title_label.text(), t("git.pull_output_title"))
        self.assertEqual(other.git_diff_view.title_label.text(), t("git.staged_file_title", path="sample.txt"))
        self.assertEqual(commit.pull_btn.text(), "↓ " + t("git.pulling"))
        self.assertFalse(commit.pull_btn.isEnabled())

    def test_language_switch_preserves_file_panel_state(self):
        from types import SimpleNamespace
        from i18n import t, set_language, get_language
        self.addCleanup(set_language, get_language())
        w = self.win
        explorer = w._ensure_explorer_panel()
        explorer.search_mode_btn.setChecked(True)
        git = w._ensure_git_panel()
        from git_manager import FileStatus, GitFile
        changes = git.changes_widget
        changes.update_files([GitFile("staged.txt", FileStatus.ADDED)],
                             [GitFile("sample.txt", FileStatus.UNMERGED, is_conflict=True)])
        git._update_merge_banner([SimpleNamespace(is_conflict=True)], merging=True)
        diff = w.git_diff_view
        diff.set_context(git.git_manager, "sample.txt", False)
        diff.set_diff("sample.txt", "diff --git a/sample.txt b/sample.txt\n--- a/sample.txt\n"
                      "+++ b/sample.txt\n@@ -1 +1 @@ 🐈\n-old\n+new\n")
        path = Path(self.tmp.name, "sample.txt")
        path.write_text("local text", encoding="utf-8")
        pane = w.editor_area.active_pane
        self.assertTrue(pane.open_file(str(path)))
        pane.editor.insertPlainText("draft ")
        pane.set_remote_location(str(path), "demo", "/sample.txt")
        pane.set_remote_sync_state(str(path), "conflict")
        for language in ("ko", "ar", "ko", "ar", "en"):
            w.lang_combo.setCurrentIndex(w.lang_combo.findData(language))
            self.assertEqual(w._remote_title.text(), t("remote.title"))
            self.assertEqual(w._explorer_refresh_btn.toolTip(), t("explorer.refresh_tooltip"))
            self.assertEqual(explorer.search_edit.placeholderText(), t("search.placeholder_content"))
            self.assertTrue(explorer.search_mode_btn.isChecked())
            self.assertEqual(explorer.path_edit.placeholderText(), t("explorer.path_placeholder"))
            self.assertEqual(w._ensure_remote_panel()._transfer_chip.text(), t("transfer.reopen"))
            self.assertEqual(explorer._transfer_chip.toolTip(), t("transfer.reopen_tooltip"))
            row = changes.unstaged_layout.itemAt(0).widget()
            self.assertIn(t("git.conflict_suffix"), row.filename_label.text())
            self.assertEqual(row.filename_label.toolTip(), "sample.txt")
            self.assertEqual(row.stage_btn.toolTip(), t("git.stage_tooltip"))
            self.assertEqual(changes.staged_layout.itemAt(0).widget().unstage_btn.toolTip(),
                             t("git.unstage_tooltip"))
            self.assertEqual(git.merge_label.text(), t("git.merge_with_conflicts", n=1))
            self.assertEqual(diff.back_btn.text(), t("git.diff_back"))
            self.assertFalse(diff._split.isRightToLeft())
            for editor in (diff.left_edit, diff.right_edit):
                self.assertIn(t("git.stage_hunk"), editor.toPlainText())
            self.assertEqual(pane.sync_retry_btn.text(), t("remote.sync_compare"))
            self.assertIn(t("remote.editing_remote", host="demo", path="/sample.txt"), pane.file_label.text())
            self.assertTrue(pane.is_modified())
            self.assertEqual(pane.editor.toPlainText(), "draft local text")

    def test_back_walks_directories_and_updates_explorer_and_terminal(self):
        original = self.win._window_cwd
        self.assertFalse(self.win.dir_back_btn.isEnabled())
        self.win._toggle_explorer_panel()
        first = Path(self.tmp.name) / 'first project'
        second = Path(self.tmp.name) / 'second'
        first.mkdir()
        second.mkdir()
        for target in (first, second, second):
            self.win.working_dir_combo.setCurrentText(str(target))
            self.win._apply_working_dir()
        with patch.object(self.win.active_terminal, 'set_working_dir') as change:
            self.win.dir_back_btn.click()
            change.assert_called_once_with(str(first))
        self.assertEqual(self.win._window_cwd, str(first))
        self.assertEqual(self.win.working_dir_combo.currentText(), str(first))
        self.assertEqual(self.win.tab_cwds[0], str(first))
        self.assertEqual(self.win.explorer_panel._current_path, str(first))
        self.win.dir_back_btn.click()
        self.assertEqual(self.win._window_cwd, original)
        self.assertFalse(self.win.dir_back_btn.isEnabled())

    def _check_startup_restore_has_no_back_history(self, *, after_update):
        import app_config
        import time
        target = Path(self.tmp.name) / 'restored project'
        target.mkdir()
        snapshot = {'ts': time.time(), 'windows': [{'cwd': str(target)}]}
        key = 'update_restore_windows' if after_update else 'workspace_snapshot'
        app_config.update_config({key: snapshot, 'workspace_restore_enabled': True})
        if after_update:
            self.assertTrue(self.MW.restore_windows_after_update(self.win))
        else:
            self.MW.restore_workspace_on_start(self.win)
        self.assertEqual(self.win._window_cwd, str(target))
        self.assertEqual(self.win.tab_cwds[0], str(target))
        self.assertFalse(self.win.dir_back_btn.isEnabled())
        self.assertEqual(getattr(self.win.tab_widget.currentWidget(),
                                 '_directory_back_history', []), [])
        # 恢复后的首次用户切换仍应能返回恢复目录，不能回到启动用的默认目录。
        self.win.working_dir_combo.setCurrentText(self.tmp.name)
        self.win._apply_working_dir()
        self.assertTrue(self.win.dir_back_btn.isEnabled())
        self.win.dir_back_btn.click()
        self.assertEqual(self.win._window_cwd, str(target))
        self.assertFalse(self.win.dir_back_btn.isEnabled())

    def test_workspace_restore_does_not_create_back_history(self):
        self._check_startup_restore_has_no_back_history(after_update=False)

    def test_update_restore_does_not_create_back_history(self):
        self._check_startup_restore_has_no_back_history(after_update=True)

    def test_back_skips_removed_directories_and_invalid_input(self):
        original = self.win._window_cwd
        target = Path(self.tmp.name) / 'removed'
        target.mkdir()
        self.win.working_dir_combo.setCurrentText(str(target))
        self.win._apply_working_dir()
        self.win.working_dir_combo.setCurrentText(self.tmp.name)
        self.win._apply_working_dir()
        target.rmdir()
        self.win.working_dir_combo.setCurrentText(str(target))
        with patch.object(self.win, '_styled_message_box') as warning:
            self.win._apply_working_dir()
            self.win.dir_back_btn.click()
        warning.assert_called_once()
        self.assertEqual(self.win._window_cwd, original)
        self.assertFalse(self.win.dir_back_btn.isEnabled())

    def test_back_history_is_independent_for_each_tab(self):
        original = self.win._window_cwd
        self.win.working_dir_combo.setCurrentText(self.tmp.name)
        self.win._apply_working_dir()
        self.win._add_new_tab(tab_cwd=self.tmp.name)
        self.assertFalse(self.win.dir_back_btn.isEnabled())
        self.win.tab_widget.setCurrentIndex(0)
        self.assertTrue(self.win.dir_back_btn.isEnabled())
        self.win.dir_back_btn.click()
        self.assertEqual(self.win._window_cwd, original)
        self.assertEqual(self.win.tab_cwds[1], self.tmp.name)

    def test_enter_on_selected_history_completion_switches_directory(self):
        target = Path(self.tmp.name) / 'recent-project'
        target.mkdir()
        edit = self.win.working_dir_combo.lineEdit()
        edit.setText('recent')
        completer = self.win._dir_completer
        completer.set_items([str(target)])
        completer.setCompletionPrefix(edit.text())
        completer.complete()
        popup = completer.popup()
        popup.setCurrentIndex(completer.completionModel().index(0, 0))
        with patch.object(self.win, '_styled_message_box'):
            QTest.keyClick(popup, Qt.Key.Key_Return)
        self.app.processEvents()
        self.assertEqual(self.win._window_cwd, str(target))

    def test_down_then_enter_chooses_history_instead_of_typed_parent(self):
        parent = Path(self.tmp.name) / 'projects'
        child = parent / 'recent-project'
        child.mkdir(parents=True)
        edit = self.win.working_dir_combo.lineEdit()
        edit.setText(str(parent) + os.sep)
        completer = self.win._dir_completer
        completer.set_items([str(child)])
        completer.setCompletionPrefix(edit.text())
        completer.complete()
        popup = completer.popup()
        QTest.keyClick(popup, Qt.Key.Key_Down)
        QTest.keyClick(popup, Qt.Key.Key_Return)
        self.app.processEvents()
        self.assertEqual(self.win._window_cwd, str(child))
        self.assertEqual(self.win._working_dir_freq[str(child)], 1)

    def test_invalid_typed_path_is_not_replaced_by_history_suggestion(self):
        original_cwd = self.win._window_cwd
        target = str(Path(self.tmp.name) / 'missing')
        edit = self.win.working_dir_combo.lineEdit()
        edit.setText(target)
        completer = self.win._dir_completer
        completer.set_items([target + '-old-project'])
        completer.setCompletionPrefix(edit.text())
        completer.complete()
        with patch.object(self.win, '_styled_message_box') as warning:
            QTest.keyClick(completer.popup(), Qt.Key.Key_Enter)
        warning.assert_called_once()
        self.assertEqual(self.win._window_cwd, original_cwd)
        self.assertNotIn(target, self.win.working_dir_history)
        self.assertFalse(completer.popup().isVisible())

    def test_keypad_enter_without_suggestions_switches_directory(self):
        target = Path(self.tmp.name) / 'new-directory'
        target.mkdir()
        self.win.working_dir_combo.setCurrentText(str(target))
        QTest.keyClick(self.win.working_dir_combo.lineEdit(), Qt.Key.Key_Enter)
        self.app.processEvents()
        self.assertEqual(self.win._window_cwd, str(target))


if __name__ == '__main__':
    unittest.main()
