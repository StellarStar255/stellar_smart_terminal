# -*- coding: utf-8 -*-
"""原生菜单栏（文件 / 视图 / 终端 / 窗口 / 帮助）。

    QT_QPA_PLATFORM=offscreen python3 -m pytest tests/test_menubar.py -v
"""
import os
import sys
import unittest
from unittest import mock

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')

from PyQt6 import sip
from PyQt6.QtCore import Qt
from PyQt6.QtWidgets import QApplication


class TestMenuBar(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])
        import main_window
        cls.mw = main_window
        cls.win = main_window.MainWindow()
        cls.win.show()
        cls.app.processEvents()

    @classmethod
    def tearDownClass(cls):
        from PyQt6.QtGui import QCloseEvent
        for w in [w for w in cls.app.topLevelWidgets()
                  if isinstance(w, cls.mw.MainWindow) and not sip.isdeleted(w)]:
            if getattr(w, '_closing_in_progress', False):
                continue
            w._force_closing = True
            QApplication.sendEvent(w, QCloseEvent())
            w.deleteLater()
        cls.app.processEvents()
        del cls.win

    def _menus(self):
        return [a.menu() for a in self.win.menuBar().actions() if a.menu() is not None]

    def test_five_menus_in_order(self):
        from i18n import t
        titles = [m.title() for m in self._menus()]
        self.assertEqual(titles, [t("menu.file"), t("menu.view"), t("menu.terminal"),
                                  t("window.menu"), t("menu.help")])

    def test_stop_toolbar_visibility_defaults_to_hidden_and_can_be_restored(self):
        from toolbar_manager import ToolbarManagerDialog

        with mock.patch('app_config.read_config', return_value={}):
            win = self.mw.MainWindow()
        win._force_closing = True
        self.addCleanup(win.close)
        win.show()
        self.assertFalse(win._toolbar_actions['stop_btn'].isVisible())
        self.assertIn(win._stop_session_action, win._terminal_menu.actions())
        self.assertTrue(win._toolbar_actions['preset_switch_btn'].isVisible())

        partial = {'layout': 'single', 'visible_buttons': {'start_btn': True}}
        legacy = {'layout': 'single', 'visible_buttons': {'start_btn': True, 'stop_btn': True,
                                                          'preset_switch_btn': False}}
        dialog = ToolbarManagerDialog(legacy, parent=win)
        self.assertFalse(dialog.toggle_items['stop_btn'].isChecked())
        self.assertFalse(dialog.toggle_items['preset_switch_btn'].isChecked())
        dialog.toggle_items['stop_btn'].setChecked(True)
        show_stop = dialog.get_config()
        self.assertTrue(show_stop['visible_buttons']['stop_btn'])

        for pinned in (True, False):
            win._pin_toolbar_row2 = pinned
            for config, visible in ((partial, False), (legacy, False), (show_stop, True)):
                with self.subTest(pinned=pinned, visible=visible):
                    win.toolbar_config = config
                    win._relayout_toolbars()
                    self.app.processEvents()
                    self.assertEqual(win._toolbar_actions['stop_btn'].isVisible(), visible)
                    if pinned:
                        self.assertEqual(win.stop_btn.isVisible(), visible)
                    self.assertTrue(win._toolbar_actions['start_btn'].isVisible())
                    self.assertIn(win._stop_session_action, win._terminal_menu.actions())

    def test_close_buttons_are_optional_in_both_toolbar_layouts(self):
        from toolbar_manager import ToolbarManagerDialog

        with mock.patch('app_config.read_config', return_value={}):
            win = self.mw.MainWindow()
        win._force_closing = True
        self.addCleanup(win.close)
        win.show()
        dialog = ToolbarManagerDialog(parent=win)
        names = ('close_split_btn', 'close_tab_btn')
        for name in names:
            self.assertFalse(dialog.toggle_items[name].isChecked())
            self.assertTrue(getattr(win, name).isHidden())
            dialog.toggle_items[name].setChecked(True)
        saved = dialog.get_config()
        dialog._reset_to_default()
        reset = dialog.get_config()
        partial = {'visible_buttons': {'close_tab_btn': True}}
        for pinned in (True, False):
            win._pin_toolbar_row2 = pinned
            for config, expected in ((saved, (True, True)), (partial, (False, True)), (reset, (False, False))):
                with self.subTest(pinned=pinned, expected=expected):
                    win.toolbar_config = config
                    win._relayout_toolbars()
                    self.app.processEvents()
                    for name, visible in zip((*names, 'split_btn', 'split_v_btn'), (*expected, True, True)):
                        item = getattr(win, name) if pinned else win._toolbar_actions[name]
                        self.assertEqual(item.isVisible(), visible)

    def test_image_options_visibility_preserves_paste_preferences(self):
        from toolbar_manager import ToolbarManagerDialog

        prefs = {'image_prefix_enabled': True, 'image_save_local': False}
        with mock.patch('app_config.read_config', return_value=prefs):
            win = self.mw.MainWindow()
        win._force_closing = True
        self.addCleanup(win.close)
        win.show()
        names = ('image_prefix_checkbox', 'image_local_checkbox')
        dialog = ToolbarManagerDialog(parent=win)
        for name in names:
            self.assertFalse(dialog.toggle_items[name].isChecked())
            self.assertTrue(getattr(win, name).isHidden())
            dialog.toggle_items[name].setChecked(True)
        saved = dialog.get_config()
        dialog._reset_to_default()
        partial = {'visible_buttons': {names[1]: True}}
        for pinned in (True, False):
            win._pin_toolbar_row2 = pinned
            for config, expected in ((saved, (True, True)), (partial, (False, True)),
                                     (dialog.get_config(), (False, False))):
                with self.subTest(pinned=pinned, expected=expected):
                    win.toolbar_config = config
                    win._relayout_toolbars()
                    self.app.processEvents()
                    for name, visible in zip(names, expected):
                        item = getattr(win, name) if pinned else win._toolbar_actions[name]
                        self.assertEqual(item.isVisible(), visible)
                    self.assertTrue(win.image_prefix_checkbox.isChecked())
                    self.assertFalse(win.image_local_checkbox.isChecked())
                    self.assertTrue(win.terminal.image_prefix_enabled)
                    self.assertFalse(win.terminal.image_save_local)

    def test_toolbar_upgrade_and_restart_moves_only_legacy_hat_order(self):
        import tempfile
        from pathlib import Path
        import app_config
        from toolbar_manager import ToolbarManagerDialog

        legacy = ["llm_config_btn", "gui_font_spin", "lang_combo"]
        with tempfile.TemporaryDirectory() as directory, mock.patch(
                'app_config.get_config_path', return_value=Path(directory) / 'settings.json'):
            app_config.update_config({"show_phone_button": False, "toolbar_config": {
                "order_version": 2, "button_order": {"设置": legacy}}})
            for stage in ("upgrade", "restart", "custom"):
                win = self.mw.MainWindow()
                win._force_closing = True
                try:
                    win.show()
                    for pinned in (True, False):
                        win.pin_row2_checkbox.setChecked(pinned)
                        self.app.processEvents()
                        if pinned:
                            layout = win._flow_layout
                            widgets = [layout.itemAt(i).widget() for i in range(layout.count())]
                        else:
                            bar = win.main_toolbar
                            widgets = [bar.widgetForAction(a) for a in bar.actions()]
                        self.assertEqual(widgets.count(win.llm_config_btn), 1)
                        if stage == "custom":
                            self.assertLess(widgets.index(win.llm_config_btn),
                                            widgets.index(win.gui_font_container))
                        else:
                            self.assertEqual(widgets[-2:], [win.llm_config_btn, win.toolbar_settings_btn])
                    if stage == "restart":
                        config = ToolbarManagerDialog(win.toolbar_config, parent=win).get_config()
                        self.assertEqual(config["button_order"]["设置"], legacy[1:] + legacy[:1])
                        config["button_order"]["设置"] = legacy.copy()
                        win._on_toolbar_config_changed(config)
                    win._save_config()
                finally:
                    win.close()
                saved = app_config.read_config()["toolbar_config"]["button_order"]["设置"]
                self.assertEqual(saved, legacy[1:] + legacy[:1] if stage == "upgrade" else legacy)

    def test_toolbar_upgrade_and_restart_preserve_explicit_choices(self):
        import tempfile
        from pathlib import Path
        import app_config
        from toolbar_manager import ToolbarManagerDialog

        with tempfile.TemporaryDirectory() as directory, mock.patch(
                'app_config.get_config_path', return_value=Path(directory) / 'settings.json'):
            app_config.update_config({
                'image_prefix_enabled': True, 'image_save_local': False,
                'toolbar_config': {'visible_buttons': {'image_local_checkbox': True, 'close_tab_btn': True}},
            })
            for first in (True, False):
                win = self.mw.MainWindow()
                win._force_closing = True
                try:
                    win.show()
                    self.app.processEvents()
                    self.assertEqual(win.llm_config_btn.size(), win.phone_btn.size())
                    self.assertEqual(win.llm_config_btn.size(), win.toolbar_settings_btn.size())
                    self.assertEqual(win.llm_config_btn.width(), 32)
                    self.assertTrue(win.terminal.image_prefix_enabled)
                    self.assertFalse(win.terminal.image_save_local)
                    self.assertEqual(win.image_local_checkbox.isVisible(), first)
                    self.assertTrue(win.close_tab_btn.isVisible())
                    self.assertFalse(win.close_split_btn.isVisible())
                    self.assertFalse(win.image_prefix_checkbox.isVisible())
                    if first:
                        dialog = ToolbarManagerDialog(win.toolbar_config, parent=win)
                        dialog.toggle_items['image_local_checkbox'].setChecked(False)
                        win._on_toolbar_config_changed(dialog.get_config())
                        win._save_config()
                finally:
                    win.close()

    def test_saving_another_window_preserves_toolbar_choice(self):
        import tempfile
        from pathlib import Path
        from app_config import read_config
        from toolbar_manager import ToolbarManagerDialog

        with tempfile.TemporaryDirectory() as directory, mock.patch(
                'app_config.get_config_path', return_value=Path(directory) / 'settings.json'):
            windows = [self.mw.MainWindow(), self.mw.MainWindow()]
            try:
                first, older = windows
                dialog = ToolbarManagerDialog(parent=first)
                dialog.toggle_items['stop_btn'].setChecked(True)
                first._on_toolbar_config_changed(dialog.get_config())
                self.assertTrue(read_config()['toolbar_config']['visible_buttons']['stop_btn'])
                older._save_config()

                def edit_unrelated_setting(dialog):
                    self.assertTrue(dialog.toggle_items['stop_btn'].isChecked())
                    dialog.toggle_items['preset_switch_btn'].setChecked(False)
                    dialog._apply_config()

                with mock.patch.object(ToolbarManagerDialog, 'exec', new=edit_unrelated_setting):
                    older._show_toolbar_manager()

                reopened = self.mw.MainWindow()
                windows.append(reopened)
                self.assertTrue(reopened._toolbar_actions['stop_btn'].isVisible())
                self.assertFalse(reopened._toolbar_actions['preset_switch_btn'].isVisible())
                self.assertIn(reopened._stop_session_action, reopened._terminal_menu.actions())
            finally:
                for window in windows:
                    window._force_closing = True
                    window.close()

    def test_help_copies_only_environment_fields(self):
        from app_updater import get_current_version
        from i18n import t
        action, = [act for act in self.win._help_menu.actions()
                   if act.text() == t("menu.copy_diagnostics")]
        action.trigger()
        fields = dict(line.split(": ", 1) for line in self.app.clipboard().text().splitlines())
        self.assertEqual(set(fields), {"Stellar Smart Terminal", "OS", "CPU", "Qt",
                                      "Display backend", "Screen (logical pixels)",
                                      "Device pixel ratio", "Logical DPI"})
        self.assertEqual(fields["Stellar Smart Terminal"], get_current_version())
        self.assertEqual(fields["Display backend"], self.app.platformName())
        self.assertEqual(float(fields["Device pixel ratio"]), self.win.screen().devicePixelRatio())
        self.assertEqual(self.win.statusBar().currentMessage(), t("menu.diagnostics_copied"))

    def test_shortcut_actions_are_shared_not_duplicated(self):
        """菜单里带快捷键的项必须就是 _setup_shortcuts 建的那个 QAction，
        否则同键位两个 QAction → Qt 报歧义、两个都不触发。"""
        file_menu = self._menus()[0]
        self.assertIn(self.win.shortcut_actions['new_tab'], file_menu.actions())
        self.assertIn(self.win.shortcut_actions['close_tab'], file_menu.actions())
        seqs = {}
        for act in self.win.findChildren(type(self.win.shortcut_actions['new_tab'])):
            for seq in act.shortcuts():
                key = seq.toString()
                if not key:
                    continue
                self.assertNotIn(key, seqs, f"duplicate shortcut {key}")
                seqs[key] = act

    def test_rebuild_keeps_single_copy_of_actions(self):
        n_before = len(self.win.menuBar().actions())
        cycle = self.win._window_menu_actions
        self.win._rebuild_menus()
        self.app.processEvents()
        self.assertEqual(len(self.win.menuBar().actions()), n_before)
        self.assertIs(self.win._window_menu_actions, cycle)
        self.test_shortcut_actions_are_shared_not_duplicated()

    def test_recent_dirs_menu_lists_history(self):
        from PyQt6.QtWidgets import QMenu
        self.win.working_dir_history = ['/tmp/one', '/tmp/two']
        m = QMenu()
        self.win._fill_recent_dirs_menu(m)
        self.assertEqual([a.text() for a in m.actions()], ['/tmp/one', '/tmp/two'])
        self.win.working_dir_history = []
        self.win._fill_recent_dirs_menu(m)
        self.assertEqual(len(m.actions()), 1)
        self.assertFalse(m.actions()[0].isEnabled())

    def test_open_new_window_creates_tracked_window(self):
        before = [w for w in self.app.topLevelWidgets() if isinstance(w, self.mw.MainWindow)]
        win = self.win._open_new_window()
        self.assertIsNotNone(win)
        self.assertIn(win, self.win.detached_windows)
        after = [w for w in self.app.topLevelWidgets() if isinstance(w, self.mw.MainWindow)]
        self.assertEqual(len(after), len(before) + 1)

    def test_new_terminal_starts_shell_in_current_directory(self):
        from terminal_widget import TerminalWidget
        from dialogs import get_terminal_shell
        source = self.win.terminal
        count = self.win.tab_widget.count()
        with mock.patch.object(source, 'get_cwd', return_value='/tmp'), \
                mock.patch.object(TerminalWidget, 'start_process') as start:
            self.win.shortcut_actions['new_terminal'].trigger()
        self.assertEqual(self.win.tab_widget.count(), count + 1)
        self.assertIsNot(self.win.terminal, source)
        self.assertEqual(self.win.tab_cwds[self.win.tab_widget.currentIndex()], '/tmp')
        start.assert_called_once_with([get_terminal_shell()], cwd='/tmp')

    def test_plus_button_and_new_tab_shortcut_start_shell(self):
        from terminal_widget import TerminalWidget
        for create in (self.win.new_tab_btn.click,
                       self.win.shortcut_actions['new_tab'].trigger):
            with self.subTest(create=create), \
                    mock.patch.object(TerminalWidget, 'start_process') as start:
                count = self.win.tab_widget.count()
                create()
                self.assertEqual(self.win.tab_widget.count(), count + 1)
                start.assert_called_once()
                self.assertEqual(self.win.terminal._working_dir, start.call_args.kwargs['cwd'])

    def test_empty_window_starts_once_and_does_not_nest_shells(self):
        from terminal_widget import TerminalWidget
        with mock.patch.object(TerminalWidget, 'start_process') as start:
            win = self.win._open_new_window()
            start.assert_called_once()
            win.terminal._pending_process_start = object()
            win._start_empty_terminal_shell()
            start.assert_called_once()
            win.terminal._pending_process_start = None

    def test_creation_shortcuts_and_menu_share_actions(self):
        from PyQt6.QtGui import QKeySequence
        actions = self.win.shortcut_actions
        self.assertEqual(actions['new_terminal'].shortcut(), QKeySequence('Ctrl+N'))
        self.assertEqual(actions['new_window'].shortcut(), QKeySequence('Ctrl+Shift+N'))
        self.assertTrue(actions['new_session'].shortcut().isEmpty())
        for key in ('new_terminal', 'new_window'):
            self.assertIn(actions[key], self._menus()[0].actions())

    def test_click_file_transfers_menu_shortcut_to_explorer(self):
        import tempfile
        from pathlib import Path
        from PyQt6.QtGui import QKeySequence
        from PyQt6.QtTest import QTest
        from i18n import t

        w = self.win
        if not w.explorer_panel_visible:
            w._toggle_explorer_panel()
        panel = w.explorer_panel
        tree = panel.tree_view
        root = panel._current_path
        opened_windows = len(w.detached_windows)
        with tempfile.TemporaryDirectory() as directory:
            try:
                path = Path(directory, 'sample.txt')
                path.touch()
                panel.set_root_path(directory)
                # QFileSystemModel loads asynchronously. A proxy index obtained
                # before processing events can point into an obsolete mapping.
                for _ in range(100):
                    QTest.qWait(10)
                    idx = panel._proxy.mapFromSource(panel.model.index(str(path)))
                    rect = tree.visualRect(idx)
                    if idx.isValid() and rect.isValid():
                        break
                w.activateWindow()
                QApplication.setActiveWindow(w)
                w.terminal.setFocus()
                idx = panel._proxy.mapFromSource(panel.model.index(str(path)))
                rect = tree.visualRect(idx)
                self.assertTrue(idx.isValid() and rect.isValid())
                viewport = tree.viewport()
                self.assertTrue(w.isAncestorOf(viewport))
                pos = viewport.mapTo(w, rect.center())
                QTest.mouseClick(w.windowHandle(), Qt.MouseButton.LeftButton, pos=pos)
                self.assertIs(self.app.focusWidget(), tree)
                window = w.shortcut_actions['new_window']
                folder = w._folder_shortcut_action
                self.assertTrue(window.shortcut().isEmpty())
                self.assertEqual(folder.shortcut(), QKeySequence('Ctrl+Shift+N'))
                self.assertIn(folder, w._file_menu.actions())
                folder.trigger()
                self.assertTrue(Path(directory, t('explorer.default_folder_name')).is_dir())
                self.assertEqual(len(w.detached_windows), opened_windows)
                w.terminal.setFocus()
                self.assertEqual(window.shortcut(), QKeySequence('Ctrl+Shift+N'))
                self.assertFalse(folder.isVisible())
            finally:
                panel.set_root_path(root)

    def test_context_menu_new_terminal_requests_creation(self):
        from PyQt6.QtCore import QPoint
        from PyQt6.QtGui import QContextMenuEvent
        from PyQt6.QtWidgets import QMenu
        from terminal_widget import TerminalWidget
        from i18n import t
        source = self.win.terminal
        count = self.win.tab_widget.count()

        def choose(menu, *args):
            action = menu.actions()[0]
            self.assertTrue(action.text().startswith(t('shortcuts.act.new_terminal')))
            self.assertIn(source._shortcut_hint('new_terminal', 'Ctrl+N'), action.text())
            action.trigger()

        event = QContextMenuEvent(QContextMenuEvent.Reason.Mouse, QPoint(10, 10))
        with mock.patch.object(QMenu, 'exec', choose), \
                mock.patch.object(TerminalWidget, 'start_process') as start:
            source.contextMenuEvent(event)
        self.assertEqual(self.win.tab_widget.count(), count + 1)
        start.assert_called_once()


