"""Per-window preset and persistent navigator order regressions; isolated config."""
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')
from PyQt6.QtCore import QEvent, QPoint, Qt
from PyQt6.QtTest import QTest
from PyQt6.QtWidgets import QApplication, QMenu, QWidget
import app_config
from main_window import MainWindow
from window_navigator import WindowNavigatorPanel


class TestWorkspacePreferences(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.cfg = Path(self.tmp.name) / 'config.json'
        self.config_patch = patch.object(app_config, 'get_config_path', return_value=self.cfg)
        self.config_patch.start()
        app_config.update_config({'auto_update_check': False, 'navigator_enabled': False})
        self.windows = [MainWindow(), MainWindow()]
        for w in self.windows:
            w._adopt_presets([{'name': 'A', 'commands': ['zsh']},
                              {'name': 'B', 'commands': ['zsh']}])
            w.show()
        self.app.processEvents()
        self.navs = []

    def tearDown(self):
        for nav in self.navs:
            nav.deleteLater()
        for w in self.windows:
            w.close()
        for _ in range(5):
            self.app.sendPostedEvents(None, QEvent.Type.DeferredDelete)
            self.app.processEvents()
        self.config_patch.stop()
        self.tmp.cleanup()

    def wait_for_toolbar_layout(self, window):
        # Font and splitter changes can take several event-loop turns to lay
        # out wrapped rows, then change the viewport when a scrollbar appears.
        flow = window._pinned_flow_widget
        scroll = window._toolbar_scroll
        previous = None
        for _ in range(60):
            QTest.qWait(20)
            state = (flow.size(), scroll.viewport().size(), scroll.widget().size(),
                     scroll.verticalScrollBar().maximum(), window.dir_toolbar.geometry())
            if state == previous and (not flow.isVisible() or
                                      flow.height() == window._flow_layout.heightForWidth(flow.width())):
                return
            previous = state
        self.fail(f'Toolbar layout did not settle: {previous}')

    def test_default_embedded_navigator_waits_for_file_panel(self):
        from i18n import t

        self.cfg.unlink(missing_ok=True)
        w = MainWindow()
        self.windows.append(w)
        w.show()
        w._restore_navigator_on_startup()
        self.app.processEvents()

        def check_default(win):
            actions = {a.text(): a for a in win._view_menu.actions()}
            self.assertFalse(actions[t('sidebar.full_height')].isChecked())
            self.assertFalse(win.nav_panel.full_height_checkbox.isChecked())
            self.assertTrue(actions[t('window.toolbar_switcher')].isChecked())
            self.assertIs(win._toolbar_scroll.parentWidget(), win.centralWidget())
            self.assertEqual(MainWindow._navigator_dock_mode, 'embed')
            self.assertTrue(win.window_nav_checkbox.isChecked())
            self.assertFalse(win._file_sidebar_open())
            self.assertFalse(win.nav_panel.window_list.isVisible())
            self.assertEqual(win.sidebar_splitter.sizes()[0], 0)

        check_default(w)
        second = MainWindow()
        self.windows.append(second)
        second.show()
        self.app.processEvents()
        check_default(second)
        w._toggle_explorer_panel()
        w.nav_panel.embed_checkbox.click()
        floating = MainWindow._global_window_navigator
        self.assertIsNotNone(floating)
        floating.embed_checkbox.click()
        self.app.processEvents()
        self.assertTrue(w.nav_panel.window_list.isVisible())
        self.assertTrue(second.nav_panel.window_list.isVisible())
        w.nav_panel.fold_button.click()
        self.assertTrue(w.nav_panel.window_menu_button.isVisible())
        self.assertTrue(w.nav_panel.in_title_slot)
        self.assertFalse(w.nav_panel.window_list.isVisible())

        app_config.update_config({'full_height_sidebar': True, 'toolbar_window_switcher': False,
                                  'navigator_enabled': False, 'navigator_dock_mode': 'float'})
        restored = MainWindow()
        self.windows.append(restored)
        restored.show()
        restored._restore_navigator_on_startup()
        self.assertEqual(MainWindow._navigator_dock_mode, 'float')
        self.assertTrue(restored._full_height_sidebar)
        self.assertFalse(restored._toolbar_window_switcher)
        self.assertFalse(restored.nav_panel.window_list.isVisible())
        self.assertTrue(restored.nav_panel.fold_button.isChecked())

    def test_sidebar_shortcut_coalesces_live_peer_reflows(self):
        host, peer = self.windows
        action = host.shortcut_actions['toggle_explorer']
        with patch.object(peer.terminal, 'has_started', return_value=True), \
             patch.object(peer, '_apply_sidebar_panel', wraps=peer._apply_sidebar_panel) as apply:
            action.trigger()
            self.assertTrue(host.explorer_panel_visible)
            self.assertFalse(peer._file_sidebar_open())
            self.assertTrue(peer._saved_sidebar_open)
            entries = MainWindow._collect_windows_snapshot()
            saved = next(e for e in entries if e['window_id'] == peer._workspace_id)
            self.assertEqual(saved['panel'], 'explorer')
            action.trigger()
            QTest.qWait(150)
            apply.assert_not_called()
            self.assertFalse(peer._file_sidebar_open())
            action.trigger()
            QTest.qWait(200)
            self.assertTrue(peer.explorer_panel_visible)
            apply.assert_called_once_with('explorer')
            action.trigger()
            self.assertIn(peer, MainWindow._pending_sidebars)
            peer.activateWindow()
            QTest.qWait(150)
            self.assertNotIn(peer, MainWindow._pending_sidebars)
            self.assertFalse(peer._file_sidebar_open())

    def test_sidebar_pending_peer_activation_and_local_override(self):
        host, peer = self.windows
        peer._last_sidebar_panel = 'git'
        with patch.object(peer.terminal, 'has_started', return_value=True):
            host._toggle_explorer_panel()
            self.assertEqual(MainWindow._pending_sidebars[peer], 'git')
            peer._flush_pending_sidebar()
            self.assertTrue(peer.git_panel_visible)
            host._toggle_explorer_panel()
            self.assertIn(peer, MainWindow._pending_sidebars)
            peer._toggle_explorer_panel()
            QTest.qWait(180)
            self.assertTrue(peer.explorer_panel_visible)
            self.assertTrue(host.explorer_panel_visible)
            self.assertNotIn(peer, MainWindow._pending_sidebars)

    def test_shared_sidebar_remembers_each_windows_panel(self):
        first, second = self.windows
        first.explorer_toggle_btn.click()
        self.assertTrue(second.explorer_panel_visible)
        second.git_toggle_btn.click()
        self.assertTrue(first.explorer_panel_visible)
        first.explorer_toggle_btn.click()
        self.assertFalse(second.left_panel_container.isVisible())
        entries = MainWindow._collect_windows_snapshot()
        saved = next(entry for entry in entries if entry['window_id'] == second._workspace_id)
        self.assertIsNone(saved['panel'])
        self.assertEqual(saved['last_sidebar_panel'], 'git')

        restored = MainWindow()
        self.windows.append(restored)
        restored.show()
        restored._apply_restored_window_state(saved)
        self.assertFalse(restored._file_sidebar_open())
        first.remote_toggle_btn.click()
        self.assertTrue(second.git_panel_visible)
        self.assertTrue(restored.git_panel_visible)
        self.assertTrue(first.remote_panel_visible)
        fresh = MainWindow()
        self.windows.append(fresh)
        self.assertTrue(fresh._file_sidebar_open())
        second.git_toggle_btn.click()
        self.assertFalse(any(w._file_sidebar_open() for w in self.windows))
        self.assertFalse(app_config.read_config()['file_sidebar_open'])

    def test_full_height_sidebar_moves_toolbars_and_restores_across_windows(self):
        from i18n import t

        def origin(widget):
            return widget.mapTo(widget.window(), QPoint())

        def verify_column(w, full_height):
            self.wait_for_toolbar_layout(w)
            header = w.dir_toolbar
            side = w.left_panel_container
            self.assertTrue(side.isVisible())
            if full_height:
                self.assertEqual(origin(side).y(), origin(w.centralWidget()).y())
                self.assertEqual(origin(header).x(), origin(w.tab_widget).x())
                self.assertGreaterEqual(origin(header).x(), side.width())
            else:
                self.assertEqual(origin(header).x(), 0)
                self.assertEqual(origin(side).y(), origin(w.tab_widget).y())
            if w._pinned_flow_toolbar.isVisible():
                flow = w._pinned_flow_widget
                self.assertEqual(flow.height(), w._flow_layout.heightForWidth(flow.width()))

        first, second = self.windows
        MainWindow._set_embed_enabled_all(False)
        first._set_full_height_sidebar(False)
        first._toggle_git_panel()
        self.assertTrue(second.explorer_panel_visible)
        verify_column(first, False)
        first._view_menu.aboutToShow.emit()
        action = next(a for a in first._view_menu.actions() if a.text() == t('sidebar.full_height'))
        action.trigger()
        self.assertTrue(app_config.read_config()['full_height_sidebar'])
        for window in self.windows:
            verify_column(window, True)

        first.sidebar_splitter.moveSplitter(440, 1)
        verify_column(first, True)
        first._toggle_git_panel()
        QTest.qWait(40)
        self.assertEqual(origin(first.dir_toolbar).x(), 0)
        self.assertEqual(first.dir_toolbar.width(), first.centralWidget().width())
        first._switch_remote_view()
        verify_column(first, True)
        first.pin_row2_checkbox.click()
        verify_column(first, True)

        new_window = MainWindow()
        self.windows.append(new_window)
        new_window.show()
        if not new_window.explorer_panel_visible:
            new_window._toggle_explorer_panel()
        verify_column(new_window, True)
        action.trigger()
        for window in self.windows:
            verify_column(window, False)

    def test_new_window_inherits_sidebar_without_resizing_its_source(self):
        w, peer = self.windows
        MainWindow._set_navigator_dock_mode('embed')
        MainWindow._set_embed_enabled_all(True)
        w.resize(1150, 680)
        w.show()
        self.app.processEvents()
        for files_open, requested in ((False, 355), (True, 405)):
            with self.subTest(files_open=files_open):
                if files_open:
                    w._toggle_explorer_panel()
                else:
                    self.assertFalse(w.left_panel_container.isVisible())
                    w._toggle_window_navigator()
                w.sidebar_splitter.moveSplitter(requested, 1)
                QTest.qWait(350)
                width = w.sidebar_splitter.sizes()[0]
                self.assertEqual(width, requested)
                self.assertEqual(w._saved_left_panel_width, width)
                other = peer.sidebar_splitter.sizes()[0]
                with patch.object(MainWindow, '_start_empty_terminal_shell'):
                    child = w._open_new_window()
                self.windows.append(child)
                QTest.qWait(450)
                self.assertEqual(child.nav_panel.window_list.isVisible(), child._file_sidebar_open())
                self.assertEqual(child.sidebar_splitter.sizes()[0], width if child._file_sidebar_open() else 0)
                self.assertEqual(w.sidebar_splitter.sizes()[0], width)
                self.assertEqual(peer.sidebar_splitter.sizes()[0], other)
                self.assertEqual(w._saved_left_panel_width, width)
                child.hide()

    def test_full_height_checkbox_and_view_menu_share_preference(self):
        from i18n import t

        first, second = self.windows
        MainWindow._set_navigator_dock_mode('embed')
        MainWindow._set_embed_enabled_all(True)
        first._toggle_explorer_panel()
        box = first.nav_panel.full_height_checkbox
        action = next(a for a in second._view_menu.actions() if a.text() == t('sidebar.full_height'))
        self.assertTrue(box.isVisible())
        self.assertFalse(box.isChecked() or action.isChecked())
        action.trigger()
        self.assertTrue(box.isChecked() and action.isChecked())
        box.click()
        self.assertFalse(second.nav_panel.full_height_checkbox.isChecked())
        self.assertFalse(action.isChecked())
        self.assertFalse(app_config.read_config()['full_height_sidebar'])
        action.trigger()
        self.assertTrue(box.isChecked())

        first._show_floating_navigator()
        try:
            floating = MainWindow._global_window_navigator.full_height_checkbox
            self.assertTrue(floating.isChecked())
            floating.click()
            self.assertFalse(box.isChecked() or action.isChecked())
            with patch.object(app_config, 'update_config', return_value=False):
                floating.click()
                self.assertFalse(floating.isChecked() or action.isChecked())
            action.trigger()
            self.assertTrue(floating.isChecked() and box.isChecked())
        finally:
            MainWindow._set_navigator_dock_mode('embed')

    def test_phone_shortcut_follows_pin_and_opens_current_window(self):
        from i18n import t

        first = self.windows[0]
        self.assertTrue(all(w.phone_btn.isHidden() for w in self.windows))
        opened = []
        with patch.object(QMenu, "exec", lambda menu, *_: opened.append(menu)):
            first._show_settings_popup_menu()
        action = next(a for a in opened[0].actions() if a.text() == t("toolbar.show_phone_button"))
        self.assertFalse(action.isChecked())
        self.assertEqual(action.text(), t("toolbar.show_phone_button"))
        action.trigger()
        self.assertTrue(app_config.read_config()["show_phone_button"])
        with patch("mobile_terminal.show_pairing") as show_pairing:
            for w in self.windows:
                for pinned in (True, False, True):
                    w.pin_row2_checkbox.setChecked(pinned)
                    self.wait_for_toolbar_layout(w)
                    if pinned:
                        layout = w._flow_layout
                        widgets = [layout.itemAt(i).widget() for i in range(layout.count())]
                    else:
                        bar = w.main_toolbar
                        widgets = [bar.widgetForAction(a) for a in bar.actions()]
                    self.assertEqual(widgets[-3:], [w.llm_config_btn, w.phone_btn, w.toolbar_settings_btn])
                    self.assertEqual(widgets.count(w.llm_config_btn), 1)
                    self.assertEqual(widgets.count(w.phone_btn), 1)
                    for button in widgets[-3:]:
                        self.assertEqual((button.width(), button.height()), (32, 32))
                    self.assertEqual(w.phone_btn.toolTip(), t("toolbar.phone_share"))
                    self.assertEqual(w.phone_btn.accessibleName(), w.phone_btn.toolTip())
                    self.assertFalse(w.phone_btn.icon().isNull())
                    if not pinned and not w.phone_btn.isVisible():
                        QTest.mouseClick(w.main_toolbar._extension, Qt.MouseButton.LeftButton)
                    self.assertTrue(w.phone_btn.isVisible())
                    QTest.mouseClick(w.phone_btn, Qt.MouseButton.LeftButton)
                    show_pairing.assert_called_once_with(w, quick_start=True)
                    show_pairing.reset_mock()
                    w.phone_btn.customContextMenuRequested.emit(w.phone_btn.rect().center())
                    popup = QApplication.activePopupWidget()
                    self.assertIsInstance(popup, QMenu)
                    popup.actions()[0].trigger()
                    popup.close()
                    show_pairing.assert_called_once_with(w)
                    show_pairing.reset_mock()
                    w.main_toolbar.collapse()

        restored = MainWindow()
        self.windows.append(restored)
        self.assertTrue(restored._show_phone_button)
        with patch.object(app_config, "update_config", return_value=False):
            first._set_phone_button_visible(False)
        self.assertTrue(first._show_phone_button)
        first._set_phone_button_visible(False)
        self.assertFalse(app_config.read_config()["show_phone_button"])
        for w in self.windows:
            for pinned in (False, True):
                w.pin_row2_checkbox.setChecked(pinned)
                self.assertTrue(w.phone_btn.isHidden())
                if pinned:
                    layout = w._flow_layout
                    widgets = [layout.itemAt(i).widget() for i in range(layout.count())]
                else:
                    widgets = [w.main_toolbar.widgetForAction(a) for a in w.main_toolbar.actions()]
                self.assertEqual(widgets[-2:], [w.llm_config_btn, w.toolbar_settings_btn])
                self.assertEqual(widgets.count(w.llm_config_btn), 1)
                self.assertNotIn(w.phone_btn, [w.main_toolbar.widgetForAction(a) for a in w.main_toolbar.actions()])

    def test_pin_preference_survives_another_windows_save(self):
        first, peer = self.windows
        self.assertTrue(first.pin_row2_checkbox.isChecked())
        first.pin_row2_checkbox.click()
        peer._save_config()
        self.assertFalse(app_config.read_config()['pin_toolbar_row2'])
        reopened = MainWindow()
        self.windows.append(reopened)
        reopened.show()
        self.assertFalse(reopened.pin_row2_checkbox.isChecked())
        self.assertTrue(reopened.main_toolbar.isVisible())
        reopened.pin_row2_checkbox.click()
        first._save_config()
        self.assertTrue(app_config.read_config()['pin_toolbar_row2'])
        with patch.object(app_config, 'update_config', return_value=False):
            reopened.pin_row2_checkbox.click()
        self.assertTrue(reopened.pin_row2_checkbox.isChecked())
        self.assertTrue(reopened._pinned_flow_toolbar.isVisible())

    def test_pinned_toolbar_paints_at_its_new_width(self):
        from PyQt6.QtCore import QObject

        w = self.windows[0]
        self.windows[1].hide()
        w._toggle_explorer_panel()
        w.resize(1100, 720)
        w.raise_()
        QTest.qWait(150)
        frames = []

        class Observer(QObject):
            def eventFilter(self, obj, event):
                if event.type() == QEvent.Type.Paint:
                    frames.append((obj.height(), w._flow_layout.heightForWidth(obj.width())))
                return False

        observer = Observer()
        w._pinned_flow_widget.installEventFilter(observer)
        try:
            for step in range(6):
                w._set_full_height_sidebar(bool(step % 2))
                QTest.qWait(60)
                w.sidebar_splitter.moveSplitter((270, 360, 450)[step % 3], 1)
                QTest.qWait(60)
        finally:
            w._pinned_flow_widget.removeEventFilter(observer)
        self.assertTrue(frames)
        self.assertEqual([(actual, needed) for actual, needed in frames if actual != needed], [])

    def test_full_height_sidebar_large_font_keeps_all_toolbar_rows_reachable(self):
        w = self.windows[0]
        w._set_full_height_sidebar(True)
        w._toggle_explorer_panel()
        w.resize(1000, 700)
        w.sidebar_splitter.moveSplitter(900, 1)
        flow = w._pinned_flow_widget
        scroll = w._toolbar_scroll
        bar = scroll.verticalScrollBar()

        for size in (11, 16, 32, 11):
            w.gui_font_spin.setCurrentIndex(w.gui_font_spin.findData(size))
            self.wait_for_toolbar_layout(w)
            self.assertEqual(flow.height(), w._flow_layout.heightForWidth(flow.width()))
            self.assertGreaterEqual(w.tab_widget.height(), w.tab_widget.minimumSizeHint().height())
            if size == 32:
                self.assertGreater(bar.maximum(), 0)
                for widget in (w.toolbar_settings_btn, w.dir_toolbar):
                    scroll.ensureWidgetVisible(widget, 0, 0)
                    self.app.processEvents()
                    pos = widget.mapTo(scroll.viewport(), widget.rect().center())
                    self.assertTrue(scroll.viewport().rect().contains(pos),
                                    (widget, pos, scroll.viewport().size(), bar.value(), bar.maximum(),
                                     scroll.widget().size(), flow.size()))
            else:
                self.assertEqual(w._toolbar_host.height(), w.dir_toolbar.geometry().bottom() + 1)
        self.assertEqual(bar.maximum(), 0)
        self.assertEqual(bar.value(), 0)

    def test_unpinned_overflow_hover_restores_controls_and_spacing(self):
        from PyQt6.QtCore import QObject
        from PyQt6.QtGui import QCursor
        from PyQt6.QtWidgets import QToolButton

        w = self.windows[0]
        w.toolbar_config = {'visible_buttons': {'image_prefix_checkbox': True}}
        w._apply_toolbar_config(w.toolbar_config)
        self.addCleanup(QCursor.setPos, QCursor.pos())
        self.windows[1].hide()
        w._set_full_height_sidebar(True)
        w._toggle_explorer_panel()
        MainWindow._set_navigator_dock_mode('embed')
        MainWindow._set_embed_enabled_all(True)
        w.nav_panel.fold_button.setChecked(True)
        w._set_toolbar_window_switcher(True)
        w.resize(1050, 700)
        w.raise_()
        w.activateWindow()
        self.app.processEvents()

        def hover(widget):
            pos = widget.rect().center()
            target = widget.mapToGlobal(pos)
            QCursor.setPos(target)
            for _ in range(100):
                if QCursor.pos() == target:
                    break
                QTest.qWait(5)
            self.assertEqual(QCursor.pos(), target)
            QTest.mouseMove(w.windowHandle(), w.mapFromGlobal(target))
            if widget is w.terminal:
                # Popup dismissal and toolbar polling are separate events.
                # Wait for both rows to settle, including a poll delayed by the popup.
                for _ in range(75):
                    QTest.qWait(20)
                    if (not w.main_toolbar._dismiss.isActive()
                            and not w.dir_toolbar._dismiss.isActive()):
                        break
            else:
                QTest.qWait(400)

        bar = w.main_toolbar
        # Sample what actually gets painted, including the first hover frame.
        # Checking only the final size misses a clipped or over-tall first row.
        frames = []

        class PaintObserver(QObject):
            def eventFilter(self, obj, event):
                if (event.type() == QEvent.Type.Paint and w.toolbar_settings_btn.isVisible()
                        and (obj is bar or isinstance(obj, QWidget) and bar.isAncestorOf(obj))):
                    frames.append((bar.height(), w.dir_toolbar.y(), w._toolbar_scroll.height()))
                return False

        observer = PaintObserver()
        # Windows may repaint only the newly exposed child controls.
        self.app.installEventFilter(observer)
        self.addCleanup(self.app.removeEventFilter, observer)
        button = w.nav_panel.window_menu_button
        original_actions = None
        hover(w.terminal)
        for _ in range(3):
            w.pin_row2_checkbox.setChecked(False)
            self.app.processEvents()
            self.assertEqual(button.mapTo(bar, QPoint()).x(), 8)
            self.assertEqual(w.dir_label.mapTo(w.dir_toolbar, QPoint()).x(), 8)
            self.assertIs(bar.widgetForAction(bar.actions()[0]), w._title_color_container)
            self.assertTrue(all(bar.widgetForAction(action) is not None for action in bar.actions()))
            if original_actions is None:
                original_actions = bar.actions()
            self.assertEqual(len(bar.actions()), len(original_actions))
            previous = w.image_prefix_checkbox.isChecked()
            self.assertFalse(w.image_prefix_checkbox.isVisible())
            frames.clear()
            hover(bar.findChild(QToolButton, "qt_toolbar_ext_button"))
            self.assertTrue(w.image_prefix_checkbox.isVisible())
            self.assertTrue(w.toolbar_settings_btn.isVisible())
            self.assertTrue(bar.updatesEnabled())
            self.assertFalse(bar.grab().isNull())
            self.assertEqual(set(frames), {(bar.height(), w.dir_toolbar.y(), w._toolbar_scroll.height())})
            hover(w.image_prefix_checkbox)
            QTest.mouseClick(w.image_prefix_checkbox, Qt.MouseButton.LeftButton)
            self.assertNotEqual(w.image_prefix_checkbox.isChecked(), previous)
            w.theme_combo.showPopup()
            QTest.qWait(260)
            self.assertTrue(w.theme_combo.view().isVisible())
            w.theme_combo.hidePopup()
            hover(w.terminal)
            self.assertFalse(w.toolbar_settings_btn.isVisible())
            self.assertIs(bar.widgetForAction(bar.actions()[0]), w._title_color_container)
            hover(bar.findChild(QToolButton, "qt_toolbar_ext_button"))
            QTest.mouseClick(w.pin_row2_checkbox, Qt.MouseButton.LeftButton)
            self.assertTrue(w._pin_toolbar_row2)
            self.assertTrue(w._pinned_flow_toolbar.isVisible())

        # Force the last action into overflow independently of path and font.
        hover(w.terminal)
        w.sidebar_splitter.moveSplitter(220, 1)
        w.open_dir_window_btn.setMinimumWidth(600)
        directory = w.dir_toolbar
        extension = directory.findChild(QToolButton, "qt_toolbar_ext_button")
        for _ in range(60):
            if extension.isVisible() and not w.open_dir_window_btn.isVisible():
                break
            QTest.qWait(20)
        self.assertTrue(extension.isVisible())
        actions = directory.actions()
        self.assertFalse(w.open_dir_window_btn.isVisible())
        w.activateWindow()
        self.assertTrue(QTest.qWaitForWindowActive(w))
        if self.app.platformName() == "offscreen":
            self.app.setActiveWindow(w)
        self.assertTrue(w.working_dir_combo.isVisible())
        hover(w.terminal)
        editor = w.working_dir_combo.lineEdit()
        # The Windows offscreen plugin can deactivate the window during a
        # synthetic pointer move. Verify focus on Windows with native Qt.
        check_focus = os.name != 'nt' or self.app.platformName() != "offscreen"
        if check_focus:
            editor.setFocus()
            self.app.processEvents()
            self.assertTrue(editor.hasFocus(), self.app.focusWidget())
        hover(extension)
        self.assertTrue(w.open_dir_window_btn.isVisible())
        if check_focus:
            self.assertTrue(editor.hasFocus(), self.app.focusWidget())
        self.assertTrue(w.working_dir_combo.isVisible())
        hover(w.terminal)
        if check_focus:
            self.assertTrue(editor.hasFocus(), self.app.focusWidget())
        self.assertEqual(directory.actions(), actions)
        self.assertFalse(w.open_dir_window_btn.isVisible())

    def test_keyboard_overflow_skips_disabled_controls_and_escape_closes_it(self):
        from PyQt6.QtGui import QCursor

        w, peer = self.windows
        peer.hide()
        w.resize(880, 700)
        w.pin_row2_checkbox.click()
        w.raise_()
        w.activateWindow()
        self.assertTrue(QTest.qWaitForWindowActive(w))
        bar = w.main_toolbar
        actions = bar.actions()
        hidden = [control for action in actions if action.isVisible() and not action.isSeparator()
                  and (control := bar.widgetForAction(action)) is not None and control.isHidden()]
        self.assertGreater(len(hidden), 1)
        hidden[0].setEnabled(False)
        self.addCleanup(QCursor.setPos, QCursor.pos())
        QCursor.setPos(bar._extension.mapToGlobal(bar._extension.rect().center()))
        bar._extension.setFocus()
        QTest.keyClick(w.windowHandle(), Qt.Key.Key_Down)
        self.app.processEvents()
        focus = self.app.focusWidget()
        self.assertIsNotNone(focus)
        self.assertTrue(any(control is focus or control.isAncestorOf(focus) for control in hidden[1:]))
        self.assertTrue(focus.isEnabled())
        QTest.keyClick(w.windowHandle(), Qt.Key.Key_Escape)
        QTest.qWait(bar._hover.interval() + 80)
        self.assertIsNone(bar._row)
        self.assertEqual(bar.actions(), actions)

    def test_full_height_sidebar_keeps_directory_input_focused(self):
        w = self.windows[0]
        w.raise_()
        w.activateWindow()
        self.assertTrue(QTest.qWaitForWindowActive(w))
        field = w.working_dir_combo.lineEdit()
        field.setFocus()
        field.setText('example')
        field.setCursorPosition(3)
        for enabled in (True, False):
            w._set_full_height_sidebar(enabled)
            self.app.processEvents()
            self.assertIn(self.app.focusWidget(), (field, w.working_dir_combo))
            self.assertEqual(field.text(), 'example')
            self.assertEqual(field.cursorPosition(), 3)

    def test_palette_event_during_window_teardown(self):
        palette = self.windows[0].command_palette
        viewport = palette.list_widget.viewport()
        for attribute in ('list_widget', 'line_edit'):
            child = getattr(palette, attribute)
            delattr(palette, attribute)
            try:
                self.assertFalse(palette.eventFilter(viewport, QEvent(QEvent.Type.ChildRemoved)))
            finally:
                setattr(palette, attribute, child)

    def test_settings_menu_reads_one_fresh_snapshot_per_open(self):
        from i18n import t

        states = []

        def inspect_menu(menu, *_):
            actions = {action.text(): action for action in menu.actions()}
            states.append(tuple(actions[t(key)].isChecked() for key in (
                'update.auto_check', 'tasks.guard', 'tasks.children', 'settings.workspace_restore')))

        with patch.object(QMenu, 'exec', inspect_menu):
            for enabled in (False, True):
                app_config.update_config(dict.fromkeys((
                    'auto_update_check', 'task_close_guard', 'background_task_guard',
                    'workspace_restore_enabled'), enabled))
                with patch.object(app_config, 'read_config', wraps=app_config.read_config) as read:
                    self.windows[0]._show_settings_popup_menu()
                    read.assert_called_once_with()
                self.assertEqual(states[-1], (enabled,) * 4)

    def test_settings_menu_releases_submenus_after_toggling_sidebar(self):
        from i18n import t

        w = self.windows[0]
        pending = set()

        def toggle(menu, *_):
            # Observe native destruction directly. A SIP wrapper can outlive
            # its parent-owned submenu and must not be queried after teardown.
            for item in (menu, *menu.findChildren(QMenu)):
                key = id(item)
                pending.add(key)
                item.destroyed.connect(lambda _obj, k=key: pending.discard(k))
            next(a for a in menu.actions() if a.text() == t('sidebar.full_height')).trigger()

        with patch.object(QMenu, 'exec', toggle):
            for enabled in (True, False, True, False):
                w._show_settings_popup_menu()
                self.assertEqual(w._full_height_sidebar, enabled)
                self.app.sendPostedEvents(None, QEvent.Type.DeferredDelete)
                self.assertFalse(pending)

    def test_sidebar_action_rows_keep_equal_insets_and_compact_button_gaps(self):
        from subprocess import run

        folder = Path(self.tmp.name, 'garden')
        folder.mkdir()
        run(['git', 'init', '-q', str(folder)], check=True)
        w = self.windows[0]
        w.working_dir_combo.setCurrentText(str(folder))
        w._apply_working_dir()
        MainWindow._set_navigator_dock_mode('embed')
        MainWindow._set_embed_enabled_all(True)
        w.nav_panel.set_folded(False)
        w._toggle_git_panel()
        QTest.qWait(80)
        side = w.left_panel_container
        header = w.git_panel.header
        nav = w.nav_panel
        buttons = (header.branch_combo, header.refresh_btn, header.stash_btn, header.settings_btn)

        def left(widget):
            return widget.mapTo(side, QPoint()).x()

        for full_height in (False, True):
            w._set_full_height_sidebar(full_height)
            for width in (250, 350, 480):
                w.sidebar_splitter.moveSplitter(width, 1)
                self.app.processEvents()
                self.assertTrue(nav.settings_btn.isVisible())
                self.assertTrue(header.settings_btn.isVisible())
                for gear in (nav.settings_btn, header.settings_btn):
                    self.assertEqual(side.width() - left(gear) - gear.width(), 12)
                for a, b in zip(buttons, buttons[1:]):
                    self.assertEqual(left(b) - left(a) - a.width(), 6)

    def test_toolbar_tracks_navigator_name_without_moving_controls(self):
        from PyQt6.QtGui import QColor, QPalette
        from PyQt6.QtWidgets import QInputDialog, QLabel
        from i18n import t

        w, other = self.windows
        nav, label = w.nav_panel, w.title_label
        folder = Path(self.tmp.name, 'gallery')
        folder.mkdir()
        w.working_dir_combo.setCurrentText(str(folder))
        w._apply_working_dir()
        reference = QLabel(t('toolbar.title_label'), label.parentWidget())
        reference.hide()

        def positions():
            self.app.processEvents()
            return tuple(widget.mapTo(w, widget.rect().topLeft()).x()
                         for widget in (w.color_btn, w.preset_label, w.preset_combo))

        def alias(name):
            with patch.object(QInputDialog, 'getText', return_value=(name, True)):
                nav._edit_folder_alias(nav._folder_key(w))

        for point_size in (0, 11, 18):
            w._gui_font_size = point_size
            w._apply_gui_font()
            alias('')
            reference.setStyleSheet(label.styleSheet())
            reference.ensurePolished()
            before = positions()
            self.assertEqual(label.width(), round(0.8 * (2 * reference.sizeHint().width())))
            self.assertEqual(label.accessibleName(), 'gallery')
            long_name = 'Gallery & Collection <North Wing> — Summer Exhibition'
            alias(long_name)
            self.assertEqual(label.accessibleName(), long_name)
            self.assertIn('…', label.text())
            self.assertIn('&lt;North Wing&gt;', label.toolTip())
            self.assertNotEqual(other.title_label.accessibleName(), long_name)
            row = next(nav.window_list.item(i) for i in range(nav.window_list.count())
                       if nav.window_list.item(i).data(Qt.ItemDataRole.UserRole) == id(w))
            self.assertEqual(row.text().split('. ', 1)[1], label.accessibleName())
            w._set_window_color('#ff9900')
            row = nav.window_list.currentItem()
            self.assertEqual(label.palette().color(QPalette.ColorRole.WindowText), row.foreground().color())
            self.assertEqual(row.foreground().color(), QColor(w._themed_window_color()))
            self.assertEqual(positions(), before)
        alias('')
        nav._toggle_compact_mode(False)
        w.setWindowTitle('Temporary gallery window')
        self.assertEqual(label.accessibleName(), w.windowTitle())
        self.assertEqual(positions(), before)

    def test_navigator_gear_shares_folded_switcher_option_with_view(self):
        from i18n import t

        window, peer = self.windows
        MainWindow._set_navigator_dock_mode('embed')
        MainWindow._set_embed_enabled_all(True)
        window.nav_panel.fold_button.setChecked(False)
        window._set_toolbar_window_switcher(False)
        label = t('window.toolbar_switcher')

        def enable_from_gear(menu, _position):
            actions = menu.actions()
            labels = [action.text() for action in actions]
            self.assertEqual(labels.count(label), 1)
            self.assertLess(labels.index(t('window.quick_close')), labels.index(label))
            self.assertLess(labels.index(label), labels.index(t('window.refresh')))
            action = actions[labels.index(label)]
            self.assertTrue(action.isCheckable())
            self.assertFalse(action.isChecked())
            action.trigger()

        with patch.object(QMenu, 'exec', enable_from_gear):
            window.nav_panel.settings_btn.click()
        self.assertTrue(app_config.read_config()['toolbar_window_switcher'])
        self.assertTrue(window.title_label.isVisible())
        window.nav_panel.fold_button.click()
        self.assertTrue(window.nav_panel.in_title_slot)
        peer._view_menu.aboutToShow.emit()
        view_action = next(action for action in peer._view_menu.actions() if action.text() == label)
        self.assertTrue(view_action.isChecked())
        view_action.trigger()
        self.assertFalse(window.nav_panel.in_title_slot)
        self.assertFalse(app_config.read_config()['toolbar_window_switcher'])
        with patch.object(QMenu, 'exec', enable_from_gear):
            window.nav_panel.settings_btn.click()

    def test_folded_switcher_in_toolbar(self):
        from PyQt6.QtGui import QPalette
        from i18n import t

        w, peer = self.windows
        MainWindow._set_navigator_dock_mode('embed')
        MainWindow._set_embed_enabled_all(True)
        w._set_toolbar_window_switcher(False)
        w._toggle_explorer_panel()
        nav = w.nav_panel
        nav.fold_button.setChecked(True)
        menu = QMenu(w)
        w._add_toolbar_switcher_action(menu)
        action = menu.actions()[0]
        self.assertFalse(action.isChecked())
        self.assertEqual(action.text(), t('window.toolbar_switcher'))
        action.trigger()
        self.app.processEvents()
        self.assertTrue(app_config.read_config()['toolbar_window_switcher'])
        self.assertTrue(w.explorer_panel_visible)
        self.assertTrue(peer.left_panel_container.isVisible())
        for win in self.windows:
            self.assertIs(win.nav_panel.parentWidget(), win._title_color_container)
            self.assertFalse(win.nav_panel_container.isVisible())
            self.assertFalse(win.nav_panel.fold_button.isVisible())
            self.assertFalse(win.title_label.isVisible())
            self.assertTrue(win.nav_panel.window_menu_button.isVisible())
            self.assertTrue(win.nav_panel.group_move_grip.isVisible())
        button = nav.window_menu_button
        nav._toggle_compact_mode(False)
        w.setWindowTitle('Gallery')
        self.assertEqual(button.text(), 'Gallery')
        self.assertFalse(button.icon().isNull())
        w._preview_toolbar_title_width(90)
        w.setWindowTitle('A & B Collection ' * 8)
        self.assertEqual(button.width(), 90)
        self.assertIn('…', button.text())
        self.assertEqual(button.accessibleName(), w.title_label.accessibleName())
        self.assertIn('&amp;', button.toolTip())
        w._set_window_color('#efa124')
        for theme in ('浅色', '石墨灰'):
            w._apply_theme_to_all_windows(theme)
            image = button.grab().toImage()
            self.assertEqual(image.pixelColor(image.width() // 2, image.height() - 2),
                             w.title_label.palette().color(QPalette.ColorRole.WindowText))
        button.click()
        self.assertTrue(nav._folded_menu.isVisible())
        self.assertEqual(nav._folded_menu._window_actions.checkedAction().data(), id(w))
        nav._folded_menu.close()
        reopened = MainWindow()
        self.windows.append(reopened)
        reopened.show()
        self.assertTrue(reopened.nav_panel.in_title_slot)
        reopened.pin_row2_checkbox.setChecked(False)
        self.app.processEvents()
        self.assertTrue(reopened.nav_panel.window_menu_button.isVisible())
        peer._toggle_window_navigator()
        self.assertFalse(peer.nav_panel.in_title_slot)
        self.assertTrue(peer.nav_panel.navigator_body.isVisible())
        self.assertFalse(nav.in_title_slot)
        peer._toggle_window_navigator()
        self.assertTrue(peer.nav_panel.in_title_slot)
        w._toggle_window_navigator()
        self.assertTrue(w.title_label.isVisible())
        self.assertTrue(nav.navigator_body.isVisible())
        nav.fold_button.click()
        self.assertTrue(nav.in_title_slot)
        with patch.object(app_config, 'update_config', return_value=False):
            w._set_toolbar_window_switcher(False)
        self.assertTrue(nav.in_title_slot)
        action.trigger()
        self.assertIs(nav.parentWidget(), w.nav_panel_container)
        self.assertTrue(nav.fold_button.isVisible())
        self.assertTrue(button.isVisible())
        self.assertNotEqual(button.accessibleName(), w.title_label.accessibleName())
        self.assertTrue(w.title_label.isVisible())

    def test_folded_toolbar_width_tracks_menu_until_dragged(self):
        w, peer = self.windows
        MainWindow._set_navigator_dock_mode('embed')
        MainWindow._set_embed_enabled_all(True)
        nav = w.nav_panel
        nav.fold_button.setChecked(True)
        nav._toggle_compact_mode(False)
        w.setWindowTitle('Clay')
        peer.setWindowTitle('Ink')
        def open_menu():
            nav._force_refresh()
            self.app.processEvents()
            nav._show_folded_windows()
            return nav._folded_menu

        menu = open_menu()
        width = menu.width()
        self.assertEqual(width, menu.sizeHint().width())
        self.assertEqual(nav.window_menu_button.width(), width)
        menu.close()
        peer.setWindowTitle('Northern coast exhibition and marine studies')
        menu = open_menu()
        self.assertGreater(menu.width(), width)
        available = min(w._toolbar_scroll.viewport().width(), w.screen().availableGeometry().width())
        self.assertEqual(menu.width(), min(menu.sizeHint().width(), available - 120))
        self.assertEqual(menu.width(), nav.window_menu_button.width())
        menu.close()
        handle = w.title_width_handle
        start = handle.rect().center()
        width = nav.window_menu_button.width() - 50
        QTest.mousePress(handle, Qt.MouseButton.LeftButton, pos=start)
        QTest.mouseRelease(handle, Qt.MouseButton.LeftButton, pos=start - QPoint(50, 0))
        self.assertEqual(app_config.read_config()['toolbar_title_width'], width)
        peer.setWindowTitle('Autumn')
        nav._set_switch_font_size(18)
        menu = open_menu()
        self.assertEqual(nav.window_menu_button.width(), width)
        self.assertEqual(menu.width(), menu.sizeHint().width())
        menu.close()

    def test_folded_window_context_close_targets_clicked_row(self):
        from PyQt6.QtWidgets import QMessageBox
        from i18n import t

        w, peer = self.windows
        MainWindow._set_navigator_dock_mode('embed')
        MainWindow._set_embed_enabled_all(True)
        nav = w.nav_panel
        nav.fold_button.setChecked(True)
        nav._force_refresh()
        nav._quick_close = False
        for answer in (QMessageBox.StandardButton.No, QMessageBox.StandardButton.Yes):
            nav._show_folded_windows()
            menu = nav._folded_menu
            row = next(a for a in menu.actions() if a.data() == id(peer))
            def choose(context, pos):
                self.assertIs(nav._folded_menu, menu)
                self.assertTrue(menu.isVisible())
                return next(a for a in context.actions() if a.text() == t('window.force_close'))

            with (patch.object(QMenu, 'exec', choose),
                  patch.object(QMessageBox, 'exec', return_value=answer) as confirm,
                  patch.object(peer, 'force_close_with_save') as close_peer,
                  patch.object(w, 'force_close_with_save') as close_host,
                  patch.object(nav, '_switch_to_window') as switch):
                QTest.mouseClick(menu, Qt.MouseButton.RightButton, pos=menu.actionGeometry(row).center())
                QTest.qWait(180)
                confirm.assert_called_once()
                self.assertEqual(close_peer.call_count, int(answer == QMessageBox.StandardButton.Yes))
                close_host.assert_not_called()
                switch.assert_not_called()

    def test_escape_from_folded_row_context_keeps_window_list(self):
        from PyQt6.QtCore import QTimer
        from PyQt6.QtGui import QCursor

        w, peer = self.windows
        MainWindow._set_navigator_dock_mode('embed')
        MainWindow._set_embed_enabled_all(True)
        nav = w.nav_panel
        nav.fold_button.setChecked(True)
        nav._force_refresh()
        nav._show_folded_windows(from_hover=True)
        menu = nav._folded_menu
        row = next(a for a in menu.actions() if a.data() == id(peer))
        pos = menu.actionGeometry(row).center()
        original = QCursor.pos()
        observed = []
        dismissed = []
        exec_menu = QMenu.exec

        def exec_context(context, global_pos):
            def dismiss():
                QCursor.setPos(context.mapToGlobal(context.rect().center()))
                QTest.qWait(70)
                observed.append((menu.isVisible(), context.isVisible(), nav._folded_menu is menu))
                QTest.keyClick(context, Qt.Key.Key_Escape)
                dismissed.append(not context.isVisible())
                if context.isVisible():
                    context.close()  # Let the assertion report a failed Escape.

            QTimer.singleShot(100, dismiss)
            return exec_menu(context, global_pos)

        try:
            QCursor.setPos(menu.mapToGlobal(pos))
            with patch.object(QMenu, 'exec', exec_context):
                QTest.mouseClick(menu, Qt.MouseButton.RightButton, pos=pos)
            QTest.qWait(80)
            self.assertEqual(observed, [(True, True, True)])
            self.assertEqual(dismissed, [True])
            self.assertIs(self.app.activePopupWidget(), menu)
            self.assertTrue(menu.isVisible())
        finally:
            menu.close()
            QCursor.setPos(original)

    def test_font_change_can_replace_a_styled_child(self):
        from PyQt6 import sip
        from PyQt6.QtWidgets import QLabel, QWidget

        class Panel(QWidget):
            replace_on_style_change = False

            def changeEvent(self, event):
                super().changeEvent(event)
                if event.type() == QEvent.Type.StyleChange and self.replace_on_style_change:
                    self.replace_on_style_change = False
                    sip.delete(self.transient)

        window = self.windows[0]
        panel = Panel(window)
        panel.setStyleSheet("font-size: 12px;")
        panel.transient = QLabel(panel)
        panel.transient.setStyleSheet("font-size: 10px;")
        sibling = QLabel(panel)
        sibling.setStyleSheet("font-size: 14px;")
        panel.show()
        self.app.processEvents()
        panel.replace_on_style_change = True
        window._scale_gui_font_sizes(18, root=panel)
        self.assertTrue(sip.isdeleted(panel.transient))
        self.assertEqual(sibling.styleSheet(), "font-size: 21px;")
        self.assertNotIn(id(panel.transient), window._original_widget_styles)

    def test_drag_toolbar_title_width_syncs_and_persists(self):
        w, peer = self.windows
        handle = w.title_width_handle
        original = w.title_label.width()
        target = original + 96
        start = handle.rect().center()
        end = handle.mapToGlobal(start) + QPoint(96, 0)
        with patch.object(app_config, 'update_config', wraps=app_config.update_config) as write:
            QTest.mouseClick(handle, Qt.MouseButton.LeftButton, pos=start)
            write.assert_not_called()
            QTest.mousePress(handle, Qt.MouseButton.LeftButton, pos=start)
            QTest.mouseMove(handle, handle.mapFromGlobal(end))
            self.assertEqual(w.title_label.width(), target)
            write.assert_not_called()
            QTest.mouseRelease(handle, Qt.MouseButton.LeftButton, pos=handle.mapFromGlobal(end))
            write.assert_called_once()
        self.assertEqual(peer.title_label.width(), target)
        peer.title_label.set_reference_text('A different language')
        peer._gui_font_size = 18
        peer._apply_gui_font()
        peer._save_config()
        self.assertEqual(peer.title_label.width(), target)
        self.assertEqual(app_config.read_config()['toolbar_title_width'], target)
        reopened = MainWindow()
        self.windows.append(reopened)
        self.assertEqual(reopened.title_label.width(), target)
        with patch.object(app_config, 'update_config', return_value=False):
            QTest.mousePress(handle, Qt.MouseButton.LeftButton, pos=start)
            QTest.mouseRelease(handle, Qt.MouseButton.LeftButton, pos=start + QPoint(-20, 0))
        self.assertEqual(w.title_label.width(), target)
        self.assertEqual(peer.title_label.width(), target)

    def test_drag_from_title_text_and_blank_space(self):
        host, peer = self.windows
        label = host.title_label
        label.set_window_name('Art')
        initial = label.width()
        blank = QPoint(initial - 12, label.height() // 2)
        self.assertLess(label.fontMetrics().horizontalAdvance(label.text()), blank.x())
        for start, delta in ((blank, 110), (QPoint(12, blank.y()), -60)):
            before = label.width()
            QTest.mousePress(label, Qt.MouseButton.LeftButton, pos=start)
            QTest.mouseMove(label, start + QPoint(delta, 0))
            self.assertEqual(label.width(), before + delta)
            QTest.mouseRelease(label, Qt.MouseButton.LeftButton, pos=start + QPoint(delta, 0))
            self.assertEqual(peer.title_label.width(), before + delta)
            self.assertEqual(app_config.read_config()['toolbar_title_width'], before + delta)
        label.set_window_name('Long gallery window name ' * 8)
        self.assertTrue(label.toolTip())
        start = label.rect().center()
        before = label.width()
        QTest.mousePress(label, Qt.MouseButton.LeftButton, pos=start)
        QTest.mouseMove(label, start + QPoint(56, 0))
        self.assertFalse(label._name_tip and label._name_tip.isVisible())
        QTest.mouseRelease(label, Qt.MouseButton.LeftButton, pos=start + QPoint(56, 0))
        self.assertEqual(peer.title_label.width(), before + 56)

    def test_resize_cursor_over_inactive_cocoa_window(self):
        if self.app.platformName() != 'cocoa':
            self.skipTest('requires Cocoa system cursor')
        from AppKit import NSApplication, NSCursor
        from PyQt6.QtGui import QCursor

        host, peer = self.windows
        original = QCursor.pos()
        self.addCleanup(QCursor.setPos, original)
        peer.move(host.pos() + QPoint(320, 240))
        peer.raise_()
        peer.activateWindow()
        NSApplication.sharedApplication().activateIgnoringOtherApps_(True)
        self.assertTrue(QTest.qWaitForWindowActive(peer))
        QTest.qWait(350)
        self.assertFalse(host.isActiveWindow())
        host.title_label.set_window_name('Art')

        def move(widget):
            point = widget.mapToGlobal(widget.rect().center())
            QCursor.setPos(point)
            for _ in range(100):
                if QCursor.pos() == point:
                    break
                QTest.qWait(5)
            self.assertEqual(QCursor.pos(), point)
            QTest.mouseMove(host.windowHandle(), host.windowHandle().mapFromGlobal(point))
            QTest.qWait(80)
            self.assertEqual(QCursor.pos(), point)
            self.assertIs(self.app.widgetAt(point), widget)

        move(host.preset_label)
        resize_image = NSCursor.resizeLeftRightCursor().image().TIFFRepresentation()
        for widget in (host.title_label, host.title_width_handle):
            move(widget)
            self.assertEqual(NSCursor.currentSystemCursor().image().TIFFRepresentation(), resize_image)
            self.assertTrue(peer.isActiveWindow())
        move(host.color_btn)
        self.assertNotEqual(NSCursor.currentSystemCursor().image().TIFFRepresentation(), resize_image)

    def test_hover_shows_full_window_name_immediately(self):
        from PyQt6.QtGui import QColor, QEnterEvent, QHelpEvent, QPalette

        label = self.windows[0].title_label
        label.set_window_name('Art…')
        point = label.rect().center()
        event = QEnterEvent(point.toPointF(), label.mapTo(label.window(), point).toPointF(),
                            label.mapToGlobal(point).toPointF())
        QApplication.sendEvent(label, event)
        self.assertEqual(label.text().strip(), 'Art…')
        self.assertFalse(label.toolTip())
        self.assertFalse(label._name_tip and label._name_tip.isVisible())
        name = 'Gallery  & <North>\nReading\tRoom'
        label.set_window_name(name)
        self.assertIn('…', label.text())
        tip = label._name_tip
        self.assertTrue(tip.isVisible())
        self.assertFalse(tip.wordWrap())
        self.assertEqual(tip.text(), name.replace('\n', ' ').replace('\t', ' '))
        self.assertEqual(tip.size(), tip.sizeHint())
        one_line_height = tip.height()
        anchor = label.mapToGlobal(QPoint(label.fontMetrics().horizontalAdvance('  '), label.height()))
        bounds = label.screen().availableGeometry()
        self.assertEqual(tip.geometry().top(), anchor.y() + 2)
        if anchor.x() + tip.width() <= bounds.right() + 1:
            self.assertEqual(tip.geometry().left(), anchor.x())
        else:
            self.assertEqual(tip.geometry().right(), bounds.right())
        self.assertTrue(bounds.contains(tip.geometry()))
        self.assertEqual(tip.palette().color(QPalette.ColorRole.WindowText), QColor('white'))
        self.assertEqual(tip.palette().color(QPalette.ColorRole.Window), QColor('black'))
        label.set_window_name('Art')
        QApplication.sendEvent(label, QHelpEvent(QEvent.Type.ToolTip, point, label.mapToGlobal(point)))
        self.assertFalse(tip.isVisible())
        folder = 'north_gallery_archive_catalogue'
        label.set_window_name(folder)
        shown = label.text().strip()
        self.assertTrue(shown.endswith('…'))
        self.assertTrue(folder.startswith(shown[:-1]))
        self.assertEqual(tip.text(), folder)
        self.assertEqual(tip.size(), tip.sizeHint())
        self.assertEqual(tip.height(), one_line_height)
        label.set_window_name('x' * 1000)
        self.assertTrue(tip.isVisible())
        self.assertTrue(tip.screen().availableGeometry().contains(tip.geometry()))
        self.assertTrue(tip.text().endswith('…'))
        self.assertEqual(tip.height(), one_line_height)
        QApplication.sendEvent(label, QEvent(QEvent.Type.Leave))
        self.assertFalse(tip.isVisible())
        label.set_window_name(name)
        self.assertFalse(tip.isVisible())

    def test_navigator_does_not_poll_or_rebuild_for_closing_window(self):
        window, other = self.windows
        nav = other.nav_panel
        nav._refresh_window_list()
        self.assertIn(window, nav._cached_windows)
        with patch.object(window, '_closing_in_progress', True, create=True):
            nav._check_and_refresh()
            self.assertNotIn(window, nav._cached_windows)
            with patch.object(nav, '_refresh_window_list') as rebuild:
                nav._check_and_refresh()
                rebuild.assert_not_called()
        nav._check_and_refresh()
        self.assertIn(window, nav._cached_windows)

    def test_title_updates_skip_redundant_scans_and_respect_name_sort(self):
        window, other = self.windows
        nav = other.nav_panel
        nav._sort_mode = 'time'
        nav._apply_compact_mode(True)
        nav._force_refresh()
        with patch.object(nav, '_visible_main_windows', wraps=nav._visible_main_windows) as scan:
            window.setWindowTitle('Violet')
            scan.assert_not_called()
            nav._sort_mode = 'name'
            other.setWindowTitle('Fern')
            self.assertLess(nav._cached_windows.index(other), nav._cached_windows.index(window))
            window.setWindowTitle('Aster')
            self.assertLess(nav._cached_windows.index(window), nav._cached_windows.index(other))
            nav._apply_compact_mode(False)
            scan.reset_mock()
            window.tab_widget.setTabText(window.tab_widget.currentIndex(), 'Tulip')
            window._update_window_title_from_tab()
            scan.assert_called_once()
            nav._sort_mode = 'time'
            nav._force_refresh()
            scan.reset_mock()
            window.setWindowTitle('Tulip garden')
            scan.assert_not_called()
            self.assertTrue(any('Tulip garden' in nav.window_list.item(i).text()
                                for i in range(nav.window_list.count())))

    def test_full_title_preserves_scrolled_rows_filter_and_selection(self):
        for _ in range(5):
            window = MainWindow()
            self.windows.append(window)
            window.show()
        self.app.processEvents()
        nav = WindowNavigatorPanel()
        self.navs.append(nav)
        nav._sort_mode = 'time'
        nav._apply_compact_mode(False)
        listing = nav.window_list
        listing.setFixedHeight(100)
        nav.show()
        self.app.processEvents()
        listing.setCurrentRow(0)
        listing.scrollToBottom()
        bar = listing.verticalScrollBar()
        before = bar.value()
        self.assertGreater(before, 0)
        rows = [listing.item(i) for i in range(listing.count())]
        target = self.windows[1]
        changed = next(row for row in rows if nav._resolve_window(row) is target)
        for name in ('Juniper', 'River fern', 'Orchid'):
            target.setWindowTitle(name)
            self.app.processEvents()
            self.assertEqual(bar.value(), before)
            self.assertIs(listing.currentItem(), rows[0])
            self.assertIn(name, changed.text())
            for i, item in enumerate(rows):
                self.assertIs(listing.item(i), item)
        nav._force_refresh()
        self.app.processEvents()
        self.assertEqual(bar.value(), before)
        changed = next(listing.item(i) for i in range(listing.count())
                       if nav._resolve_window(listing.item(i)) is target)
        nav.search_input.setText('river Fern')
        self.assertTrue(changed.isHidden())
        target.setWindowTitle('Fern by the river')
        self.assertFalse(changed.isHidden())
        target.setWindowTitle('Fern')
        self.assertTrue(changed.isHidden())

    def test_same_folder_compact_navigation_preserves_rows(self):
        window, other = self.windows
        window.working_dir_combo.setCurrentText(self.tmp.name)
        window._apply_working_dir()
        nav = other.nav_panel
        nav._toggle_compact_mode(True)
        first = window.tab_widget.currentIndex()
        window._add_new_tab(tab_name="Botany", tab_cwd=self.tmp.name)
        listing = nav.window_list

        def row():
            return next(listing.item(i) for i in range(listing.count())
                        if listing.item(i).data(Qt.ItemDataRole.UserRole) == id(window))

        original = row()
        window.tab_widget.setCurrentIndex(first)
        self.assertIs(row(), original)
        nav._toggle_compact_mode(False)
        window.tab_widget.setCurrentIndex(first + 1)
        self.assertIn("Botany", row().text())

    def test_tab_switch_updates_other_navigators_before_polling(self):
        w, other = self.windows
        paths = [Path(self.tmp.name, name) for name in ('ceramics', 'paintings')]
        for path in paths:
            path.mkdir()
        w.working_dir_combo.setCurrentText(str(paths[0]))
        w._apply_working_dir()
        first = w.tab_widget.currentIndex()
        for tab_name in ('Another shell', w.tab_widget.tabText(first)):
            index = w._add_new_tab(tab_name=tab_name, tab_cwd=str(paths[1]))
            for target, path in ((first, paths[0]), (index, paths[1])):
                w.tab_widget.setCurrentIndex(target)
                self.assertEqual(w.title_label.accessibleName(), path.name)
                for nav in (w.nav_panel, other.nav_panel):
                    listing = nav.window_list
                    row = next(listing.item(i) for i in range(listing.count())
                               if listing.item(i).data(Qt.ItemDataRole.UserRole) == id(w))
                    self.assertEqual(row.text().split('. ', 1)[1], path.name)
            w.tab_widget.setCurrentIndex(first)

    def test_renaming_background_tab_keeps_active_window_title(self):
        w = self.windows[0]
        w.nav_panel._toggle_compact_mode(False)
        inactive = w.tab_widget.currentIndex()
        active = w._add_new_tab(tab_name='Reading room')
        original = w.windowTitle()
        w._apply_tab_name(inactive, 'Map collection')
        self.assertEqual(w.tab_widget.currentIndex(), active)
        self.assertEqual(w.windowTitle(), original)
        self.assertEqual(w.title_label.accessibleName(), original)
        w.tab_widget.setCurrentIndex(inactive)
        self.assertEqual(w.windowTitle(), 'Map collection - Smart Terminal')
        self.assertEqual(w.title_label.accessibleName(), w.windowTitle())

    def test_multiline_window_name_keeps_toolbar_on_one_line(self):
        w = self.windows[0]
        w.nav_panel._toggle_compact_mode(False)
        w.setWindowTitle('ABC')
        self.app.processEvents()
        label = w.title_label
        original = label.sizeHint()
        for separator in ('\r\n', '\u2028', '\t'):
            name = 'A' + separator + 'B'
            w.setWindowTitle(name)
            self.app.processEvents()
            self.assertEqual(label.accessibleName(), name)
            self.assertEqual(label.text().strip(), 'A B')
            self.assertEqual(label.sizeHint(), original)

    def test_side_by_side_defaults_and_independent_opt_out(self):
        import time
        from i18n import t

        # Previous versions routinely saved Remote as unchecked, even on first launch.
        def legacy_config(cfg):
            cfg.pop('remote_side_by_side_migrated', None)
            cfg['remote_split_horizontal'] = False

        app_config.update_config_with(legacy_config)
        w = MainWindow()
        self.windows.append(w)
        w.show()
        self.app.processEvents()
        if not w.explorer_panel_visible:
            w._toggle_explorer_panel()
        def local_action(menu, pos):
            action = next(a for a in menu.actions() if a.text() == t('explorer.left_right_split'))
            self.assertTrue(action.isChecked())
            action.trigger()
        local = Path(self.tmp.name, 'gallery.txt')
        local.write_text('Local catalog', encoding='utf-8')
        w.explorer_panel.file_edit_requested.emit(str(local), 1)
        self.assertTrue(w._editor_placed_and_visible(w.main_splitter))
        with patch.object(QMenu, 'exec', local_action):
            w._show_explorer_settings_menu()
        self.assertTrue(w._editor_placed_and_visible(w.explorer_splitter))

        w._switch_remote_view()
        self.assertTrue(w._remote_split_checkbox.isChecked())
        cached = Path(self.tmp.name, 'catalog.txt')
        cached.write_text('Remote catalog', encoding='utf-8')
        w.remote_panel.file_open_requested.emit('gallery', '/shelf/catalog.txt', str(cached), None)
        deadline = time.monotonic() + 3
        while w.editor_area.active_pane.get_current_file() != str(cached) and time.monotonic() < deadline:
            QTest.qWait(10)
        self.assertEqual(w.editor_area.active_pane.get_current_file(), str(cached))
        self.assertTrue(w._editor_placed_and_visible(w.main_splitter))
        w._remote_split_checkbox.click()
        self.assertTrue(w._editor_placed_and_visible(w.remote_splitter))
        self.windows[0]._save_config()
        reopened = MainWindow()
        self.windows.append(reopened)
        self.assertFalse(reopened._remote_split_checkbox.isChecked())
        self.assertFalse(reopened._explorer_split_horizontal)

    def test_late_remote_download_keeps_active_document_and_undo(self):
        import hashlib
        import time
        from concurrent.futures import Future
        from types import SimpleNamespace

        def wait_for(condition):
            deadline = time.monotonic() + 3
            while not condition() and time.monotonic() < deadline:
                QTest.qWait(10)
            self.assertTrue(condition())

        w = self.windows[0]
        w._switch_remote_view()
        panel = w.remote_panel
        pane = w.editor_area.active_pane
        slow = Path(self.tmp.name, 'late.txt')
        cached = Path(self.tmp.name, 'current.txt')
        cached.write_bytes(b'ready')
        pending = []
        def submit(*args):
            future = Future()
            pending.append(future)
            return future
        session = SimpleNamespace(host_config=SimpleNamespace(alias='gallery'),
                                  submit=submit, download_with_progress=None)
        def entry(path):
            return SimpleNamespace(path='/shelf/' + path.name, name=path.name, size=5,
                                   mtime=cached.stat().st_mtime)
        with patch.object(panel, '_session', session), patch(
                'remote_explorer_widget._editor_cache_path',
                side_effect=lambda host, remote, name: str(Path(self.tmp.name, name))):
            panel._open_remote_file(entry(slow))
            wait_for(lambda: len(pending) == 1)
            panel._open_remote_file(entry(cached))
            wait_for(lambda: pane.get_current_file() == str(cached))
            pane.editor.insertPlainText('draft')
            current_doc = pane.editor.document()
            current_pos = pane.editor.textCursor().position()
            slow.write_bytes(b'later')
            pending[0].set_result(None)
            wait_for(lambda: str(slow) in pane._tab_paths())
            self.assertIs(pane.editor.document(), current_doc)
            self.assertEqual(pane.editor.textCursor().position(), current_pos)
            pane.editor.undo()
            self.assertEqual(pane.editor.toPlainText(), 'ready')
            pane.tab_bar.setCurrentIndex(pane._tab_paths().index(str(slow)))
            self.assertEqual(pane.editor.toPlainText(), 'later')
            self.assertIn('gallery', pane.file_label.text())
            self.assertIn('/shelf/late.txt', pane.file_label.toolTip())
            self.assertEqual(panel.file_sync._baselines[str(slow)], hashlib.sha256(b'later').hexdigest())
            self.assertEqual(panel.file_sync._references[str(slow)], 1)

    def test_imported_layout_survives_first_start_and_an_older_windows_save(self):
        import json
        from settings_transfer import import_settings

        settings = {'explorer_split_horizontal': False, 'remote_split_horizontal': False,
                    'spring_mode_enabled': False}
        package = Path(self.tmp.name, 'layout.json')
        package.write_text(json.dumps({'stellar_settings_export': 1, 'settings': settings}))
        self.cfg.write_text('{}')
        import_settings(package)
        reopened = MainWindow()
        self.windows.append(reopened)
        self.assertFalse(reopened._explorer_split_horizontal)
        self.assertFalse(reopened._remote_split_checkbox.isChecked())
        self.assertFalse(reopened._spring_mode_enabled)
        self.windows[0]._save_config()
        saved = app_config.read_config()
        self.assertEqual({key: saved[key] for key in settings}, settings)

    def test_stacking_editor_during_spring_keeps_new_splitter_sizes(self):
        w = self.windows[0]
        w.resize(1250, 700)
        w._switch_remote_view()
        if not w.log_panel_visible:
            w._toggle_log_panel()
        path = Path(self.tmp.name, 'notes.txt')
        path.write_text('Layout test')
        w._open_file_in_editor(str(path))
        self.assertTrue(w._editor_placed_and_visible(w.main_splitter))
        w._apply_spring('editor')
        self.assertIsNotNone(w._spring_anim)
        w._remote_split_checkbox.click()
        self.app.processEvents()
        sizes = w.main_splitter.sizes()
        QTest.qWait(350)
        self.assertTrue(w._editor_placed_and_visible(w.remote_splitter))
        self.assertIsNone(w._spring_anim)
        # Qt may redistribute one logical pixel when the stacked layout settles.
        self.assertEqual(len(w.main_splitter.sizes()), len(sizes))
        for actual, initial in zip(w.main_splitter.sizes(), sizes):
            self.assertAlmostEqual(actual, initial, delta=1)

    def test_each_window_restores_own_preset_by_name(self):
        a, b = self.windows
        a.preset_combo.setCurrentIndex(0)
        b.preset_combo.setCurrentIndex(1)
        entries = MainWindow._collect_windows_snapshot()
        by_id = {e['window_id']: e for e in entries}
        for w in self.windows:
            entry = by_id[w._workspace_id]
            expected = w.preset_combo.currentText()
            w._adopt_presets(list(reversed(w.presets)))
            w._apply_restored_window_state(entry)
            self.assertEqual(w.preset_combo.currentText(), expected)

    def test_terminal_spring_menu_tracks_global_preference(self):
        from i18n import t

        a, b = self.windows

        def check(window, enabled, toggle=False):
            def inspect(menu, pos):
                spring = next(item for item in menu.actions() if item.text() == t('ctx.spring_mode'))
                self.assertTrue(spring.isCheckable())
                self.assertEqual(spring.isChecked(), enabled)
                if toggle:
                    spring.trigger()

            with patch.object(QMenu, 'exec', inspect):
                window.terminal._show_terminal_menu(QPoint(), window.terminal)

        check(a, True, toggle=True)
        self.assertFalse(app_config.read_config()['spring_mode_enabled'])
        self.assertFalse(b._remote_spring_checkbox.isChecked())
        check(b, False, toggle=True)
        self.assertTrue(app_config.read_config()['spring_mode_enabled'])
        check(a, True)
        a._remote_spring_checkbox.setChecked(False)
        check(b, False)

    def test_recent_menu_restores_independently_for_windows_in_same_directory(self):
        from i18n import t

        a, b = self.windows
        self.assertEqual(a._window_cwd, b._window_cwd)
        app_config.update_config({'show_recent_local_commands': True})  # v1.35.92 preference

        def check(window, expected, toggle=False):
            def inspect(menu, pos):
                actions = {action.text(): action for action in menu.actions()}
                self.assertEqual(t('ctx.recent_commands') in actions, expected)
                local = actions[t('ctx.local_quick_commands')].menu()
                switch = next(action for action in local.actions() if action.text() == t('ctx.show_recent_commands'))
                self.assertEqual(switch.isChecked(), expected)
                if toggle:
                    switch.trigger()

            with patch.object(QMenu, 'exec', inspect):
                window.terminal._show_terminal_menu(QPoint(), window.terminal)

        check(a, False, toggle=True)
        check(b, False)
        check(a, True)
        entries = {entry['window_id']: entry for entry in app_config.read_config()['workspace_snapshot']['windows']}
        a._apply_restored_window_state({})
        check(a, True)
        a._apply_restored_window_state({'show_recent_local_commands': False})
        check(a, False)
        a._apply_restored_window_state(entries[a._workspace_id])
        b._apply_restored_window_state(entries[b._workspace_id])
        check(a, True)
        check(b, False)

    def test_enabled_recent_menu_works_after_closing_last_tab(self):
        from i18n import t
        from recent_commands import remember_local_command
        from terminal_widget import TerminalWidget

        w = self.windows[0]
        w._show_recent_local_commands = True
        w._close_tab(0)
        self.assertEqual(w.tab_widget.count(), 0)
        preset = {'name': 'Empty window probe', 'commands': ['echo probe']}
        w.local_presets = [preset]
        remember_local_command(w._window_cwd, preset['name'], preset['commands'])

        def inspect(menu, pos):
            recent = next((a.menu() for a in menu.actions() if a.text() == t('ctx.recent_commands')), None)
            self.assertIsNotNone(recent)
            recent.aboutToShow.emit()
            self.assertEqual([a.text() for a in recent.actions()[:-2]], [preset['name']])
            recent.actions()[0].trigger()

        with patch.object(QMenu, 'exec', inspect), patch.object(w, '_start_empty_terminal_shell'), \
             patch.object(TerminalWidget, '_execute_commands') as execute:
            w.tab_widget._show_terminal_menu(QPoint(), None)
            self.assertEqual(w.tab_widget.count(), 1)
            self.assertEqual(execute.call_args.args, (preset['commands'],))

    def test_command_search_toggle_is_live_and_restores_per_window_and_menu(self):
        a, b = self.windows
        a.raise_()
        a.activateWindow()
        self.assertTrue(QTest.qWaitForWindowActive(a))
        term = a.terminal
        parent = QMenu(term)
        term._add_quick_command_menu(
            parent, QPoint(100, 100), 'ctx.quick_commands',
            lambda menu: term._populate_quick_command_presets(menu, a.presets, 'Global'),
            term.add_command_requested, term.manage_presets_requested, 'ctx.manage_presets')
        menu = parent.actions()[0].menu()
        parent.popup(QPoint(100, 100))
        parent.setActiveAction(parent.actions()[0])
        QTest.keyClick(parent, Qt.Key.Key_Right)
        self.assertTrue(QTest.qWaitForWindowExposed(menu))
        self.app.processEvents()

        def click_toggle():
            QTest.mouseClick(menu, Qt.MouseButton.LeftButton,
                             pos=menu.actionGeometry(menu.search_toggle).center())
            self.app.processEvents()
            self.assertTrue(menu.isVisible())

        try:
            self.assertFalse(menu.search_box.isVisible())
            click_toggle()
            self.assertTrue(menu.search_box.isVisible())
            self.assertTrue(menu.search_box.hasFocus())
            QTest.keyClicks(menu.search_box, 'missing')
            click_toggle()
            self.assertFalse(menu.search_box.isVisible())
            self.assertEqual(menu.command_list.count(), 2)
            click_toggle()
        finally:
            menu.close()
            parent.close()
        a._write_workspace_snapshot()
        entries = {entry['window_id']: entry for entry in
                   app_config.read_config()['workspace_snapshot']['windows']}
        self.assertEqual(entries[a._workspace_id]['quick_command_search'], {'global': True})
        self.assertEqual(entries[b._workspace_id]['quick_command_search'], {})
        a._apply_restored_window_state({'window_id': a._workspace_id})
        self.assertEqual(a._quick_command_search, {})
        a._apply_restored_window_state(entries[a._workspace_id])
        self.assertEqual(a._quick_command_search, {'global': True})
        self.assertEqual(b._quick_command_search, {})

    def test_maximize_button_preference_and_action(self):
        from i18n import t

        first, second = self.windows
        if self.app.platformName() == 'cocoa':
            from AppKit import NSApplication
            NSApplication.sharedApplication().activateIgnoringOtherApps_(True)
        first.raise_()
        first.activateWindow()
        if self.app.platformName() == 'cocoa':
            self.assertTrue(QTest.qWaitForWindowActive(first))
        self.app.processEvents()
        floating = WindowNavigatorPanel()
        self.navs.append(floating)
        with patch.object(MainWindow, '_global_window_navigator', floating):
            floating.move(first.screen().availableGeometry().center() - floating.rect().center())
            floating.show_floating()
            self.assertTrue(QTest.qWaitForWindowExposed(floating))
            panels = (floating, first.nav_panel, second.nav_panel)
            self.assertTrue(all(panel.maximize_all_btn.isHidden() for panel in panels))

            def toggle_from_gear(menu, _position):
                action = next(action for action in menu.actions() if action.text() == t('window.show_maximize_button'))
                self.assertTrue(action.isCheckable())
                self.assertEqual(action.isChecked(), app_config.read_config().get('navigator_show_maximize_button', False))
                action.trigger()

            def expect_button(visible):
                for _ in range(160):
                    if all(panel.maximize_all_btn.isHidden() == (not visible) for panel in panels):
                        return
                    QTest.qWait(15)
                self.assertEqual([not panel.maximize_all_btn.isHidden() for panel in panels], [visible] * len(panels))

            with patch.object(QMenu, 'exec', toggle_from_gear):
                floating.settings_btn.click()
                self.assertTrue(app_config.read_config()['navigator_show_maximize_button'])
                self.assertTrue(all(not panel.maximize_all_btn.isHidden() for panel in panels))
                self.app.processEvents()
                self.assertLess(floating.maximize_all_btn.geometry().right(), floating.group_move_grip.x())
                self.assertLess(floating.maximize_all_btn.geometry().bottom(), floating.search_input.y())
                QTest.mouseClick(floating.maximize_all_btn, Qt.MouseButton.LeftButton)
                for _ in range(160):
                    if first.isMaximized() and second.isMaximized():
                        break
                    QTest.qWait(15)
                self.assertTrue(first.isMaximized() and second.isMaximized())
                expect_button(False)

                restored = WindowNavigatorPanel()
                self.navs.append(restored)
                self.assertTrue(restored.maximize_all_btn.isHidden())
                self.assertTrue(restored._show_maximize_button)

                second.showMinimized()
                expect_button(True)
                second.showNormal()
                expect_button(True)
                second.hide()
                expect_button(False)
                second.show()
                expect_button(True)

                second.nav_panel.settings_btn.click()
                self.assertFalse(app_config.read_config()['navigator_show_maximize_button'])
                self.assertTrue(all(panel.maximize_all_btn.isHidden() for panel in panels))

    def test_sort_order_and_options_survive_new_panel_and_window_ids(self):
        from i18n import t

        nav = WindowNavigatorPanel()
        self.navs.append(nav)
        nav._force_refresh()
        nav._set_sort_mode('manual')
        item = nav.window_list.takeItem(1)
        nav.window_list.insertItem(0, item)
        nav._on_rows_moved()
        self.app.processEvents()

        def check_options(panel, expected, toggle=False):
            def choose(menu, _pos):
                actions = {action.text(): action for action in menu.actions()}
                for key, checked in zip(('window.compact_display', 'window.quick_close'), expected):
                    action = actions[t(key)]
                    self.assertTrue(action.isCheckable())
                    self.assertEqual(action.isChecked(), checked)
                    if toggle:
                        action.trigger()

            with patch.object(QMenu, 'exec', choose):
                panel.settings_btn.click()

        check_options(nav, (True, False), toggle=True)
        for window in self.windows:
            check_options(window.nav_panel, (False, True))

        expected = list(nav._persisted_order)
        self.assertEqual(len(expected), 2)
        self.assertEqual(app_config.read_config()['navigator_manual_order'], expected)
        # Recreated objects have different Python identities but the restored IDs match.
        entries = MainWindow._collect_windows_snapshot()
        for w, entry in zip(self.windows, reversed(entries)):
            w._apply_restored_window_state(entry)
        restored = WindowNavigatorPanel()
        self.navs.append(restored)
        restored._force_refresh()
        self.assertEqual(restored._sort_mode, 'manual')
        check_options(restored, (False, True))
        actual = [restored._resolve_window(restored.window_list.item(i))._workspace_id
                  for i in range(restored.window_list.count())]
        self.assertEqual(actual, expected)

    def test_unchanged_saves_and_checkpoints_preserve_external_edits(self):
        window = self.windows[0]
        window._save_config()
        app_config.update_config({'presets': [{'name': 'Garden', 'commands': ['echo fern']}]})
        with patch.object(app_config, 'atomic_write_json', wraps=app_config.atomic_write_json) as write:
            window._save_config()
            window._write_workspace_snapshot()
            write.assert_not_called()
            window._show_recent_local_commands = not window._show_recent_local_commands
            window._write_workspace_snapshot()
            window._save_config()
            self.assertEqual(write.call_count, 1)
            self.assertEqual(app_config.read_config()['presets'][0]['name'], 'Garden')
        app_config.update_config({'parse_off_gui_thread': False})
        window._save_config()
        self.assertNotIn('parse_off_gui_thread', app_config.read_config())

    def test_batch_quit_keeps_all_windows_after_first_is_destroyed(self):
        self.windows[0]._write_workspace_snapshot()
        original = app_config.read_config()['workspace_snapshot']
        with patch.object(MainWindow, '_batch_closing', True):
            first = self.windows.pop(0)
            first.close()
            self.app.sendPostedEvents(None, QEvent.Type.DeferredDelete)
            self.app.processEvents()
            # A remaining window's timer/config save must not shrink the snapshot.
            self.windows[0]._write_workspace_snapshot()
            self.windows[0]._save_config()
            self.windows[0].close()
            self.windows.clear()
        self.assertEqual(app_config.read_config()['workspace_snapshot'], original)

    def test_saved_preset_editor_does_not_overwrite_later_disk_edit(self):
        w = self.windows[0]
        w.preset_combo.setCurrentIndex(1)
        w._apply_edited_presets(list(reversed(w.presets)))
        self.assertEqual(w.preset_combo.currentText(), 'B')
        latest = [{'name': 'External', 'commands': ['zsh']}]
        app_config.update_config({'presets': latest})
        w._save_config()
        self.assertEqual(app_config.read_config()['presets'], latest)

    def test_close_flushes_latest_preset_without_waiting_for_timer(self):
        w = self.windows[0]
        w.preset_combo.setCurrentIndex(1)
        window_id = w._workspace_id
        w.close()
        snap = app_config.read_config()['workspace_snapshot']['windows']
        self.assertEqual(next(e for e in snap if e['window_id'] == window_id)['preset_name'], 'B')
        self.windows.remove(w)