class TestTerminalCreationShortcuts:
    @pytest.fixture
    def window(self, activate_test_window):
        from main_window import MainWindow

        app = QApplication.instance() or QApplication([])
        with mock.patch('app_config.read_config', return_value={}):
            window = MainWindow()
        window.show()
        try:
            activate_test_window(window)
            window.terminal.setFocus()
            assert app.focusWidget() is window.terminal
            yield window
        finally:
            window._force_closing = True
            window.close()
            window.deleteLater()
            app.processEvents()

    def test_creation_shortcuts_with_terminal_focus(self, window):
        from PyQt6.QtTest import QTest
        from terminal_widget import TerminalWidget

        count = window.tab_widget.count()
        with mock.patch.object(TerminalWidget, 'start_process') as start:
            QTest.keyClick(window.terminal, Qt.Key.Key_N, Qt.KeyboardModifier.ControlModifier)
        assert window.tab_widget.count() == count + 1
        start.assert_called_once()
        windows = len(window.detached_windows)
        with mock.patch.object(TerminalWidget, 'start_process') as start:
            QTest.keyClick(window.terminal, Qt.Key.Key_N,
                           Qt.KeyboardModifier.ControlModifier | Qt.KeyboardModifier.ShiftModifier)
        assert len(window.detached_windows) == windows + 1
        assert window.tab_widget.count() == count + 1
        start.assert_called_once()

    def test_rebound_new_terminal_shortcut_with_terminal_focus(self, window):
        from PyQt6.QtGui import QKeySequence
        from PyQt6.QtTest import QTest
        from terminal_widget import TerminalWidget

        terminal = window.terminal
        window.shortcut_actions['new_terminal'].setShortcut(QKeySequence('Ctrl+Alt+Y'))
        count = window.tab_widget.count()
        ctrl = Qt.KeyboardModifier.ControlModifier
        with mock.patch.object(TerminalWidget, 'start_process') as start:
            QTest.keyClick(terminal, Qt.Key.Key_N, ctrl)
            assert window.tab_widget.count() == count
            QTest.keyClick(terminal, Qt.Key.Key_Y, ctrl | Qt.KeyboardModifier.AltModifier)
        assert window.tab_widget.count() == count + 1
        start.assert_called_once()


def test_window_cycling_shortcuts_with_multiple_terminal_windows(activate_test_window, monkeypatch):
    from PyQt6.QtTest import QTest
    from main_window import MainWindow

    app = QApplication.instance() or QApplication([])
    if app.platformName() == 'cocoa':
        pytest.skip('Cocoa handles these shortcuts through its native key monitor')

    cycles = []
    monkeypatch.setattr(MainWindow, '_cycle_to_window',
                        lambda window, direction: cycles.append((window, direction)))
    with mock.patch('app_config.read_config', return_value={}):
        windows = [MainWindow(), MainWindow()]
    try:
        for window in windows:
            window.show()
        for window in windows:
            activate_test_window(window)
            window.terminal.setFocus()
            assert app.focusWidget() is window.terminal
            ctrl = Qt.KeyboardModifier.ControlModifier
            QTest.keyClick(window.terminal, Qt.Key.Key_QuoteLeft, ctrl)
            QTest.keyClick(window.terminal, Qt.Key.Key_QuoteLeft, ctrl | Qt.KeyboardModifier.ShiftModifier)
        assert cycles == [(window, direction) for window in windows for direction in (1, -1)]
    finally:
        for window in windows:
            window._force_closing = True
            window.close()
        app.processEvents()


class TestTerminalMenuReservedKeys(unittest.TestCase):
    """macOS 的应用快捷键让给 Qt，物理 Ctrl 仍归 shell。"""

    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])
        from terminal_widget import TerminalWidget
        cls.term = TerminalWidget()

    @classmethod
    def tearDownClass(cls):
        cls.term.cleanup()
        cls.term.deleteLater()
        cls.app.processEvents()

    def test_reserved_on_darwin(self):
        cmd = Qt.KeyboardModifier.ControlModifier
        ctrl = Qt.KeyboardModifier.MetaModifier
        with mock.patch('terminal_input.sys.platform', 'darwin'):
            self.assertTrue(self.term._is_menu_reserved_combo(Qt.Key.Key_N, cmd))
            self.assertTrue(self.term._is_menu_reserved_combo(Qt.Key.Key_N, cmd | Qt.KeyboardModifier.ShiftModifier))
            self.assertTrue(self.term._is_menu_reserved_combo(Qt.Key.Key_O, cmd | Qt.KeyboardModifier.ShiftModifier))
            self.assertFalse(self.term._is_menu_reserved_combo(Qt.Key.Key_N, ctrl))
            self.assertFalse(self.term._is_menu_reserved_combo(Qt.Key.Key_T, cmd))
            self.assertTrue(self.term._is_menu_reserved_combo(Qt.Key.Key_K, cmd))
            self.assertFalse(self.term._is_menu_reserved_combo(Qt.Key.Key_K, ctrl))
            self.assertFalse(self.term._is_menu_reserved_combo(
                Qt.Key.Key_K, cmd | Qt.KeyboardModifier.ShiftModifier))
        with mock.patch('terminal_input.sys.platform', 'win32'):
            self.assertFalse(self.term._is_menu_reserved_combo(Qt.Key.Key_N, cmd))


if __name__ == '__main__':
    unittest.main()
